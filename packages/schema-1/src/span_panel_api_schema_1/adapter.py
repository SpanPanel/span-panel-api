"""Parent/child adapter: `ebus_sdk.Controller` behind the `SchemaAdapter` protocol.

The SDK does the Homie work — walking `$description.children`, gating each
child's subscription on its parent reaching `ready`, and cascading state down
the tree. This adapter supplies the transport it parses over, sorts the result
into a `SpanPanelSnapshot`, and builds the topics the transport publishes
commands to.

**It never touches the connection.** `SchemaAdapter` instances are built before
one exists, so `Controller` is given a route table (`ControllerRoutes`) that
records its subscriptions instead of making them, and this adapter asks for one
broad subscription up front through `topics_to_subscribe()`. Every message then
arrives via `handle_message` and is routed to whichever SDK callback wanted it.
A reconnect re-subscribes that same static list, the broker replays the retained
tree, and the SDK repopulates — so there is no resync hook to wire or forget.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
import logging
import time
from typing import TYPE_CHECKING, Final, NamedTuple

from ebus_sdk import Controller

from span_panel_api.models import ControlTarget
from span_panel_api_schema_1.charge_limit import ChargeLimitProperty, ChargeLimitSurface, resolve_charge_limit
from span_panel_api_schema_1.circuits import priority_is_settable, relay_is_settable
from span_panel_api_schema_1.const import (
    HOMIE_DOMAIN,
    HOMIE_VERSION,
    NODE_CONNECTION,
    NODE_INFO,
    NODE_LOAD_SHED,
    NODE_SHED,
    NODE_SWITCH,
    PROP_ASSERTED_ISLANDING_STATE,
    PROP_FED_BY_DEVICE_ID,
    PROP_FEEDS_DEVICE_ID,
    PROP_FIRMWARE_VERSION,
    PROP_MODEL,
    PROP_NAME,
    PROP_PRIORITY,
    PROP_RELAY,
    PROP_SERIAL_NUMBER,
    STATE_READY,
    TYPE_CIRCUIT,
)
from span_panel_api_schema_1.description import declared_settable, declares_class, device_type, node_properties
from span_panel_api_schema_1.devices import feed_circuit_ids
from span_panel_api_schema_1.field_metadata import build_field_metadata
from span_panel_api_schema_1.fingerprint import structure_fingerprint
from span_panel_api_schema_1.panel import integer, positions_outside_model, text
from span_panel_api_schema_1.snapshot import TreeRoles, build_snapshot, harmonised_evse_keys
from span_panel_api_schema_1.transport import ControllerRoutes, control_target
from span_panel_api_schema_1.tree_export import export_masked_tree

if TYPE_CHECKING:
    from collections.abc import Callable

    from ebus_sdk.homie import DiscoveredDevice

    from span_panel_api.models import FieldMetadata, MaskedTree, SpanPanelSnapshot, V2HomieSchema

_LOGGER = logging.getLogger(__name__)

_DISTRIBUTION: Final = "span-panel-api-schema-1"


def _producer() -> str:
    """The distribution and version that wrote an export, or ``unknown`` where this code runs without its dist-info.

    A checkout put on ``sys.path`` has no installed metadata. This runs as the
    module is imported (see `_PRODUCER`), and importing the adapter must not fail
    for the lack of a version string: `resolve_adapter` rejects a package that
    raises on import, and the panel would not connect.
    """
    try:
        return f"{_DISTRIBUTION} {version(_DISTRIBUTION)}"
    except PackageNotFoundError:
        return f"{_DISTRIBUTION} unknown"


_PRODUCER: Final = _producer()
"""The producer every export names, read once, as this module is imported.

`version()` is file I/O: it lists `sys.path` and opens the dist-info. An export
runs on the consumer's event loop, which must not do that work, and Home
Assistant reports it there as three blocking calls. Importing this module is
file I/O already, and every path by which the library imports it is off the
loop: `resolve_adapter` imports this package through its entry point, and both
`create_span_client` and `SpanMqttClient._preload_adapter` run it in a thread. A
consumer that injects its own `adapter_factory` imported this package to name the
class, so the read is part of that import.
"""


FEED_GRACE_S: Final = 2.0
"""How long an inverter's feed or a DER's model may stay unvalued once every name has arrived.

A retained `connection/feeds-device-id` or `info/model` lands in the same burst
as the rest of the tree's labels. One still missing this long after every name
and firmware version is taken as absent: a DER may be published with no
connection record at all, and a declared model may never be valued.
"""


class _ValueTopic(NamedTuple):
    """One device's `node/property`, and whether the topic carries its value or its `$target`."""

    device_id: str
    node_id: str
    property_id: str
    target: bool


def _value_topic(topic: str) -> _ValueTopic | None:
    """The value or `$target` a topic addresses, or None for any other topic.

    The two shapes `Controller` stores a payload under, read as it reads them:
    `<domain>/5/<device>/<node>/<property>` is a value unless the property id
    starts with `$`, and `<domain>/5/<device>/<node>/<property>/$target` is a
    target. `$state`, `$description` and every other shape are not values.
    """
    parts = topic.split("/")
    if parts[:2] != [HOMIE_DOMAIN, HOMIE_VERSION]:
        return None
    if len(parts) == 5 and not parts[4].startswith("$"):
        return _ValueTopic(parts[2], parts[3], parts[4], target=False)
    if len(parts) == 6 and parts[5] == "$target":
        return _ValueTopic(parts[2], parts[3], parts[4], target=True)
    return None


def _forget(by_node: object, node_id: str, property_id: str) -> bool:
    """Remove one value from an SDK `{node: {property: value}}` map; whether there was one.

    A node left with no values is removed with its last one, so the map holds
    what the broker retains and nothing more.
    """
    if not isinstance(by_node, dict):
        return False
    by_property: object = by_node.get(node_id)
    if not isinstance(by_property, dict) or property_id not in by_property:
        return False
    del by_property[property_id]
    if not by_property:
        del by_node[node_id]
    return True


def _unvalued_feeds_for_unplaced_pvs(roles: TreeRoles) -> list[str]:
    """Circuits whose feed has not arrived, while an inverter has no known source.

    Empty when every inverter is placed, by a circuit's
    `connection/feeds-device-id` or a lugs device's `connection/fed-by-device-id`:
    no value still to arrive can then change any inverter's key.
    """
    placed = set(feed_circuit_ids(roles.circuits))
    placed.update(text(lugs, NODE_CONNECTION, PROP_FED_BY_DEVICE_ID) for lugs in roles.lugs)
    if all(pv.device_id in placed for pv in roles.pvs):
        return []
    return [
        circuit.device_id
        for circuit in roles.circuits
        if PROP_FEEDS_DEVICE_ID in circuit.get_node_properties(NODE_CONNECTION)
        and circuit.get_property(NODE_CONNECTION, PROP_FEEDS_DEVICE_ID) is None
    ]


class SchemaOneAdapter:
    """Parser for the parent/child schema (data-model-version 1.x)."""

    # A literal, deliberately not imported from span_panel_api.protocol: a value
    # read from the installed bootstrap would agree with every bootstrap, which
    # is the disagreement the check exists to find. Bump when this adapter is
    # rebuilt against a new contract, never to match what happens to be installed.
    ADAPTER_CONTRACT: int = 1
    schema_major = "schema_1"
    SUPPORTS_DATA_MODEL_VERSIONS: tuple[str, str] = (">=1.0", "<2.0")

    def __init__(
        self,
        serial_number: str,
        schema: V2HomieSchema,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._serial_number = serial_number
        self._schema = schema
        self._clock = clock
        self._grace_since: dict[str, float] = {}
        self._grace_reported: set[str] = set()
        self._positions_reported = False
        self._routes = ControllerRoutes()
        self._controller = Controller(root_device_id=serial_number, mqttc=self._routes)
        self._property_callbacks: list[Callable[[str, str, str, str | None], None]] = []
        self._awaiting: tuple[str, ...] = ()
        # Readiness as last computed, or None once the tree has changed since.
        self._ready: bool | None = None
        # The structure fingerprint as last digested, or None once the tree
        # has changed since: the dirty flag `_tree_changed` sets.
        self._structure_fingerprint: str | None = None
        # Moved by `_tree_changed`, once per tree event; see `structural_generation`.
        self._structural_generation = 0
        self._controller.set_on_property_changed_callback(self._on_property_changed)
        # Every event that can change what `is_ready()` answers, and every one
        # that can change the declared structure; see there and `_tree_changed`.
        self._controller.set_on_device_discovered_callback(self._tree_changed)
        self._controller.set_on_device_state_changed_callback(self._tree_changed)
        self._controller.set_on_device_removed_callback(self._tree_changed)
        self._controller.set_on_description_received_callback(self._tree_changed)
        # Records the subscriptions the tree walk needs; nothing reaches the
        # wire, because this object has no connection to reach it with.
        self._controller.start_discovery()

    # -- SchemaAdapter -----------------------------------------------------

    def topics_to_subscribe(self) -> list[str]:
        """One subscription covering the whole tree.

        Deliberately broader than the SDK's own per-device subscriptions,
        because the adapter is asked this once at connect and again after a
        reconnect — it has no way to add one when a child announces later. The
        flat adapter, retired in 3.11.0, took the same approach with
        `ebus/5/{serial}/#`; here the wildcard spans devices, since children are peers of the panel in the
        topic tree rather than nodes beneath it.
        """
        return [f"{HOMIE_DOMAIN}/{HOMIE_VERSION}/#"]

    def handle_message(self, topic: str, payload: str) -> None:
        """Route one message to the SDK callback that asked for it, keeping a clear a clear.

        A zero-length payload deletes a retained message, and Homie 5 spells an
        empty string differently, as one `0x00` byte, so that the two stay
        apart. The SDK decodes both to `""` and stores it, which would leave a
        property the panel cleared reading as one it published empty. So a
        clear of a value or `$target` the tree holds is applied here: the
        stored value goes, exactly as an unpublished one is absent, and
        property observers hear `None`. A clear of `$state` (the SDK's device
        removal) or `$description` still goes to the SDK, as does anything
        else. A `$description` cleared on its own makes the SDK log
        `descriptionParseError` at ERROR and keep the stale description; that
        is normally silent only because Homie clears `$state` first, after
        which the SDK no longer holds the device and ignores the rest.
        """
        if not payload and self._clear(topic):
            return
        self._routes.dispatch(topic, payload)

    def _clear(self, topic: str) -> bool:
        """Apply a clear of a value or target; False where the topic addresses none the tree holds.

        Only a device the controller holds is touched, the same test the SDK
        applies before storing a value. Any other clear goes on to dispatch,
        where a route the SDK still records for a device it dropped ignores it,
        and an unrouted one takes back what is held for its topic.

        A clear of a value that was never published changes nothing and is not
        reported. A cleared value is reported as a change, so it forgets the
        remembered readiness where a new value would; a cleared target is not,
        as no target change is.
        """
        address = _value_topic(topic)
        device = None if address is None else self._controller.get_device(address.device_id)
        if address is None or device is None:
            return False
        if address.target:
            _forget(device.property_targets, address.node_id, address.property_id)
        elif _forget(device.properties, address.node_id, address.property_id):
            self._notify(address.device_id, address.node_id, address.property_id, None)
        return True

    def is_ready(self) -> bool:
        """Ready when the whole declared tree has described itself.

        The flat schema gets its entire topology in one `$description`, so
        "described" and "complete" are the same event. Under parent/child the
        topology arrives as one description per device, and the root's says
        ready as soon as *its own* arrives — while its children are still
        landing. Treating that as ready hands the transport a panel with a
        handful of circuits and no model, which it reports as a healthy
        connection. So readiness waits for every device the tree declares.

        Completeness comes from `Controller.is_tree_complete()` rather than a
        walk of our own. It is the SDK's reconciling predicate for exactly this
        question, it terminates on a declared cycle, and having one
        implementation means our answer cannot drift from the tree the
        controller actually holds. `_awaiting_descriptions` survives as the
        diagnostic the predicate does not provide — which devices, not merely
        whether.

        This is a predicate, never a barrier: the transport consults it on every
        snapshot, so a device commissioned later correctly makes it False again
        until that device describes itself.

        Child *state* is deliberately not required. A commissioned DER that is
        currently offline publishes `lost` but keeps its retained description,
        and a panel should not fail to connect because a battery is unplugged.

        The model is required only when the root's description declares it: the
        panel's size comes from nowhere else, and a snapshot built a moment too
        early reports zero spaces, which leaves a consumer laying out the
        panel's positions with none to lay out. Asking only for what the panel
        itself promised keeps a firmware that omits the property connectable —
        it falls back to the drift warning in `panel_size_from_model`.

        **The answer is remembered until the tree changes.** The transport asks
        before and after every message, and walking the tree each time cost
        more than routing the message did (#223). Only the Controller's own
        events can move it: a device's first `$state`, a change of state, a
        removal, a `$description`, and the root's `info/model` value. Each
        forgets the answer and the next call works it out again. The events
        never work it out themselves, because a description is announced before
        the SDK has reconciled the children it declares.
        """
        if self._ready is None:
            self._ready = self._tree_ready()
        return self._ready

    def structural_generation(self) -> int:
        """How many tree events the Controller has reported to this adapter.

        The events `_tree_changed` receives: a device's first `$state`, a change
        of state (the SDK reports none for a `$state` repeating the one it
        holds), a removal, and a `$description`. Property values, the root's
        `info/model` among them, are not counted, although the model can move
        `is_ready()`: a value is a label, which `circuit_nodes_missing_names`
        waits for, not a change of shape.

        The Controller reports events for every child device it sees, whichever
        root it belongs to, so on a broker shared by several panels another
        panel's announcement moves this count too. Only an emulator shares a
        broker that way (a real panel runs its own), and the cost is bounded: a
        neighbour starting during this panel's wait restarts its quiet window
        for the length of that announcement, inside the transport's settle
        timeout, which no event extends.
        """
        return self._structural_generation

    def _tree_ready(self) -> bool:
        """What `is_ready()` answers, worked out from the tree as it stands."""
        root = self._controller.get_root(self._serial_number)
        if root is None or root.state != STATE_READY or not root.description:
            return False
        # Diagnostic first, and unconditionally, so the pending set stays
        # accurate: a tree that never completes then names the devices it is
        # waiting on instead of expiring as a bare 30-second connect timeout,
        # which `is_tree_complete()` alone cannot tell anyone.
        self._awaiting_descriptions(root)
        if not self._controller.is_tree_complete(self._serial_number):
            return False
        return self._model_arrived(root)

    def build_snapshot(self) -> SpanPanelSnapshot:
        root = self._require_root()
        children = self._children()
        snapshot = build_snapshot(root, children, structure_fingerprint=self._current_structure_fingerprint(root, children))
        self._report_positions_outside_model(snapshot)
        return snapshot

    def _current_structure_fingerprint(self, root: DiscoveredDevice, children: list[DiscoveredDevice]) -> str:
        """The structure fingerprint, digested again only after a tree event.

        Called once `_require_root` has found the tree ready, so the digest is
        always of a whole tree: while a declared device has yet to describe
        itself no snapshot is built and nothing is digested. Snapshots between
        tree events, in real-time mode one per property message, read the
        cached string.
        """
        if self._structure_fingerprint is None:
            self._structure_fingerprint = structure_fingerprint([root, *children])
        return self._structure_fingerprint

    def _report_positions_outside_model(self, snapshot: SpanPanelSnapshot) -> None:
        """Warn once per panel when its circuits occupy spaces outside its model's range.

        The snapshot keeps reporting the model's range, so such a circuit lies
        outside the positions a consumer lays out until the table is corrected.
        """
        if self._positions_reported:
            return
        outside = positions_outside_model(
            snapshot.model, (tab for circuit in snapshot.circuits.values() for tab in circuit.tabs)
        )
        if outside is None:
            return
        (first, last), (lowest, highest) = outside
        _LOGGER.warning(
            "Panel model %s has breaker positions %d-%d, but its circuits occupy spaces %d-%d; "
            "the snapshot reports the model's positions",
            snapshot.model,
            first,
            last,
            lowest,
            highest,
        )
        self._positions_reported = True

    def build_field_metadata(self) -> dict[str, FieldMetadata]:
        root = self._controller.get_root(self._serial_number)
        devices = [] if root is None else [root, *self._children()]
        return build_field_metadata(devices)

    def circuit_nodes_missing_names(self) -> list[str]:
        """Devices whose retained identity has not arrived yet.

        The transport polls this during connect so the first snapshot carries
        real names rather than falling back to identifiers.

        Readiness proves the tree's *shape* — every device the tree declares
        has described itself. It cannot prove the tree's *labels*: a
        description says which properties exist, and their retained values
        arrive as separate messages that may land after the last description
        does. That gap exists under the flat schema too; it just matters more
        here, because a DER is its own device and the integration registers it
        from this first snapshot.

        Named for the flat schema's circuits, where a missing name was the only
        way to get a placeholder. Under parent/child every mapped device has
        the same exposure, so a DER missing the model it declared is reported
        alongside a circuit missing its name.

        Only a declared label is waited for. A circuit-typed device whose
        description declares no `info/name` -- a meter outside the panel
        declares no `info` node at all -- has no name coming, and waiting for
        one would hold every connect and every tree rebuild to the full
        timeout.

        An inverter's feeding circuit is waited on too, because it decides the
        inverter's `pv_inverters` key, and a key that moved after the first
        snapshot would move every entity built on it. A circuit feeding nothing
        publishes no `connection/feeds-device-id` value at all, so an unvalued
        one is ambiguous; it is reported only while some inverter is still
        unplaced (no circuit feeds it and no lugs device names it as its
        source), which is the one case its value could still change a key.
        A battery's declared serial is waited on for the same reason: it is the
        battery's `batteries` key. So is a charger's: it is the charger's `evse`
        key (`harmonised_evse_keys`), and one built before it arrives is keyed by
        its device id instead.

        The panel itself is reported while a declared BESS waits on the
        panel's declared firmware version, which decides the BESS meter's frame.

        The feed, model and serial waits are bounded by `FEED_GRACE_S`. A DER
        may be published with no connection record pointing at it, and a
        declared model or serial may never be valued; then no value is coming.
        All land in the same burst as the circuits' names, so once every name
        and firmware version has arrived, a feed, model or serial still unvalued
        after the grace is taken as absent and reported once per device at
        INFO, rather than the transport warning after the full name timeout.
        An inverter whose feed was taken as absent is keyed by its device id,
        a battery whose serial was, by its feeding circuit or device id, and a
        charger whose serial was, by its device id; a model fills device
        metadata only, so one that lands later moves nothing.
        Each device's grace starts when it is first waited on alone and restarts
        whenever a name or firmware version is missing again, so a device that
        appears after another's grace has run gets a whole grace of its own.
        """
        roles = TreeRoles(self._children())
        missing = [
            circuit.device_id
            for circuit in roles.circuits
            if PROP_NAME in circuit.get_node_properties(NODE_INFO) and not circuit.get_property(NODE_INFO, PROP_NAME)
        ]
        missing.extend(self._firmware_version_pending(roles))
        ders = (*roles.bess, *roles.pvs, *roles.evse)
        graced = {
            device.device_id: f"{NODE_INFO}/{PROP_MODEL}"
            for device in ders
            if PROP_MODEL in device.get_node_properties(NODE_INFO) and device.get_property(NODE_INFO, PROP_MODEL) is None
        }
        # A battery's serial is its `batteries` key and a charger's its `evse`
        # key, so each is waited on as an inverter's feed is: a key that moved
        # after the first snapshot would move what a consumer bound to it.
        for keyed_by_serial in (*roles.bess, *roles.evse):
            if PROP_SERIAL_NUMBER in keyed_by_serial.get_node_properties(NODE_INFO) and (
                keyed_by_serial.get_property(NODE_INFO, PROP_SERIAL_NUMBER) is None
            ):
                graced.setdefault(keyed_by_serial.device_id, f"{NODE_INFO}/{PROP_SERIAL_NUMBER}")
        graced.update(
            (circuit_id, f"{NODE_CONNECTION}/{PROP_FEEDS_DEVICE_ID}")
            for circuit_id in _unvalued_feeds_for_unplaced_pvs(roles)
        )
        missing.extend(self._within_grace(graced, held=bool(missing)))
        return missing

    def _within_grace(self, pending: dict[str, str], *, held: bool) -> list[str]:
        """The devices of `pending` whose grace has not run out.

        `pending` maps each device to the declared `node/property` it has not
        valued. While `held`, something without a grace is still missing, so
        every device is waited on and no grace runs. A device whose grace runs
        out is reported once, and stops being waited on until its value arrives
        or a hold starts its grace again.
        """
        for device_id in self._grace_since.keys() - pending.keys():
            del self._grace_since[device_id]
        self._grace_reported &= pending.keys()
        if held:
            self._grace_since.clear()
            return list(pending)
        now = self._clock()
        waiting: list[str] = []
        for device_id, path in pending.items():
            if now - self._grace_since.setdefault(device_id, now) < FEED_GRACE_S:
                waiting.append(device_id)
            elif device_id not in self._grace_reported:
                _LOGGER.info("%s declares %s and has not published it; taking it as absent", device_id, path)
                self._grace_reported.add(device_id)
        return waiting

    def _firmware_version_pending(self, roles: TreeRoles) -> list[str]:
        """The panel itself, while a declared BESS waits on the panel's firmware version.

        The release build in the panel's `info/firmware-version` decides which
        frame the BESS meter is read in. A first snapshot built before it lands
        falls back to comparing signs with `power-flows/battery`, and a later one
        may read the other way, so the battery's power would flip once after
        connect. Only a declared property is waited on: a panel that does not
        promise one is never held for it.
        """
        root = self._controller.get_root(self._serial_number)
        if not roles.bess or root is None:
            return []
        if PROP_FIRMWARE_VERSION not in root.get_node_properties(NODE_INFO):
            return []
        if root.get_property(NODE_INFO, PROP_FIRMWARE_VERSION) is None:
            return [root.device_id]
        return []

    def find_node_by_type(self, type_str: str) -> str | None:
        """Return the id of the first device declaring `type_str` or a subtype of it.

        Named for the flat schema's nodes; under parent/child the same question
        is asked of devices, and the answer is a device id. A device typed
        ``…device.bess.hybrid`` is a ``…device.bess`` (`declares_class`), the
        same device the snapshot reads as the battery.
        """
        for device in self._children():
            if declares_class(device_type(device), type_str):
                return device.device_id
        return None

    # -- Command topics ----------------------------------------------------
    #
    # The adapter names the topic and the transport publishes it, so commanding
    # a panel needs no connection here either.

    def set_circuit_relay_target(self, circuit_id: str) -> ControlTarget | None:
        """Where this circuit's relay is commanded, or None if it may not be.

        **None where the panel declares the relay non-commandable**, by either of
        the two signals `relay_is_settable` reads. `control_target` is pure string
        formatting from a device id, so building the topic unconditionally aimed
        a write at a circuit the panel commissioned as always-on — every part of
        the refusal was already in the tree, and nothing consulted it.

        The consumer gating entity creation on `is_user_controllable` is not a
        substitute. Settability changes at runtime — re-commissioning a circuit
        in place cycles that child's `$state` and republishes its `$description`
        — so an entity can outlive its own controllability, and this is a public
        method any caller can reach without an entity at all.

        None also where no such device is in the tree, rather than formatting a
        topic for a circuit id nothing published.
        """
        device = self._child(circuit_id)
        if device is None or not relay_is_settable(device):
            return None
        return control_target(circuit_id, NODE_SWITCH, PROP_RELAY)

    def set_circuit_priority_target(self, circuit_id: str) -> ControlTarget | None:
        """Where this circuit's shed priority is written, or None if it may not be.

        The signal is `$settable` on `load-shed/priority` — the same attribute
        `priority_is_settable` reads for `SpanCircuitSnapshot.is_never_backup`,
        so a circuit this refuses is exactly one the snapshot already reports as
        never-backup. One reading, two surfaces.

        Deliberately independent of the relay: a locked relay keeps a settable
        priority on real panels, and `switch` 0.3 and `load-shed` 0.3 scope the
        two separately.
        """
        device = self._child(circuit_id)
        if device is None or not priority_is_settable(device):
            return None
        return control_target(circuit_id, NODE_LOAD_SHED, PROP_PRIORITY)

    def has_circuit(self, circuit_id: str) -> bool:
        """Whether the tree carries a circuit under this id.

        The type is the question, not mere membership. Every device in the tree
        is addressable by id — the BESS, the MID, the lugs, a charger — and none
        of them is a circuit, so answering on membership alone would report a
        BESS as a circuit whose relay the panel declares non-commandable. It
        declares no relay at all. The class is the answer rather than the exact
        type, so a subtyped circuit the snapshot reads into `circuits` is a
        circuit here too.

        A child that has not described itself yet reads as absent, because it
        has declared nothing: type, nodes and properties all arrive together in
        one `$description`, so there is no state in which it is known to be a
        circuit and unknown whether its controls are settable.

        This is a diagnostic, deliberately not a gate on the two target builders
        above. Those refuse on the *declaration*, which is the specification's
        rule and is what authorises a write; adding a type check in front of it
        would put a second, weaker rule where the authorisation lives.
        """
        device = self._child(circuit_id)
        return device is not None and declares_class(device_type(device), TYPE_CIRCUIT)

    def set_dominant_power_source_target(self) -> ControlTarget | None:
        """The settable successor: `shed/asserted-islanding-state` on the panel.

        `dominant-power-source` split in two. The read half became
        `grid/grid-forming-entity` on the MID; this is the write half, and it is
        the only settable one, so it is what a caller of
        `set_dominant_power_source` is reaching for.

        The catalog scopes it to exactly the case the control exists to serve:
        "consulted only while the host has lost or degraded communication with
        the device that senses that state (its MID / BESS)". Concretely — comms
        to the BESS drop, the grid returns, the user asserts the grid is up, and
        the BESS stops discharging. Returning None here, as this did until the
        successor was decided, left that recovery unavailable during an outage.

        **The panel decides whether a write takes effect, by its own link to the
        battery.** It accepts `ON_GRID` or `OFF_GRID` only while the battery's
        `status/communication-state` is not `OK`; otherwise it ignores the write
        and the published value does not change. A lost MID alone does not make
        the write eligible. `NONE` is always ignored.

        **None unless the panel declares the assertion `$settable`**, the same
        refusal `set_circuit_relay_target` makes. Absence of the declaration,
        or of the property, authorizes nothing (see
        `description.declared_settable`).

        Payload translation is not optional: the flat enum this protocol speaks
        is not the one the panel accepts. See `dominant_power_source_payload`.
        """
        root = self._controller.get_root(self._serial_number)
        if not declared_settable(node_properties(root, NODE_SHED).get(PROP_ASSERTED_ISLANDING_STATE)):
            return None
        return control_target(self._serial_number, NODE_SHED, PROP_ASSERTED_ISLANDING_STATE)

    def dominant_power_source_payload(self, value: str) -> str | None:
        """Translate a flat `dominant-power-source` value into an assertion.

        The published protocol speaks flat's vocabulary — `GRID`, `BATTERY`,
        `PV`, `GENERATOR`, `NONE`, `UNKNOWN` — because that is the contract
        callers were written against. The panel accepts `NONE`, `ON_GRID`,
        `OFF_GRID`. Publishing the caller's string unchanged would put a value
        outside the enum on the wire.

        The narrowing loses nothing, because the six values were a *source
        class* pressed into service as a manual override and the job only ever
        needed on-grid or off-grid. Anything not recognized returns None rather
        than guessing, so the transport refuses the command instead of
        asserting something the user did not ask for.

        **`NONE` and `UNKNOWN` are refused too.** The panel ignores a written
        `NONE`, so publishing one would report a clear that never happened. An
        assertion clears itself once the panel's link to the battery recovers.
        """
        return {
            "GRID": "ON_GRID",
            "BATTERY": "OFF_GRID",
            "PV": "OFF_GRID",
            "GENERATOR": "OFF_GRID",
        }.get(value.strip().upper())

    def set_evse_charge_limit_target(self, node_id: str) -> ControlTarget | None:
        """Where one charger's charge-current limit is written, or None.

        Every part of the topic is resolved at runtime. The device id comes from
        matching `node_id` — the snapshot's harmonised key, which is the
        charger's *serial* wherever it publishes one — back to the device the
        tree actually carries, because the topic is addressed by device id and
        those two are different strings on every panel that publishes a serial.
        The node and property come from the charger's own `$description` through
        `resolve_charge_limit`, so no spelling is baked in here.

        **None where the property is not declared settable**, which is the
        refusal this control exists to make safe. Absence of `$settable` reads as
        read-only (see `charge_limit`), so a charger that declares only its
        commissioned ceiling gets no set topic at all rather than one aimed at a
        property the panel will reject — or worse, accept.
        """
        writable = self._writable_charge_limit(node_id)
        if writable is None:
            return None
        device, surface, limit = writable
        return control_target(device.device_id, surface.node, limit.property_id)

    def evse_charge_limit_payload(self, node_id: str, amps: int) -> str | None:
        """The payload to publish for `amps`, or None if it may not be published.

        Refuses above the commissioned ceiling. `charge-limit` 0.1 states it as a
        MUST — `owner-limit` "MUST be `<= installer-max`" — and the ceiling is
        derated hardware protection (breaker rating, J1772), so publishing past
        it is the one write here with a physical consequence. The panel would be
        entitled to clamp, reject, or fault; a consumer that clamped silently on
        this side would report a limit the charger is not enforcing.

        Negative amps are refused for the same reason and no other: a
        charge-only EVSE cannot be told to export by lowering a ceiling, so a
        negative value is not a smaller limit but a malformed one.

        **Refuses outside the range the limit declares.** Firmware r202639
        publishes `<min>:<commissioned maximum>` as the limit's `$format`
        (`6:32`), so a value under the minimum is refused here instead of being
        published for the panel to reject or misapply. A declared maximum
        tighter than the ceiling applies too. A format that is absent, or that
        cannot be read as an integer range, bounds nothing extra and the
        ceiling rule above still holds.

        **Refuses every value while a declared ceiling cannot be read.** A
        charger that declares a ceiling and has not published it, or has
        published a value that is not a finite number, states a protection this
        cannot check, so no write is published until it can be. Allowing the
        write would treat an unreadable hardware limit as no limit at all.

        A charger that declares no ceiling is not second-guessed — the catalog
        makes `installer-max` a SHOULD, and the values that bound the write are
        the ones the panel published, not ones this library invents. With no
        ceiling, a maximum declared in the limit's `$format` still bounds the
        write; with neither, nothing does.
        """
        writable = self._writable_charge_limit(node_id)
        if writable is None or amps < 0:
            return None
        device, surface, limit = writable
        ceiling = surface.ceiling
        if ceiling is not None:
            commissioned = integer(device, surface.node, ceiling.property_id)
            if commissioned is None or amps > commissioned:
                return None
        if limit.bounds is not None:
            minimum, maximum = limit.bounds
            if (minimum is not None and amps < minimum) or (maximum is not None and amps > maximum):
                return None
        return str(amps)

    def register_property_callback(self, callback: Callable[[str, str, str, str | None], None]) -> Callable[[], None]:
        """Subscribe to per-property updates: `(device_id, node_id, property_id, value)`.

        `value` is `None` when the panel clears a value it had published.
        """
        self._property_callbacks.append(callback)

        def _unregister() -> None:
            if callback in self._property_callbacks:
                self._property_callbacks.remove(callback)

        return _unregister

    # -- internals ---------------------------------------------------------

    def _writable_charge_limit(
        self, node_id: str
    ) -> tuple[DiscoveredDevice, ChargeLimitSurface, ChargeLimitProperty] | None:
        """The charger `node_id` names, its charge-limit surface, and the settable half.

        One resolution for both command methods, so the topic a write goes to
        and the ceiling it is checked against can never come from different
        chargers or different spellings. `None` means there is nothing to write:
        no such charger, no charge-limit node on it, or a limit the charger does
        not declare settable.

        The lookup goes through `harmonised_evse_keys`, the same function the
        snapshot keys its EVSE map with, because `node_id` is a key out of that
        map. Rebuilding the rule here is how a control ends up addressing the
        wrong charger the day the harmonisation changes.
        """
        for device, key in harmonised_evse_keys(TreeRoles(self._children()).evse).items():
            if key != node_id:
                continue
            surface = resolve_charge_limit(device)
            if surface is None or surface.limit is None or not surface.limit.settable:
                return None
            return device, surface, surface.limit
        return None

    def export_masked_tree(self) -> MaskedTree | None:
        """The device tree the adapter holds, masked, or None before the root has described itself.

        Computed at call time and not gated on `is_ready()`: a tree that has not
        finished arriving is exactly when a diagnostic is wanted, and
        `metadata["tree_complete"]` says whether this one is whole.
        """
        root = self._controller.get_root(self._serial_number)
        if root is None or root.description is None:
            return None
        return export_masked_tree(
            root,
            self._children(),
            producer=_PRODUCER,
            tree_complete=self._controller.is_tree_complete(self._serial_number),
        )

    def _require_root(self) -> DiscoveredDevice:
        """The root, or a clear error if discovery has not finished.

        Checks readiness rather than existence: `start_discovery` pre-creates
        the root entry so descendants have somewhere to attach, so the device
        object exists from construction and proves nothing on its own.
        """
        root = self._controller.get_root(self._serial_number)
        if root is None or not self.is_ready():
            raise RuntimeError(f"Device tree for {self._serial_number!r} is not ready; build_snapshot called too early")
        return root

    def _children(self) -> list[DiscoveredDevice]:
        return list(self._controller.get_descendants(self._serial_number))

    def _child(self, device_id: str) -> DiscoveredDevice | None:
        """One descendant by wire id, or None if the tree carries no such device.

        Searched rather than indexed because the tree is repopulated on every
        reconnect and a cached map would answer for a panel that is being
        replaced. Fourteen devices on a full enclosure makes the linear scan
        irrelevant beside a broker round trip.
        """
        for device in self._children():
            if device.device_id == device_id:
                return device
        return None

    def _awaiting_descriptions(self, root: DiscoveredDevice) -> tuple[str, ...]:
        """Devices the tree declares that have not described themselves yet.

        Walks declarations rather than discoveries, and at any depth: a child
        may declare children of its own, and those count too. Logged when the
        set changes, because the alternative diagnostic for a tree that never
        completes is a bare 30-second connect timeout.
        """
        described = {device.device_id: device for device in self._children() if device.description is not None}
        awaiting = {
            child_id
            for device in (root, *described.values())
            for child_id in device.children_ids
            if child_id not in described
        }
        pending = tuple(sorted(awaiting))
        if pending != self._awaiting:
            self._awaiting = pending
            if pending:
                _LOGGER.debug("Waiting on %d declared devices: %s", len(pending), ", ".join(pending))
        return pending

    def _model_arrived(self, root: DiscoveredDevice) -> bool:
        """Whether the panel has published the model it said it would."""
        if PROP_MODEL not in root.get_node_properties(NODE_INFO):
            return True
        return root.get_property(NODE_INFO, PROP_MODEL) is not None

    def _on_property_changed(
        self, device_id: str, node_id: str, property_id: str, value: str | None, _old: str | None
    ) -> None:
        """Fan a Controller property change out to registered consumers.

        Signature adapts the SDK's five arguments to the protocol's four: the
        protocol has no place for the previous value, and consumers that need
        one keep it themselves. `value` is `None` where the SDK, from 0.28.0,
        reports a cleared value; `_clear` applies a clear before the SDK sees
        it, so that is the SDK's contract rather than a path taken today.
        """
        self._notify(device_id, node_id, property_id, value)

    def _notify(self, device_id: str, node_id: str, property_id: str, value: str | None) -> None:
        """Report one property's new value, `None` once cleared, after forgetting what it invalidates."""
        # The one value readiness waits on.
        if (device_id, node_id, property_id) == (self._serial_number, NODE_INFO, PROP_MODEL):
            self._ready = None
        for callback in list(self._property_callbacks):
            callback(device_id, node_id, property_id, value)

    def _tree_changed(self, *_event: object) -> None:
        """Forget the remembered readiness and structure fingerprint. Accepts any of the Controller's tree events.

        Of the four events registered here, two are how the declared structure
        changes in ebus-sdk 0.22.0: a `$description` received, which is the only
        path a declaration enters the tree by, and a device removed, which the
        SDK reports both for a cleared `$state` and for every descendant it
        drops when a parent stops declaring it. A device first discovered, or
        changing state, changes no declaration, so the digest that follows
        finds the structure it found before.

        All four move `structural_generation`: each can change what `is_ready()`
        answers, which is what the transport's quiet window watches.
        """
        self._ready = None
        self._structure_fingerprint = None
        self._structural_generation += 1

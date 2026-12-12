"""The parent/child adapter behind the SchemaAdapter protocol.

Driven by replaying the captured tree through `handle_message`, which is exactly
how the transport feeds it — so these exercise the SDK's real discovery path
(root ready, then each child) rather than a stubbed tree.
"""

from __future__ import annotations

import copy
import json
import logging
import random

import pytest

from ebus_sdk import Controller
from reference_payloads.schema_one import RetainedTopicTree, parent_child_tree
from span_panel_api.adapters import _derive_required_members
from span_panel_api.models import V2HomieSchema
from span_panel_api.protocol import SchemaAdapter
from span_panel_api_schema_1 import SchemaOneAdapter
from span_panel_api_schema_1.adapter import FEED_GRACE_S

_TREE = parent_child_tree()

PANEL = "example-40t-001"
SOLAR_CIRCUIT = "573066aaddd7b75114c4563ce3af18c4"
KITCHEN_CIRCUIT = "0ab966b95f92a6a51ec548485aa85f54"
"""A controllable circuit. `SOLAR_CIRCUIT` is the capture's locked one, so it is
the wrong circuit to ask a question about topic *shape* -- it has no relay topic
at all. See `test_schema_one_control_refusal.py`."""


def _schema() -> V2HomieSchema:
    return V2HomieSchema(
        firmware_version="spanos2/r202633/01",
        types_schema_hash="sha256:test",
        types={},
        data_model_version="1.0",
    )


def _feed(
    adapter: SchemaOneAdapter,
    device_ids: list[str] | None = None,
    omit: tuple[str, ...] = (),
    tree: RetainedTopicTree = _TREE,
) -> None:
    """Replay retained topics the way the broker would deliver them.

    The panel first by default, which is the friendly order — the SDK gates a
    child's subscription on its parent reaching `ready`, so anything earlier
    has no route yet. The transport holds those messages until the route
    appears; `test_children_before_the_panel` covers the unfriendly order,
    which a broker is equally entitled to replay.
    """
    for topic, payload in _retained(device_ids, omit, tree):
        adapter.handle_message(topic, payload)


def _retained(
    device_ids: list[str] | None = None,
    omit: tuple[str, ...] = (),
    tree: RetainedTopicTree = _TREE,
) -> list[tuple[str, str]]:
    """The messages `_feed` delivers, in the order it delivers them."""
    messages: list[tuple[str, str]] = []
    for device_id in device_ids or [PANEL, *[d for d in tree if d != PANEL]]:
        topics = tree[device_id]
        prefix = f"ebus/5/{device_id}"
        messages.append((f"{prefix}/$description", topics["$description"]))
        messages.append((f"{prefix}/$state", topics["$state"]))
        messages.extend(
            (f"{prefix}/{topic}", value)
            for topic, value in topics.items()
            if not topic.startswith("$") and topic not in omit
        )
    return messages


@pytest.fixture(name="adapter")
def _adapter() -> SchemaOneAdapter:
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter)
    return adapter


def test_it_satisfies_the_schema_adapter_protocol() -> None:
    missing = [m for m in _derive_required_members(SchemaAdapter) if not hasattr(SchemaOneAdapter, m)]

    assert missing == []
    assert SchemaOneAdapter.schema_major == "schema_1"
    assert SchemaOneAdapter.SUPPORTS_DATA_MODEL_VERSIONS == (">=1.0", "<2.0")


def test_construction_touches_no_connection() -> None:
    """The transport builds a parser before a connection exists, so this must
    work with nothing to talk to."""
    adapter = SchemaOneAdapter(PANEL, _schema())

    assert adapter.is_ready() is False


def test_one_broad_subscription_covers_the_whole_tree() -> None:
    """Children are peers of the panel in the topic tree, so the wildcard spans
    devices. The adapter is asked this once and cannot add more later."""
    assert SchemaOneAdapter(PANEL, _schema()).topics_to_subscribe() == ["ebus/5/#"]


def test_replaying_the_tree_makes_it_ready(adapter: SchemaOneAdapter) -> None:
    assert adapter.is_ready() is True


def test_children_before_the_panel_still_yields_the_whole_tree(adapter: SchemaOneAdapter) -> None:
    """A broker replays its retained store in whatever order it likes.

    Found by the live reconnect check, not by review: seeded in this order the
    panel parsed as ready with zero circuits — a complete, silent loss that
    reported itself as a healthy connection.
    """
    reversed_order = [*[d for d in _TREE if d != PANEL], PANEL]
    late = SchemaOneAdapter(PANEL, _schema())
    _feed(late, reversed_order)

    assert late.is_ready() is True
    assert _fingerprint(late) == _fingerprint(adapter)


def _fingerprint(adapter: SchemaOneAdapter) -> tuple[str, int, int, list[str]]:
    snapshot = adapter.build_snapshot()
    return (
        snapshot.serial_number,
        snapshot.panel_size,
        len(snapshot.circuits),
        sorted(snapshot.evse),
    )


def test_a_panel_that_never_becomes_ready_is_not_ready() -> None:
    """The SDK gates child subscription on the parent's ready edge, so a
    non-ready panel yields nothing — silently, which is why it is asserted."""
    adapter = SchemaOneAdapter(PANEL, _schema())
    prefix = f"ebus/5/{PANEL}"
    adapter.handle_message(f"{prefix}/$description", _TREE[PANEL]["$description"])
    adapter.handle_message(f"{prefix}/$state", "disconnected")

    assert adapter.is_ready() is False


def test_a_root_whose_children_are_still_arriving_is_not_ready() -> None:
    """The root reaches ready as soon as *its own* description lands.

    Trusting that hands the transport a panel with a few circuits and no model
    — which it reports as a healthy connection. Found by the live reconnect
    check: the first connect parsed 4 of 37 circuits and nothing said so.
    """
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, [PANEL])

    assert adapter.is_ready() is False


def test_readiness_goes_back_to_false_when_the_panel_declares_a_new_child(adapter: SchemaOneAdapter) -> None:
    """Readiness is a reconciling predicate, not a barrier that latches.

    A Homie tree grows out of band: commission a circuit and the panel
    republishes a `$description` naming a child nobody has heard from. The
    common consumer defect is to treat the first ready as settled and stop
    reconciling, so the new device is never seen — a failure that moves from
    startup to steady state, which makes it harder to find rather than less
    real. `ebus-sdk`'s `doc/consuming-a-homie-tree.md` names it the one-shot
    barrier.

    The transport consults `is_ready()` on every snapshot, so this must fall
    back to False and recover once the newcomer describes itself.
    """
    assert adapter.is_ready() is True

    description = json.loads(_TREE[PANEL]["$description"])
    description["children"] = [*description.get("children", []), "circuit-38"]
    adapter.handle_message(f"ebus/5/{PANEL}/$description", json.dumps(description))

    assert adapter.is_ready() is False, "a declared but unheard-of child left readiness latched True"

    adapter.handle_message(
        "ebus/5/circuit-38/$description",
        json.dumps({"homie": "5.0", "name": "New circuit", "type": "energy.ebus.device.circuit", "nodes": {}}),
    )
    adapter.handle_message("ebus/5/circuit-38/$state", "ready")

    assert adapter.is_ready() is True, "readiness did not recover once the new child described itself"


def test_an_offline_child_does_not_block_readiness(adapter: SchemaOneAdapter) -> None:
    """A commissioned DER that is unplugged publishes `lost` but keeps its
    retained description. A panel must not fail to connect over it."""
    adapter.handle_message("ebus/5/bess/$state", "lost")

    assert adapter.is_ready() is True


def test_readiness_waits_for_the_model_the_panel_declared() -> None:
    """Panel size comes from nowhere else, and a snapshot built a moment early
    reports zero spaces — leaving a consumer that lays out the panel's positions
    with none to lay out."""
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, omit=("info/model",))

    assert adapter.is_ready() is False

    adapter.handle_message(f"ebus/5/{PANEL}/info/model", _TREE[PANEL]["info/model"])

    assert adapter.is_ready() is True
    assert adapter.build_snapshot().panel_size == 40


def test_a_panel_that_declares_no_model_still_connects() -> None:
    """Waiting for a property the firmware never promised would make one
    missing field fatal. The drift warning already covers the consequence."""
    description = json.loads(_TREE[PANEL]["$description"])
    del description["nodes"]["info"]["properties"]["model"]
    adapter = SchemaOneAdapter(PANEL, _schema())
    adapter.handle_message(f"ebus/5/{PANEL}/$description", json.dumps(description))
    adapter.handle_message(f"ebus/5/{PANEL}/$state", _TREE[PANEL]["$state"])
    _feed(adapter, [d for d in _TREE if d != PANEL])

    assert adapter.is_ready() is True
    assert adapter.build_snapshot().panel_size == 0


# ---------------------------------------------------------------------------
# Readiness is remembered between messages
#
# The transport asks `is_ready()` before and after every message, and walking
# the tree each time cost more than routing the message did (#223). The answer
# is kept until the tree changes. Each check below asks after every message,
# as the transport does, and compares the answer with an adapter that has seen
# the same messages and is asked for the first time.
# ---------------------------------------------------------------------------


def _readiness_after_each(messages: list[tuple[str, str]], *, from_message: int = 0) -> list[bool]:
    """Readiness after each message past `from_message`, each checked against a fresh adapter."""
    adapter = SchemaOneAdapter(PANEL, _schema())
    answers: list[bool] = []
    for count, (topic, payload) in enumerate(messages, start=1):
        adapter.handle_message(topic, payload)
        remembered = adapter.is_ready()
        if count <= from_message:
            continue
        fresh = SchemaOneAdapter(PANEL, _schema())
        for earlier in messages[:count]:
            fresh.handle_message(*earlier)
        assert remembered is fresh.is_ready(), f"readiness was stale after {topic} = {payload!r}"
        answers.append(remembered)
    return answers


def _panel_description(**changes: object) -> str:
    description = json.loads(_TREE[PANEL]["$description"])
    description.update(changes)
    return json.dumps(description)


def _shuffled(seed: int) -> list[tuple[str, str]]:
    messages = _retained()
    random.Random(seed).shuffle(messages)
    return messages


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param(_retained(), id="panel-first"),
        pytest.param(_retained([*[d for d in _TREE if d != PANEL], PANEL]), id="children-first"),
        *(pytest.param(_shuffled(seed), id=f"shuffled-{seed}") for seed in (1, 2, 3)),
    ],
)
def test_readiness_follows_every_message_of_a_replay(messages: list[tuple[str, str]]) -> None:
    """A broker replays its retained store in any order, `$state` before
    `$description` and children before parents included."""
    answers = _readiness_after_each(messages)

    assert answers[-1] is True


def test_readiness_follows_the_panel_leaving_ready_and_returning() -> None:
    base = _retained()
    messages = [*base, (f"ebus/5/{PANEL}/$state", "init"), (f"ebus/5/{PANEL}/$state", "ready")]

    assert _readiness_after_each(messages, from_message=len(base)) == [False, True]


def test_readiness_follows_a_child_that_is_removed_and_returns() -> None:
    """An empty retained `$state` removes a device; the panel still declares it."""
    base = _retained()
    prefix = f"ebus/5/{KITCHEN_CIRCUIT}"
    messages = [
        *base,
        (f"{prefix}/$state", ""),
        (f"{prefix}/$state", "ready"),
        (f"{prefix}/$description", _TREE[KITCHEN_CIRCUIT]["$description"]),
    ]

    assert _readiness_after_each(messages, from_message=len(base)) == [False, False, True]


def test_readiness_follows_the_panel_withdrawing_a_child_it_was_waiting_on() -> None:
    """A device commissioned and decommissioned before it ever described itself."""
    base = _retained()
    children = json.loads(_TREE[PANEL]["$description"])["children"]
    messages = [
        *base,
        (f"ebus/5/{PANEL}/$description", _panel_description(children=[*children, "circuit-38"])),
        (f"ebus/5/{PANEL}/$description", _TREE[PANEL]["$description"]),
    ]

    assert _readiness_after_each(messages, from_message=len(base)) == [False, True]


def test_readiness_follows_the_panel_redeclaring_its_model() -> None:
    """Whether the model is waited for is itself read from the panel's description."""
    base = _retained(omit=("info/model",))
    description = json.loads(_TREE[PANEL]["$description"])
    del description["nodes"]["info"]["properties"]["model"]
    messages = [
        *base,
        (f"ebus/5/{PANEL}/$description", json.dumps(description)),
        (f"ebus/5/{PANEL}/$description", _TREE[PANEL]["$description"]),
        (f"ebus/5/{PANEL}/info/model", _TREE[PANEL]["info/model"]),
    ]

    assert _readiness_after_each(messages, from_message=len(base)) == [True, False, True]


def test_readiness_follows_a_childless_panel_whose_state_arrives_last() -> None:
    """The panel's first `$state` is the only change here, and nothing else
    re-examines the tree after it."""
    panel = {topic: value for topic, value in _TREE[PANEL].items() if not topic.startswith("$")}
    prefix = f"ebus/5/{PANEL}"
    messages = [
        (f"{prefix}/$description", _panel_description(children=[])),
        *((f"{prefix}/{topic}", value) for topic, value in panel.items()),
        (f"{prefix}/$state", "ready"),
    ]

    answers = _readiness_after_each(messages)

    assert answers[-1] is True
    assert not any(answers[:-1])


def test_a_reading_or_a_rename_does_not_walk_the_tree(adapter: SchemaOneAdapter, monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-message cost #223 measured: values change constantly and
    readiness never depends on them."""
    assert adapter.is_ready() is True
    walks = 0
    is_tree_complete = Controller.is_tree_complete

    def counting(controller: Controller, root_id: str) -> bool:
        nonlocal walks
        walks += 1
        return is_tree_complete(controller, root_id)

    monkeypatch.setattr(Controller, "is_tree_complete", counting)
    prefix = f"ebus/5/{KITCHEN_CIRCUIT}"

    adapter.handle_message(f"{prefix}/meter/active-power", "-250.0")
    assert adapter.is_ready() is True
    adapter.handle_message(f"{prefix}/info/name", "Kitchen island")
    assert adapter.is_ready() is True

    assert walks == 0
    assert adapter.build_snapshot().circuits[KITCHEN_CIRCUIT].name == "Kitchen island"


def test_snapshot_is_built_from_the_discovered_tree(adapter: SchemaOneAdapter) -> None:
    snapshot = adapter.build_snapshot()

    assert snapshot.serial_number == PANEL
    assert snapshot.panel_size == 40
    assert snapshot.circuits[SOLAR_CIRCUIT].name == "Solar Inverter"
    assert snapshot.battery.soe_percentage == pytest.approx(50.4)
    # The tree's 6 circuits and nothing else: unoccupied positions are not circuits.
    assert len(snapshot.circuits) == 6


def test_building_a_snapshot_before_discovery_fails_loudly() -> None:
    adapter = SchemaOneAdapter(PANEL, _schema())

    with pytest.raises(RuntimeError, match="not ready"):
        adapter.build_snapshot()


# ---------------------------------------------------------------------------
# Field metadata
# ---------------------------------------------------------------------------


def test_field_metadata_takes_units_from_the_tree(adapter: SchemaOneAdapter) -> None:
    metadata = adapter.build_field_metadata()

    assert metadata["circuit.instant_power_w"].unit == "W"
    assert metadata["circuit.instant_power_w"].datatype == "float"
    assert metadata["circuit.current_a"].unit == "A"
    assert metadata["panel.l1_voltage"].unit == "V"
    assert metadata["battery.soe_percentage"].unit == "%"
    # The BESS's own meter and status nodes, mapped so the pair gets unit and
    # datatype validation and the resolved/unresolved signal. The row describes
    # the property; the sign flip `build_battery` applies is not a unit change.
    assert metadata["battery.power_w"].unit == "W"
    assert metadata["battery.power_w"].datatype == "float"
    assert metadata["battery.communication_state"].unit is None
    assert metadata["battery.communication_state"].datatype == "enum"


def test_no_property_declares_an_abstract_unit() -> None:
    """Units must reach Home Assistant renderable, not as a catalog token.

    eBus catalogs may carry an abstract `unit: "energy"` rather than a concrete
    one, which a device resolves in its own `$description`. Reading the runtime
    description is what keeps us clear of it — but only as long as the panel
    resolves it too, and the symptom if it stops is an entity whose unit reads
    the literal string. Asserted against the captured tree for the same reason
    the flat adapter asserts its schema facts: a silent absence needs a signal
    that does not depend on anyone noticing it.
    """
    abstract = {"energy", "power", "current", "voltage"}
    declared = {
        properties.get("unit")
        for device in _TREE.values()
        for node in json.loads(device["$description"]).get("nodes", {}).values()
        for properties in node.get("properties", {}).values()
    }

    assert not declared & abstract, f"abstract unit tokens in the captured tree: {sorted(declared & abstract)}"


def test_the_downstream_lugs_fields_carry_metadata(adapter: SchemaOneAdapter) -> None:
    """Five fields were populated with no metadata behind them until 2026-08-08.

    `_PROPERTY_FIELD_MAP` keys on (device type, node, property), and the two lugs
    devices match on all three — same `energy.ebus.device.lugs`, same `meter`
    node, same properties — so one row per property is all it can hold, and those
    rows went to the `upstream_*` paths. The snapshot mapper never had the problem
    because it resolves the pair by `info/direction`.

    The consequence was not a wrong value but an absent guard:
    `schema_validation.py` cross-checks the integration's declared unit against
    this table, so five sensors had nothing to check against — and they are the
    feedthrough readings, which the lugs fidelity gap already makes the least
    testable part of the surface.
    """
    metadata = adapter.build_field_metadata()

    assert metadata["panel.feedthrough_power_w"].unit == "W"
    assert metadata["panel.feedthrough_energy_consumed_wh"].unit == "Wh"
    assert metadata["panel.feedthrough_energy_produced_wh"].unit == "Wh"
    assert metadata["panel.downstream_l1_current_a"].unit == "A"
    assert metadata["panel.downstream_l2_current_a"].unit == "A"


def test_the_upstream_lugs_fields_are_not_displaced(adapter: SchemaOneAdapter) -> None:
    """Held separately because the two lugs resolve through different paths now.

    The upstream fields come from the table; the downstream ones from a
    direction-resolved lookup layered over it. A change that made the second
    overwrite the first would leave both sets present and both describing the
    same device, which reads as working.
    """
    metadata = adapter.build_field_metadata()

    assert metadata["panel.upstream_l1_current_a"].unit == "A"
    assert metadata["panel.upstream_l2_current_a"].unit == "A"
    assert metadata["panel.instant_grid_power_w"].unit == "W"


def test_both_bess_identity_fields_are_described(adapter: SchemaOneAdapter) -> None:
    """Class B of the survival analysis, which was misdiagnosed and is now closed.

    It recorded `battery.serial_number` and `battery.software_version` as having "no
    mapping at all… simply never picked up". `build_battery` has always read both. What
    was missing was the *value*: the producer published no BESS identity, so both read
    `None`, and an unpopulated field was mistaken for an unmapped one.

    `serial_number` got its row when the producer started publishing `info/serial-number`.
    `software_version` was deliberately withheld while the BESS declared
    `info/firmware-version` and never sent it — describing it would have advertised a
    reading that never arrives, the one thing the metadata builder's docstring refuses.

    panelbench now supplies a placeholder firmware version, so the declaration is no
    longer empty and the row is honest. Synthetic: it attests the mapping, not what real
    firmware sends, which the delta document records rather than letting a config change
    launder into a fidelity claim.
    """
    metadata = adapter.build_field_metadata()

    assert metadata["battery.serial_number"].datatype == "string"
    assert metadata["battery.serial_number"].unit is None
    assert metadata["battery.software_version"].datatype == "string"
    assert metadata["battery.software_version"].unit is None


def test_the_downstream_fields_need_a_downstream_device() -> None:
    """The strongest available check, and worth saying why it is not stronger.

    **Which** lugs device the lookup resolves cannot be asserted here. Both
    declare byte-identical `meter` metadata — same five properties, same units —
    so swapping `upstream=False` for `upstream=True` produces exactly the same
    result, verified by mutation. That is the fidelity gap §5.3 of the survival
    analysis records, reappearing one layer up: with the two devices
    indistinguishable, a correct resolution and a swapped one are the same
    output.

    What *is* checkable is that these fields come from a resolved device at all
    rather than leaking out of the table. Feed a tree with no downstream lugs and
    they must be absent, while the upstream fields survive untouched.
    """
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, device_ids=[device for device in _TREE if device != "lugs-downstream"])

    metadata = adapter.build_field_metadata()

    for absent in (
        "panel.feedthrough_power_w",
        "panel.feedthrough_energy_consumed_wh",
        "panel.feedthrough_energy_produced_wh",
        "panel.downstream_l1_current_a",
        "panel.downstream_l2_current_a",
    ):
        assert absent not in metadata, f"{absent} was described with no device to describe"

    assert metadata["panel.upstream_l1_current_a"].unit == "A"


def test_field_metadata_omits_fields_the_mapper_declines(adapter: SchemaOneAdapter) -> None:
    """Advertising a unit for a reading that never arrives would have the
    integration validate against a field nothing populates."""
    metadata = adapter.build_field_metadata()

    assert "panel.dominant_power_source" not in metadata
    assert "panel.grid_islandable" not in metadata
    assert "pv.relative_position" not in metadata


def test_field_metadata_is_empty_before_discovery() -> None:
    assert SchemaOneAdapter(PANEL, _schema()).build_field_metadata() == {}


# ---------------------------------------------------------------------------
# Commands — the adapter names the topic, the transport publishes it
# ---------------------------------------------------------------------------


def test_command_topics_address_the_child_device(adapter: SchemaOneAdapter) -> None:
    """Under parent/child a circuit is its own device, so its command topic is
    rooted at the circuit rather than nested under the panel."""
    relay = adapter.set_circuit_relay_target(KITCHEN_CIRCUIT)
    priority = adapter.set_circuit_priority_target(KITCHEN_CIRCUIT)

    assert relay is not None and relay.topic == f"ebus/5/{KITCHEN_CIRCUIT}/switch/relay/set"
    assert priority is not None and priority.topic == f"ebus/5/{KITCHEN_CIRCUIT}/load-shed/priority/set"


def test_dominant_power_source_writes_the_panel_assertion(adapter: SchemaOneAdapter) -> None:
    """It split in two; this is the settable half, on the panel's shed node.

    Returned None until 2026-08-08, which left a real capability unreachable:
    comms to the BESS drop, the grid returns, and the user has no way to assert
    that it is up so the BESS stops discharging. The panel offered the control
    the whole time — `shed/asserted-islanding-state`, `settable=True` — and the
    adapter simply never named it.
    """
    assert adapter.set_dominant_power_source_target().topic == f"ebus/5/{PANEL}/shed/asserted-islanding-state/set"


def test_the_flat_vocabulary_is_translated_not_forwarded(adapter: SchemaOneAdapter) -> None:
    """The published protocol speaks flat's enum; the panel accepts a different one.

    Forwarding the caller's string would publish a value outside
    `NONE,ON_GRID,OFF_GRID` and the panel would reject it. The narrowing loses
    nothing real: six *source classes* were pressed into service as a manual
    override, and the override only ever needed on-grid, off-grid, or nothing.
    """
    assert adapter.dominant_power_source_payload("GRID") == "ON_GRID"

    for off_grid in ("BATTERY", "PV", "GENERATOR"):
        assert adapter.dominant_power_source_payload(off_grid) == "OFF_GRID", off_grid


def test_no_assertion_is_refused_rather_than_published(adapter: SchemaOneAdapter) -> None:
    """The panel ignores a written `NONE`, so publishing one would report a clear
    that never happened. An assertion clears itself once the battery link recovers."""
    for no_assertion in ("NONE", "UNKNOWN", "none"):
        assert adapter.dominant_power_source_payload(no_assertion) is None, no_assertion


def test_an_unrecognised_value_is_refused_rather_than_guessed(adapter: SchemaOneAdapter) -> None:
    """None means "no legal representation", and the transport raises on it.

    Asserting an islanding state the user did not ask for is worse than refusing
    the command, because this control tells a BESS whether to keep discharging.
    """
    assert adapter.dominant_power_source_payload("SOLAR") is None
    assert adapter.dominant_power_source_payload("") is None


# ---------------------------------------------------------------------------
# Discovery helpers the transport uses
# ---------------------------------------------------------------------------


def test_circuits_missing_names_is_empty_once_retained_names_arrive(adapter: SchemaOneAdapter) -> None:
    assert adapter.circuit_nodes_missing_names() == []


def test_a_der_missing_its_declared_model_is_reported_alongside_circuits() -> None:
    """Readiness proves the tree's shape, not its labels.

    A DER's identity arrives as its own retained message, which can land after
    the last description — and the integration registers an HA device from the
    first snapshot, so a placeholder there is permanent until reload.
    """
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, omit=("info/model",))
    adapter.handle_message(f"ebus/5/{PANEL}/info/model", _TREE[PANEL]["info/model"])

    assert "pv" in adapter.circuit_nodes_missing_names()

    adapter.handle_message("ebus/5/pv/info/model", _TREE["pv"]["info/model"])

    assert "pv" not in adapter.circuit_nodes_missing_names()


def test_a_battery_missing_its_declared_serial_is_reported() -> None:
    """The serial is the battery's `batteries` key.

    A first snapshot built before it arrives keys the battery by its feeding
    circuit or device id; the serial's arrival would then move the key, and
    whatever a consumer bound to it.
    """
    waiting = SchemaOneAdapter(PANEL, _schema())
    tree = {device_id: dict(topics) for device_id, topics in _TREE.items()}
    del tree["bess"]["info/serial-number"]
    _feed(waiting, tree=tree)

    assert waiting.circuit_nodes_missing_names() == ["bess"]

    waiting.handle_message("ebus/5/bess/info/serial-number", _TREE["bess"]["info/serial-number"])

    assert waiting.circuit_nodes_missing_names() == []
    assert waiting.build_snapshot().legacy_battery_key == _TREE["bess"]["info/serial-number"]


def test_a_charger_missing_its_declared_serial_is_reported() -> None:
    """The serial is the charger's `evse` key.

    A first snapshot built before it arrives keys the charger by its device id;
    the serial's arrival would then move the key, and a consumer that registered
    a device from the first snapshot would stand a second one up beside it.
    """
    waiting = SchemaOneAdapter(PANEL, _schema())
    tree = {device_id: dict(topics) for device_id, topics in _TREE.items()}
    del tree["evse"]["info/serial-number"]
    _feed(waiting, tree=tree)

    assert waiting.circuit_nodes_missing_names() == ["evse"]

    waiting.handle_message("ebus/5/evse/info/serial-number", _TREE["evse"]["info/serial-number"])

    assert waiting.circuit_nodes_missing_names() == []
    assert _TREE["evse"]["info/serial-number"] in waiting.build_snapshot().evse


def test_a_charger_serial_that_never_arrives_is_waited_on_for_the_grace_only(caplog: pytest.LogCaptureFixture) -> None:
    """Declared and never valued, it holds the settle for `FEED_GRACE_S`, then is reported once at INFO."""
    now = [100.0]
    waiting = SchemaOneAdapter(PANEL, _schema(), clock=lambda: now[0])
    tree = {device_id: dict(topics) for device_id, topics in _TREE.items()}
    del tree["evse"]["info/serial-number"]
    _feed(waiting, tree=tree)

    assert waiting.circuit_nodes_missing_names() == ["evse"]

    now[0] += FEED_GRACE_S
    with caplog.at_level(logging.INFO, logger="span_panel_api_schema_1.adapter"):
        assert waiting.circuit_nodes_missing_names() == []
        assert waiting.circuit_nodes_missing_names() == []

    reported = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    assert len(reported) == 1 and "evse" in reported[0] and "info/serial-number" in reported[0], reported
    assert "evse" in waiting.build_snapshot().evse, "keyed by its device id once the serial is taken as absent"


def test_a_charger_declaring_no_serial_is_not_waited_on() -> None:
    """Only a declared serial is waited for: one the charger never declares has nothing coming."""
    waiting = SchemaOneAdapter(PANEL, _schema())
    tree = {device_id: dict(topics) for device_id, topics in _TREE.items()}
    del tree["evse"]["info/serial-number"]
    descriptions = json.loads(tree["evse"]["$description"])
    del descriptions["nodes"]["info"]["properties"]["serial-number"]
    tree["evse"]["$description"] = json.dumps(descriptions)
    _feed(waiting, tree=tree)

    assert waiting.circuit_nodes_missing_names() == []


def test_a_circuit_missing_its_declared_feed_is_reported() -> None:
    """The feed decides each inverter's `pv_inverters` key.

    A first snapshot built before the feed arrives keys the inverter by its
    device id; the feed's arrival would then move the key, and every entity a
    consumer built on it.
    """
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, omit=("connection/feeds-device-id",))

    assert SOLAR_CIRCUIT in adapter.circuit_nodes_missing_names()

    adapter.handle_message(
        f"ebus/5/{SOLAR_CIRCUIT}/connection/feeds-device-id", _TREE[SOLAR_CIRCUIT]["connection/feeds-device-id"]
    )

    assert adapter.circuit_nodes_missing_names() == []


def test_an_unplaced_inverters_feed_wait_ends_after_a_grace() -> None:
    """A DER may be published with no connection record; waiting the full name
    timeout on every connect for one would only delay the snapshot and log a
    warning that is not one."""
    now = [100.0]
    adapter = SchemaOneAdapter(PANEL, _schema(), clock=lambda: now[0])
    _feed(adapter, omit=("connection/feeds-device-id",))

    assert SOLAR_CIRCUIT in adapter.circuit_nodes_missing_names()

    now[0] += FEED_GRACE_S

    assert adapter.circuit_nodes_missing_names() == []


def test_the_feed_grace_starts_only_once_everything_else_has_arrived() -> None:
    now = [100.0]
    adapter = SchemaOneAdapter(PANEL, _schema(), clock=lambda: now[0])
    _feed(adapter, omit=("connection/feeds-device-id", "info/name"))
    adapter.circuit_nodes_missing_names()
    now[0] += FEED_GRACE_S
    for device_id, topics in _TREE.items():
        if "info/name" in topics:
            adapter.handle_message(f"ebus/5/{device_id}/info/name", topics["info/name"])

    assert SOLAR_CIRCUIT in adapter.circuit_nodes_missing_names()


def test_the_feed_grace_restarts_once_every_inverter_has_been_placed() -> None:
    """A grace is spent on one wait, not carried into the next.

    The first inverter's feed is waited on and arrives. Later the panel
    commissions a second inverter whose feed has not landed yet; that wait gets
    a full grace of its own rather than inheriting the first one's start time,
    which has long since run out and would key the new inverter by its device id
    the moment it appears.
    """
    second_circuit = "5be1d2c3a4f5061728394a5b6c7d8e9f"
    second_pv = "pv-2"
    now = [100.0]
    adapter = SchemaOneAdapter(PANEL, _schema(), clock=lambda: now[0])
    _feed(adapter, omit=("connection/feeds-device-id",))
    assert SOLAR_CIRCUIT in adapter.circuit_nodes_missing_names()
    adapter.handle_message(
        f"ebus/5/{SOLAR_CIRCUIT}/connection/feeds-device-id", _TREE[SOLAR_CIRCUIT]["connection/feeds-device-id"]
    )
    assert adapter.circuit_nodes_missing_names() == []

    now[0] += FEED_GRACE_S + 1
    description = json.loads(_TREE[PANEL]["$description"])
    description["children"] = [*description["children"], second_circuit, second_pv]
    tree = {
        PANEL: {**_TREE[PANEL], "$description": json.dumps(description)},
        second_pv: {**_TREE["pv"], "info/model": "SE7600H-B"},
        second_circuit: {
            topic: value for topic, value in _TREE[SOLAR_CIRCUIT].items() if topic != "connection/feeds-device-id"
        }
        | {"info/name": "Garage Solar", "info/spaces": "13,15"},
    }
    _feed(adapter, [PANEL, second_pv, second_circuit], tree=tree)
    assert {inverter.device_id for inverter in adapter.build_snapshot().pv_inverters.values()} == {
        "pv",
        second_pv,
    }, "precondition: the second inverter was commissioned"

    assert second_circuit in adapter.circuit_nodes_missing_names()


def test_the_panel_firmware_version_is_waited_on_when_a_battery_is_declared() -> None:
    """The release build in the panel's firmware version decides the BESS meter's frame.

    A first snapshot built without it falls back to comparing signs, and the
    next one may read the other way, so the battery's power would flip once.
    """
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, omit=("info/firmware-version",))

    assert PANEL in adapter.circuit_nodes_missing_names()

    adapter.handle_message(f"ebus/5/{PANEL}/info/firmware-version", _TREE[PANEL]["info/firmware-version"])

    assert PANEL not in adapter.circuit_nodes_missing_names()


def test_a_panel_that_declares_no_firmware_version_is_not_waited_on() -> None:
    tree = copy.deepcopy(_TREE)
    description = json.loads(tree[PANEL]["$description"])
    del description["nodes"]["info"]["properties"]["firmware-version"]
    tree[PANEL]["$description"] = json.dumps(description)
    tree[PANEL].pop("info/firmware-version")
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, tree=tree)

    assert PANEL not in adapter.circuit_nodes_missing_names()


def test_a_panel_without_a_battery_does_not_wait_for_its_firmware_version() -> None:
    """Only a BESS meter's frame hangs on the firmware version, so no BESS means no wait."""
    tree = copy.deepcopy(_TREE)
    tree.pop("bess")
    tree.pop("bess-mid")
    description = json.loads(tree[PANEL]["$description"])
    description["children"].remove("bess")
    tree[PANEL]["$description"] = json.dumps(description)
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, omit=("info/firmware-version",), tree=tree)

    assert adapter.is_ready() is True
    assert PANEL not in adapter.circuit_nodes_missing_names()


def test_find_node_by_type_answers_with_a_device_id(adapter: SchemaOneAdapter) -> None:
    assert adapter.find_node_by_type("energy.ebus.device.bess") == "bess"
    assert adapter.find_node_by_type("energy.ebus.device.nonexistent") is None


@pytest.mark.parametrize(
    ("declared", "found"), [("energy.ebus.device.bess.hybrid", "bess"), ("energy.ebus.device.bessfoo", None)]
)
def test_find_node_by_type_answers_for_a_subtype_and_not_for_a_look_alike(declared: str, found: str | None) -> None:
    """A device typed `bess.<x>` declares the `bess` class; one typed `bessfoo` does not (#228)."""
    tree = {device_id: dict(topics) for device_id, topics in _TREE.items()}
    description = json.loads(tree["bess"]["$description"])
    description["type"] = declared
    tree["bess"]["$description"] = json.dumps(description)
    adapter = SchemaOneAdapter(PANEL, _schema())
    _feed(adapter, tree=tree)

    assert adapter.find_node_by_type("energy.ebus.device.bess") == found


def test_property_callbacks_receive_updates() -> None:
    seen: list[tuple[str, str, str, str | None]] = []
    adapter = SchemaOneAdapter(PANEL, _schema())
    unregister = adapter.register_property_callback(lambda d, n, p, v: seen.append((d, n, p, v)))

    _feed(adapter, [PANEL])

    assert any(node == "status" and prop == "relay" for _, node, prop, _ in seen)

    unregister()
    before = len(seen)
    _feed(adapter, [PANEL])
    assert len(seen) == before

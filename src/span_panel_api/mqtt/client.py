"""SPAN Panel MQTT client.

Composes AsyncMqttBridge and a SchemaAdapter to implement
SpanPanelClientProtocol, CircuitControlProtocol,
PanelControlProtocol, and StreamingCapableProtocol.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import dataclass
from functools import partial
from importlib.metadata import version
import logging
import ssl
import time
from typing import TYPE_CHECKING, NoReturn

from span_panel_api.schema_drift import log_schema_drift

from .._ssl import LeafNameMismatch
from ..adapters import installed_adapter_keys, resolve_adapter
from ..auth import get_homie_schema
from ..dispatch import select_adapter_key
from ..exceptions import (
    SpanPanelAdapterIncompatibleError,
    SpanPanelAdapterMissingError,
    SpanPanelConnectionError,
    SpanPanelError,
    SpanPanelFlatSchemaUnsupportedError,
    SpanPanelSchemaVersionError,
    SpanPanelServerError,
    SpanPanelStaleDataError,
    SpanPanelTimeoutError,
    SpanPanelTLSVerificationError,
    SpanPanelValidationError,
)
from ..models import (
    AdoptedProperty,
    ControlTarget,
    FieldMetadata,
    HomieSchemaTypes,
    MaskedTree,
    SpanPanelSnapshot,
    V2HomieSchema,
)
from ..protocol import PanelCapability, SchemaAdapter, TreeExportingAdapter
from .connection import AsyncMqttBridge
from .const import MQTT_READY_TIMEOUT_S
from .control import ControlCommand, ControlDeadlines, ControlInterceptor, PublishOutcome, PublishState
from .models import MqttClientConfig

if TYPE_CHECKING:
    import httpx

_LOGGER = logging.getLogger(__name__)

LOCK_STATE_LOCKED = "LOCKED"
"""The `switch/lock-state` value that locks a charger's connector, as the panel declares it."""
LOCK_STATE_UNLOCKED = "UNLOCKED"
"""The `switch/lock-state` value that unlocks it."""

# How long a tree may take to settle after its ready edge: its labels arrived and
# its structure quiet. Retained messages typically arrive within 1-2s, but allow
# headroom. Expiry is not fatal; the tree is served as it is.
_SETTLE_TIMEOUT_S = 10.0
_SETTLE_POLL_INTERVAL_S = 0.25

_TREE_QUIET_S = 0.5
"""How long a tree must go without a structural event before the gate opens for it.

A producer that builds its tree on a live connection is complete at many
instants before its last: ebus-sdk cycles a parent through `init`, a
`$description` and `ready` once per child it adds, so the root is ready, with
every device it declares described, after its very first description, which
declares none. A gate opened there serves an empty panel.

Sized from PanelBench's start-up stream, which is that producer, received live
through mosquitto by a subscriber attached before the panel started (two
templates, three runs): every structural message followed the one before it
within 12 ms, most within 1 ms, and a whole tree of 285 structural messages took
70 to 90 ms. A broker's retained replay is one burst of the same kind. Half a
second is forty times the largest gap and five times the whole announcement,
and it is what every connect now costs, plus up to two polls (see `_TreeQuiet`).
A producer slower than that between two of its own announcements is one the
gate cannot tell from a panel whose tree changed, which is what a later
`$description` already is.
"""

# Re-reading the schema after a suspected generation change. Bounded because the
# caller is a fire-and-forget task on a live connection, and generous enough to
# outlast a panel that is still binding its HTTP port after a restart.
_REDISPATCH_RETRY_INITIAL_S = 1.0
_REDISPATCH_RETRY_MAX_S = 30.0
_REDISPATCH_LOG_EVERY = 20
"""How long to wait for the panel's HTTP endpoint after it returns on MQTT.

Sized from a live firmware upgrade rather than guessed. The panel dropped MQTT at
11:22:07 and the broker was back at 11:26:15 -- four minutes -- and its HTTP
front end was still answering 502 at that moment. Five attempts capped at 8s
gives up after about 23 seconds, which is not the same order of magnitude as a
device that is still booting: catching the 502 buys nothing if the loop stops
before the panel is ready.

Twelve attempts backing off to 30s is a little over four minutes. Each one is a
single GET, and the panel is the only thing that can end the wait.
"""


class _TreeQuiet:
    """Whether a tree has gone `_TREE_QUIET_S` without a structural event, judged across the settle's polls.

    Fed one `observe` per poll with the adapter's `structural_generation()` and
    the time. The window starts at the first poll that sees a generation, and a
    poll that sees another one starts it again.

    **Quiet is confirmed by a second poll.** The bridge reads one MQTT packet per
    reader callback, so after the event loop stalls -- a busy Home Assistant
    start -- the socket holds a backlog that drains one packet per loop turn,
    and the first poll after the stall finds the window elapsed with the backlog
    barely read. That poll only marks the window elapsed; the gate opens at the
    next one, a whole poll interval of loop turns later, if the generation still
    has not moved. A structural message in the backlog moves it and restarts the
    window.
    """

    __slots__ = ("_elapsed", "_generation", "_since")

    def __init__(self) -> None:
        self._generation: int | None = None
        self._since = 0.0
        self._elapsed = False

    def observe(self, generation: int, now: float) -> bool:
        """Record one poll; whether the tree is quiet as of this one."""
        if generation != self._generation:
            self._generation = generation
            self._since = now
            self._elapsed = False
            return False
        if now - self._since < _TREE_QUIET_S:
            return False
        confirmed = self._elapsed
        self._elapsed = True
        return confirmed

    def restart(self) -> None:
        """Forget what was observed: a poll that could not read the generation proves no quiet."""
        self._generation = None
        self._elapsed = False


@dataclass(slots=True)
class _Verification:
    """One control command waiting for its property to report the value written.

    Not a `PublishOutcome`: this is the machinery underneath one, alive only
    between a publish and its deadline.
    """

    key: tuple[str, str, str]
    expected: str
    observed: asyncio.Future[bool]
    """`True` when the property reported the value, `False` when the transport
    discarded the message and no report can arrive. Both are endings; only the
    first is a transition, and carrying which in the result is what lets the
    waiter stop at either without a second future to watch."""


def _discard_verification(verification: _Verification, acknowledged: asyncio.Future[bool]) -> None:
    """End a write's wait when the transport says the message is gone.

    Fired when the bridge settles a publish. `False` there means a rebuild
    discarded paho's outbound queue, so the panel will never see this write and
    nothing will ever report a transition for it -- the deadline would expire
    on a certainty. `True` is an ordinary PUBACK and changes nothing: the broker
    taking the message is not the panel acting on it, and the write is still
    waiting on exactly what it was waiting on before.

    This resolves the wait rather than cancelling it. Cancelling would surface
    in the setter as a `CancelledError` indistinguishable from the caller
    cancelling the control call itself, and turning one into an outcome would
    swallow the other.
    """
    if acknowledged.cancelled() or acknowledged.exception() is not None:
        # The setter's own cleanup, or a failure that has its own reporting.
        return
    if not acknowledged.result() and not verification.observed.done():
        verification.observed.set_result(False)


async def _until_set(event: asyncio.Event) -> None:
    """Return once `event` is set: a wait that can run as a task of its own, and be cancelled."""
    await event.wait()


def _metadata_for_the_log() -> tuple[list[str], str]:
    """Every distribution-metadata read connect() needs, in one place.

    Grouped so there is a single thing to run in a thread rather than two calls
    that look unrelated and drift apart — which is exactly what happened once
    already, when the adapter keys were moved off the event loop and the version
    lookup beside them was not.
    """
    return installed_adapter_keys(), version("span-panel-api")


class SpanMqttClient:
    """MQTT transport — implements all span-panel-api protocols."""

    def __init__(
        self,
        host: str,
        serial_number: str,
        broker_config: MqttClientConfig,
        snapshot_interval: float = 1.0,
        panel_http_port: int | None = None,
        panel_https_port: int | None = None,
        adapter_factory: Callable[[str, V2HomieSchema], SchemaAdapter] | None = None,
        data_model_version: str | None = None,
        schema_dispatch_reason: str | None = None,
        schema: V2HomieSchema | None = None,
        httpx_client: httpx.AsyncClient | None = None,
        ssl_context: ssl.SSLContext | None = None,
        control_deadlines: ControlDeadlines | None = None,
    ) -> None:
        if panel_https_port is not None and ssl_context is None:
            # A TLS port with nothing to verify against is a decision nobody
            # made: accepted silently, the schema fetch would run plaintext HTTP
            # against a port the caller believes is TLS. The same misreading
            # `_build_url` refuses for port 80 with a context, from the other
            # direction.
            raise SpanPanelValidationError(
                f"panel_https_port={panel_https_port} was passed without an ssl_context for {host}. "
                "Supply the pinned CA as ssl_context, or omit panel_https_port to stay on plaintext HTTP."
            )
        self._host = host
        self._serial_number = serial_number
        self._broker_config = broker_config
        self._snapshot_interval = snapshot_interval
        # Two ports because they serve transports with opposite security
        # properties. `panel_http_port` is the plaintext one, and it belongs to
        # the bridge: the CA download is unauthenticated by construction — it
        # fetches the very anchor everything else is checked against — so it
        # never follows the pin. `panel_https_port` carries this client's own
        # schema fetches once an `ssl_context` anchors them; `None` with a
        # context means `_build_url`'s TLS default, 443.
        self._panel_http_port = panel_http_port
        self._panel_https_port = panel_https_port
        self._adapter_factory = adapter_factory
        # Shared by the caller, owned by the caller: never closed here, and its
        # policy -- timeouts, limits, headers -- is whatever the caller set. That
        # is the same rule the four config-flow entry points already state, and
        # the reason this exists at all is that the runtime path was the one place
        # left without it. See `_get_client`.
        self._httpx_client = httpx_client
        # Anchors this client's own REST calls -- the schema fetch at connect and
        # every refetch the redispatch path makes. Separate from the broker's
        # anchor in `MqttClientConfig.ca_pem` because they secure different
        # transports, and identical in origin because a panel signs both its HTTPS
        # certificate and its broker's with the one CA. `None` keeps these fetches
        # on plaintext HTTP, which is 3.0.1's behaviour.
        self._ssl_context = ssl_context
        # Once per client, as the bridge's unpinned-CA warning is once per
        # bridge. See `_warn_if_schema_reads_unverified`.
        self._warned_unverified_schema = False
        # How long each setter waits for the panel to report the change back.
        # Injectable so a test asserting a refusal does not pay a real deadline.
        self._control_deadlines = control_deadlines or ControlDeadlines()

        self._bridge: AsyncMqttBridge | None = None
        self._adapter: SchemaAdapter | None = None
        self._streaming = False
        self._snapshot_callbacks: list[Callable[[SpanPanelSnapshot], Awaitable[None]]] = []
        self._connection_callbacks: list[Callable[[bool], None]] = []
        self._fatal_error_callbacks: list[Callable[[SpanPanelError], None]] = []
        self._leaf_mismatch_callbacks: list[Callable[[LeafNameMismatch], None]] = []
        self._schema_change_callbacks: list[Callable[[str | None, str | None], None]] = []
        self._live = False
        self._ready_event: asyncio.Event | None = None
        # The readiness gate's latch. A tree is dispatchable once it is complete
        # *and* it has settled -- its labels arrived and its structure quiet --
        # and the second half is a wait rather than a predicate: `_settle` polls
        # the adapter until the tree has settled or the wait runs out, then
        # records the adapter it settled here. Keyed on the
        # adapter instance, so every new tree -- connect, a bridge rebuild, a
        # generation swap -- starts unsettled without anything having to reset it.
        self._settled_adapter: SchemaAdapter | None = None
        self._settling_adapter: SchemaAdapter | None = None
        self._settle_task: asyncio.Task[None] | None = None
        self._has_settled = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._snapshot_timer: asyncio.TimerHandle | None = None
        self._schema_hash: str | None = None
        self._previous_schema_types: HomieSchemaTypes | None = None
        # Supplied by create_span_client, which already fetched it to dispatch
        # on; None when constructed directly, in which case connect() fetches.
        # Either way it is cached for the pre-rebuild hook, which rebuilds the
        # parser after a transport-level rebuild.
        #
        # The cache used to be justified as "a panel cannot change schema within a
        # session". A firmware upgrade does exactly that: the panel disconnects and
        # returns as a different generation with the consumer's session still open.
        # `_redispatch_if_generation_changed` re-reads it on every reconnect edge and
        # replaces this, so the cache is now a per-connection value rather than a
        # per-session one.
        self._schema = schema
        # Diagnostics. create_span_client passes these so they are true from the
        # first moment the object exists; constructing directly leaves them
        # describing a client that has not dispatched yet, which connect() then
        # fills in once it has a schema to dispatch on.
        self._data_model_version = data_model_version
        self._schema_dispatch_reason = schema_dispatch_reason or "not dispatched"
        # The MQTT half of the same signal, filled in as the retained tree arrives and
        # checked against the REST half once the tree is complete. `None` means the
        # panel published no such property, which is itself the flat answer.
        self._observed_data_model_version: str | None = None
        # One reconsideration at a time. The MQTT trigger can fire repeatedly while a
        # fetch is retrying, and each would otherwise start its own retry loop.
        self._redispatch_in_flight = False
        # The observation half of write-then-verify. `_observed_values` is the last
        # value seen for each `(device_id, node_id, property_id)`, which is what
        # answers "is this write a no-op" without a round trip; `_verifications`
        # holds the writes currently waiting for their property to report back.
        # Both are fed by one callback registered on the adapter in
        # `_build_adapter`, so there is a single subscription rather than one per
        # command.
        self._observed_values: dict[tuple[str, str, str], str] = {}
        self._verifications: list[_Verification] = []
        self._unregister_property_observer: Callable[[], None] | None = None
        # One interceptor, replaceable. See `set_control_interceptor`.
        self._control_interceptor: ControlInterceptor | None = None

    async def _fetch_schema(self) -> V2HomieSchema:
        """One REST schema read, with this client's transport settings applied.

        Both callers -- ``connect()`` and the redispatch retry -- had the same
        four arguments spelled out separately, and adding the trust anchor to one
        and not the other is exactly how a session ends up bootstrapping over
        HTTPS and refetching over HTTP for the rest of its life. One call site.

        The port follows the transport. With an anchor the fetch is HTTPS and
        takes ``panel_https_port``; without one it is plaintext and takes
        ``panel_http_port``, exactly as it always did. Handing the HTTP port to
        a TLS call is the combination ``_build_url`` refuses, and handing the
        TLS port to the plaintext one is the constructor refusal -- so by the
        time this runs, the pairing is already known good.
        """
        port = self._panel_https_port if self._ssl_context is not None else self._panel_http_port
        return await get_homie_schema(
            self._host,
            port=port,
            httpx_client=self._httpx_client,
            ssl_context=self._ssl_context,
        )

    def _warn_if_schema_reads_unverified(self) -> None:
        """Say once that this client's schema reads are unverified, when nothing else would.

        The transport's plaintext warning does not speak for the schema read,
        which carries no credential and whose parser decision is checked
        elsewhere (see `_http._warn_plaintext_transport`). That leaves one
        posture with no line at all. A consumer whose broker connection uses
        TLS pinned by `MqttClientConfig.ca_pem`, and who passes no
        `ssl_context`, has this client read the panel's schema over plaintext
        HTTP, and the bridge says nothing because it is pinned. Every other
        posture already has its line, or nothing unverified to report: a broker
        connection without TLS gets the bridge's plaintext warning, which
        `ca_pem` cannot silence because without TLS it pins nothing; a TLS one
        without `ca_pem` gets the bridge's unpinned-CA warning; and with an
        `ssl_context` the schema read is verified.

        **Once per client, the scope the bridge's own warning has, for the same
        reason.** The client outlives every reconnect and every redispatch
        refetch, as the bridge outlives every reconnect, so the line is said
        once per session rather than once per read. A reload builds a new
        client and says it again, as it builds a new bridge that does, so each
        load of an entry that is not fully pinned logs one line about its
        posture, whatever it lacks. Per host would go quiet after the
        first load while the bridge's line went on repeating.

        **Said from `connect()`, not from `_fetch_schema`.** `create_span_client`
        reads the schema before this client exists and hands it in, so a
        warning at the fetch would say nothing about that read, and nothing at
        all until the panel changed schema generation.
        """
        broker = self._broker_config
        if self._ssl_context is not None or not broker.use_tls or broker.ca_pem is None:
            return
        if self._warned_unverified_schema:
            return
        self._warned_unverified_schema = True
        _LOGGER.warning(
            "Homie schema reads for %s are not verified: MqttClientConfig.ca_pem pins the broker "
            "connection, but no ssl_context was supplied, so this client reads the panel's schema "
            "over plaintext HTTP. No credential is sent or received by those reads. Pass the same "
            "CA as ssl_context to verify them.",
            self._host,
        )

    async def _preload_adapter(self, schema: V2HomieSchema) -> None:
        """Resolve this schema's adapter in a thread, ahead of building it.

        Everything in ``adapters`` does blocking file I/O: entry-point
        enumeration reads distribution metadata, and resolving ``schema_1``
        imports the eBus SDK and jsonschema. Done on the event loop that is a
        two-second stall on a cold import cache, which Home Assistant reports as
        a blocking call and asks for a bug report about.

        Resolution caches per key for the life of the process, so this leaves
        ``_build_adapter``'s own resolve a dict lookup on every path that
        follows — including ``_on_pre_rebuild``, which runs from a synchronous
        bridge callback with no thread to defer to and depends on exactly that.

        Nothing to do when a factory was injected: that path never consults
        discovery, which is what lets an adapter-less install run one.

        Raises:
            SpanPanelSchemaVersionError: The version reads as no schema major.
            SpanPanelFlatSchemaUnsupportedError: The version is absent: flat firmware.
            SpanPanelAdapterMissingError: Nothing registers the key it selects.
            SpanPanelAdapterIncompatibleError: Something does, and cannot be driven.
        """
        if self._adapter_factory is not None:
            return
        adapter_key, dispatch_reason = select_adapter_key(schema.data_model_version)
        await asyncio.to_thread(resolve_adapter, adapter_key, dispatch_reason)

    def _build_adapter(self, schema: V2HomieSchema) -> SchemaAdapter:
        """Construct the parser for this session, and subscribe the bridge to its topics.

        Called from connect(), from the pre-rebuild hook and from a generation
        swap — every place a parser is built. connect() and the swap await
        ``_preload_adapter`` first, and the hook rebuilds from the schema one of
        them resolved, so the resolve below is a cache hit and this stays safe to
        call from a synchronous context.

        Handing the topics to the bridge here, rather than at each caller, is
        what ties a subscription to every parser: the bridge subscribes each
        session to them on its CONNACK, and a live session at once, which is how
        a parser swapped in mid-session receives the tree it has not seen. They
        are handed over before the parser is installed, so topics the bridge
        refuses leave the previous parser and its subscription in place.

        connect() creates the bridge before building the first parser, and
        gives up rather than connect a bridge that close() let go of while
        connect() was suspended (see `_stop_if_closed`). Between them, no
        session opens without the topics of the parser it feeds. A parser built
        after close() has no bridge to hand them to, and none is needed.

        With no injected factory this dispatches on the schema rather than
        assuming the flat adapter. That matters because a client can be built
        directly, bypassing create_span_client: before, such a client handed a
        parent/child panel to the flat parser, which does not fail — it reports
        plausible and wrong figures. Dispatch now happens on whichever path a
        parser is built, so there is one answer rather than two.

        Resolving the adapter here rather than in ``__init__`` is deliberate:
        constructing a client must not require an adapter to be installed, only
        building a parser must. That keeps ``import span_panel_api.mqtt.client``
        working in an adapter-less install — the configuration entry-point
        discovery exists to support — and puts the failure at the point where it
        is actionable.

        Raises:
            SpanPanelSchemaVersionError: The panel reports a data-model-version
                whose schema major cannot be determined.
            SpanPanelFlatSchemaUnsupportedError: No adapter_factory was supplied
                and the panel runs flat-schema firmware.
            SpanPanelAdapterMissingError: No adapter_factory was supplied and no
                installed package registers the key this panel needs.
            ValueError: The parser names a topic that is not a valid MQTT
                topic filter (see `AsyncMqttBridge.set_subscriptions`).
        """
        factory = self._adapter_factory
        if factory is None:
            adapter_key, dispatch_reason = select_adapter_key(schema.data_model_version)
            self._data_model_version = schema.data_model_version
            self._schema_dispatch_reason = dispatch_reason
            factory = resolve_adapter(adapter_key, dispatch_reason)
        adapter = factory(self._serial_number, schema)
        if self._bridge is not None:
            self._bridge.set_subscriptions(adapter.topics_to_subscribe())
        self._adapter = adapter
        self._observe(adapter)
        return adapter

    @property
    def adapter(self) -> SchemaAdapter | None:
        """Return the active schema adapter, or None before connect().

        On transport rebuild (see ``_on_pre_rebuild``), the adapter instance
        is replaced with a fresh one — any callback registered via
        ``adapter.register_property_callback(...)`` on the old instance does
        not survive the rebuild and must be re-registered on the new one.
        """
        return self._adapter

    @property
    def schema_major(self) -> str | None:
        """Return the active adapter's schema major, or None before connect()."""
        return self._adapter.schema_major if self._adapter is not None else None

    @property
    def data_model_version(self) -> str | None:
        """Return the panel's observed data-model-version, or None if absent/not yet dispatched."""
        return self._data_model_version

    @property
    def schema_dispatch_reason(self) -> str:
        """Return the human-readable reason the active adapter was selected."""
        return self._schema_dispatch_reason

    @property
    def installed_adapters(self) -> list[str]:
        """Return the sorted keys every installed package registers an adapter for.

        Registered, not vetted — see ``installed_adapter_keys``. Reads
        distribution metadata off disk on first call, so an event loop should
        reach it through a thread.
        """
        return installed_adapter_keys()

    def _require_adapter(self) -> SchemaAdapter:
        """Return the SchemaAdapter, raising if not yet connected."""
        if self._adapter is None:
            raise SpanPanelConnectionError("Client not connected — call connect() first")
        return self._adapter

    # -- SpanPanelClientProtocol -------------------------------------------

    @property
    def capabilities(self) -> PanelCapability:
        """Advertise MQTT transport capabilities."""
        return (
            PanelCapability.EBUS_MQTT
            | PanelCapability.PUSH_STREAMING
            | PanelCapability.CIRCUIT_CONTROL
            | PanelCapability.BATTERY_SOE
        )

    @property
    def serial_number(self) -> str:
        """Return the panel serial number."""
        return self._serial_number

    @property
    def field_metadata(self) -> dict[str, FieldMetadata] | None:
        """Schema-derived metadata for snapshot fields, or None before ready.

        Keyed by snapshot field path (e.g. ``"panel.instant_grid_power_w"``).

        Computed from the adapter's current view at access time rather than
        cached during connect(). Under the parent/child schema the adapter reads
        each device's `$description`, which has not arrived when connect() runs
        its setup — a value captured there is permanently empty. Returning None
        until the adapter is ready keeps the documented none-before-connect
        sentinel and keeps "not ready" distinguishable from "ready with nothing".

        Cost: the schema_1 walk is devices x nodes x properties — under a
        thousand dict operations for a 40-circuit panel — against an access rate
        of once per connect-session.
        """
        adapter = self._adapter
        if adapter is None or not adapter.is_ready():
            return None
        return adapter.build_field_metadata()

    def masked_tree(self) -> MaskedTree | None:
        """The panel's device tree with serials, device ids and site details masked.

        Computed from the adapter's current view at call time. None from an
        adapter that does not export a tree, and before the root device has
        described itself.
        """
        adapter = self._adapter
        if isinstance(adapter, TreeExportingAdapter):
            return adapter.export_masked_tree()
        return None

    async def connect(self) -> None:
        """Connect to MQTT broker and wait for Homie device ready.

        Flow:
        1. Create AsyncMqttBridge with broker credentials
        2. Fetch the Homie schema, whose data model version selects the parser
        3. Build the adapter, which hands the bridge its topics
        4. Connect to MQTT broker, whose CONNACK the bridge subscribes on
        5. Wait for $state==ready and $description parsed

        close() may land while this is suspended at any of its awaits. It then
        stops before the next of its steps -- building the parser, connecting
        the bridge, waiting on the panel, returning -- rather than go on to
        connect a bridge nothing can close or report a connection the caller
        has already closed (see `_stop_if_closed`). A close() during a wait --
        for the broker, for the tree, for its labels -- ends that wait.

        Raises:
            SpanPanelAuthError: The broker refused the credentials
            SpanPanelConnectionError: Cannot connect, device not ready, or
                close() was called while connecting
            SpanPanelTimeoutError: Connection or ready timed out
            SpanPanelSchemaVersionError: The panel reports a data-model-version
                whose schema major cannot be determined, or its REST and MQTT
                versions disagree.
            SpanPanelFlatSchemaUnsupportedError: The panel runs flat-schema
                firmware, which no release from 3.11.0 on parses.
            SpanPanelAdapterMissingError: No installed package registers the
                key this panel needs.
            SpanPanelAdapterIncompatibleError: One does, and cannot be driven.
        """
        self._loop = asyncio.get_running_loop()
        self._ready_event = asyncio.Event()

        # Before the adapter, because building one is what gives the bridge the
        # topics every session subscribes to (see `_build_adapter`).
        _LOGGER.debug(
            "MQTT: Creating bridge to %s:%s (serial=%s)",
            self._broker_config.broker_host,
            self._broker_config.effective_port,
            self._serial_number,
        )
        bridge = AsyncMqttBridge(
            host=self._broker_config.broker_host,
            port=self._broker_config.effective_port,
            username=self._broker_config.username,
            password=self._broker_config.password,
            panel_host=self._host,
            serial_number=self._serial_number,
            transport=self._broker_config.transport,
            use_tls=self._broker_config.use_tls,
            loop=self._loop,
            panel_http_port=self._panel_http_port,
            ca_pem=self._broker_config.ca_pem,
        )
        self._bridge = bridge

        # Wire message handler
        bridge.set_message_callback(self._on_message)
        bridge.set_connection_callback(self._on_connection_change)
        bridge.set_fatal_error_callback(self._on_fatal_error)
        bridge.set_leaf_mismatch_callback(self._on_leaf_mismatch)
        # Pre-rebuild hook: reset Homie accumulator before the bridge swaps
        # paho clients, so retained messages on the new subscription start
        # from a clean slate (no stale `$state=disconnected` cached from
        # the original outage).
        bridge.set_pre_rebuild_callback(self._on_pre_rebuild)

        # create_span_client already fetched this to dispatch on; refetching
        # would be a second call to the same unauthenticated endpoint for a
        # value that cannot have changed. A directly-constructed client has no
        # schema yet, so it fetches here and dispatches in _build_adapter.
        #
        # Warned first, and whichever way the schema arrives: the line is about
        # this client's own schema reads, and a schema handed in leaves their
        # posture as it was.
        self._warn_if_schema_reads_unverified()
        schema = self._schema if self._schema is not None else await self._fetch_schema()
        self._schema = schema
        await self._preload_adapter(schema)
        # After both awaits the build waits on, with none between this and the
        # build, so the parser's topics go to this bridge and a client closed
        # before it had a parser does not grow one.
        await self._stop_if_closed(bridge)
        adapter = self._build_adapter(schema)

        # Both halves of this line read distribution metadata off disk, and both
        # have to be gathered before it is logged. `version()` is the less obvious
        # one — it opens this package's own dist-info METADATA — and it was left
        # on the loop when its sibling was moved off, which Home Assistant went on
        # reporting as three blocking calls after the rest was fixed.
        #
        # Threaded on their own account rather than relying on the preload above,
        # which skips discovery entirely when a factory was injected.
        installed, library_version = await asyncio.to_thread(_metadata_for_the_log)
        await self._stop_if_closed(bridge)
        _LOGGER.info(
            "MQTT adapter selected: %s (span-panel-api %s)\n  data-model-version: %r\n  reason: %s\n  installed: %s",
            adapter.schema_major,
            library_version,
            self._data_model_version,
            self._schema_dispatch_reason,
            installed,
        )

        # Detect schema drift from previous connection
        new_hash = schema.types_schema_hash
        if self._schema_hash is not None and new_hash != self._schema_hash:
            _LOGGER.debug(
                "Homie schema hash changed: %s → %s (firmware update may have modified the property schema)",
                self._schema_hash,
                new_hash,
            )
            if self._previous_schema_types is not None:
                log_schema_drift(self._previous_schema_types, schema.types)
        self._schema_hash = new_hash
        self._previous_schema_types = schema.types

        # Connect to broker. Its CONNACK is what subscribes the session, to the
        # topics `_build_adapter` gave the bridge; nothing here subscribes again,
        # since every SUBSCRIBE makes the broker replay the whole retained tree.
        _LOGGER.debug("MQTT: Connecting to broker...")
        # The bridge raises rather than return from a connect that close()
        # disconnected, so only its failure needs checking: one that close() caused
        # reports the close.
        try:
            await bridge.connect()
        except SpanPanelError:
            await self._stop_if_closed(bridge)
            raise
        _LOGGER.debug("MQTT: Broker connected, waiting for Homie ready...")

        # Wait for Homie ready state. A background task, as the label wait below
        # is, so that close() -- which cancels every one -- ends it at once rather
        # than leaving it to run out.
        ready = self._loop.create_task(_until_set(self._ready_event), name="span_mqtt_wait_ready")
        self._background_tasks.add(ready)
        ready.add_done_callback(self._background_tasks.discard)
        try:
            done, _ = await asyncio.wait([ready], timeout=MQTT_READY_TIMEOUT_S)
        finally:
            # The wait is this call's own: it ends with the call however the call
            # ends -- timed out, or connect() itself cancelled.
            if not ready.done():
                ready.cancel()
        await self._stop_if_closed(bridge)
        if not done:
            await self.close()
            raise SpanPanelConnectionError(f"Timed out waiting for Homie device ready ({self._serial_number})")

        _LOGGER.debug("MQTT: Homie device ready, waiting for its tree to settle...")

        # The tree's labels arrive as retained values that may land after it is
        # complete, and a panel still announcing its tree is complete long before
        # it is finished. The ready edge in `_on_message` started the one wait
        # every tree goes through, so connect returns only once the first snapshot
        # a caller can take is of the settled tree.
        # `wait` rather than awaiting the task: `close()` cancels it, and that must
        # end this wait rather than surface here as a cancellation of connect().
        # The close is then reported as one, below.
        settle = self._settle_task
        if settle is not None:
            await asyncio.wait([settle])
            if not settle.cancelled():
                settle.result()
        await self._stop_if_closed(bridge)

        self._assert_transports_agree_on_schema_generation()
        _LOGGER.debug("MQTT: Connection fully established")

    async def _stop_if_closed(self, bridge: AsyncMqttBridge) -> None:
        """End connect() if close() let go of `bridge` while connect() was suspended.

        close() disconnects the bridge it finds and drops it, and a connect()
        suspended at that moment holds the only other reference. Going on would
        connect it: a session nobody reads, its reconnect loop armed, that no
        later close() can reach -- and, before the parser is built, one with no
        subscription at all. So this disconnects `bridge`, which is harmless
        when close() already has, and raises rather than let connect() report a
        connection the caller has closed.

        Raises:
            SpanPanelConnectionError: close() was called while connecting.
        """
        if self._bridge is bridge:
            return
        await bridge.disconnect()
        raise SpanPanelConnectionError(f"Closed while connecting ({self._serial_number})")

    def _assert_transports_agree_on_schema_generation(self) -> None:
        """Refuse a panel whose two schema-generation signals disagree.

        The migration guide's "Schema-generation detection" carries one rule on two
        transports: MQTT ``info/data-model-version`` absent = flat, present =
        parent/child; REST ``dataModelVersion`` absent = flat, exactly mirroring the
        MQTT signal. Dispatch reads REST, because the adapter decides which topics to
        subscribe to and so must exist before the first SUBSCRIBE. That makes the MQTT
        value a free second opinion, and until now nothing looked at it.

        Nothing looking at it was how, while a flat adapter shipped, a v1.0 panel got
        parsed by it in silence: a producer that published the MQTT property but
        omitted the REST one dispatched to ``schema_0``, every value in the tree was
        read against the wrong vocabulary, and the connection reported success. Such
        a producer is now refused as flat before the broker is opened; two values
        that select different generations still reach this check.

        Raising rather than warning follows the rule dispatch already applies to an
        unparseable version: an unknown schema generation means every value in the
        tree may be misread, and the blast radius is the whole panel. A disagreement
        is that same situation with a second witness.

        Compared by the adapter each value *selects*, not by string equality --
        ``'1.0'`` and ``'1.0.3'`` are both parsed by ``schema_1``, and failing that
        pair would be a false alarm about a patch release.
        """
        observed = self._observed_data_model_version
        reported = self._data_model_version
        try:
            observed_key, _ = select_adapter_key(observed)
            reported_key, _ = select_adapter_key(reported)
        except SpanPanelSchemaVersionError:
            # One of them is present but unparseable. Dispatch already refused on the
            # REST value before we got here, so this is the MQTT one -- report it as
            # the disagreement it is rather than re-raising a message about REST.
            raise SpanPanelSchemaVersionError(
                f"Panel {self._serial_number} publishes MQTT info/data-model-version="
                f"{observed!r}, which no adapter major can be read from, while REST "
                f"reports dataModelVersion={reported!r}"
            ) from None

        if observed_key != reported_key:
            raise SpanPanelSchemaVersionError(
                f"Panel {self._serial_number} disagrees with itself about its schema "
                f"generation: REST dataModelVersion={reported!r} selects "
                f"{reported_key!r}, MQTT info/data-model-version={observed!r} selects "
                f"{observed_key!r}. The migration guide requires the two to mirror each "
                f"other; parsing the tree as either generation would misread values the "
                f"other owns."
            )

    async def close(self) -> None:
        """Disconnect from broker and clean up.

        Not live before the bridge disconnects, so the `False` the bridge then
        reports is no edge: closing is the consumer's own act, and its
        connection callbacks are not told the panel was lost, as in 3.8.0.
        """
        self._streaming = False
        self._live = False
        self._cancel_snapshot_timer()
        for task in self._background_tasks:
            task.cancel()
        self._background_tasks.clear()
        if self._bridge is not None:
            await self._bridge.disconnect()
            self._bridge = None

    async def ping(self) -> bool:
        """Check if MQTT connection is alive and device is ready.

        Raises rather than returning False when the transport has stopped for
        good. The two answers are not the same fact: False means "not right now,
        still trying", and a consumer's correct response to it is to wait. A
        bridge that will never reconnect answering False would put that consumer
        in a wait with no end, which is exactly the state the fatal-error channel
        exists to make impossible — including for a consumer that registered no
        callback.

        Raises:
            SpanPanelCAChangedError: the panel is pinned and now advertises a
                different CA. Terminal; see the bridge's `fatal_error`.
        """
        if self._bridge is None or self._adapter is None:
            return False
        fatal = self._bridge.fatal_error
        if fatal is not None:
            raise fatal
        return self._bridge.is_connected() and self._adapter.is_ready()

    def register_connection_callback(self, callback: Callable[[bool], None]) -> Callable[[], None]:
        """Subscribe to broker connection state transitions.

        Callback fires with False on broker disconnect and True on reconnect.
        No synthetic call is made at registration time — callbacks only fire
        on real state edges. To check current connection state on registration,
        await ping().

        Returns an unregister function that removes the callback from the
        dispatch list. Calling unregister twice is safe.
        """
        self._connection_callbacks.append(callback)

        def unregister() -> None:
            with contextlib.suppress(ValueError):
                self._connection_callbacks.remove(callback)

        return unregister

    def register_fatal_error_callback(self, callback: Callable[[SpanPanelError], None]) -> Callable[[], None]:
        """Subscribe to the transport stopping for good.

        Fires once, with the error, for a failure that retrying cannot fix. Today
        that is exactly one condition -- the panel advertising a CA other than
        the pinned one -- and the reason it needs a channel of its own is that
        the reconnect loop runs fire-and-forget: raising inside it kills the task
        silently, and the connection callback can only say "disconnected", which
        is what a consumer sees during an ordinary outage and correctly waits
        through.

        This is a notification, not the only notification. `ping()` and
        `get_snapshot()` re-raise the same error, so a consumer that registers
        nothing still cannot read a dead transport as a healthy one.

        Returns an unregister function. Calling it twice is safe.
        """
        self._fatal_error_callbacks.append(callback)

        def unregister() -> None:
            with contextlib.suppress(ValueError):
                self._fatal_error_callbacks.remove(callback)

        return unregister

    def _on_fatal_error(self, error: SpanPanelError) -> None:
        """Fan the bridge's terminal failure out to subscribers.

        Iterates a copy for the same reason the connection fan-out does: the
        expected response is to tear this client down, and a subscriber
        unregistering from inside its own callback must not mutate the list
        being walked.
        """
        for cb in list(self._fatal_error_callbacks):
            try:
                cb(error)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.warning("Fatal-error callback raised", exc_info=True)

    def register_leaf_mismatch_callback(self, callback: Callable[[LeafNameMismatch], None]) -> Callable[[], None]:
        """Subscribe to the broker's certificate naming somewhere other than here.

        Fires with the address this client dials and the addresses the broker's
        certificate actually carries, once the pinned CA has been confirmed as
        still the panel's own. So it says something quite narrow and quite
        useful: this *is* the panel, and it is not where the configuration says
        it is -- most often a panel that took a new DHCP lease.

        Not a fatal error and deliberately not on that channel. The transport
        keeps retrying and recovers by itself if the panel comes back to the
        configured address, so a consumer should surface the remedy -- re-point
        the configuration at one of the names reported -- rather than tear
        anything down. Nothing else re-raises it, because there is nothing to
        raise: `ping()` and `get_snapshot()` go on reporting an ordinary outage,
        which is what this is until somebody decides otherwise.

        Fires at most once per outage: the next successful connect re-arms it, so
        a mismatch that lasts a week is one notification and a mismatch that
        recurs after a recovery is a second one.

        Returns an unregister function. Calling it twice is safe.
        """
        self._leaf_mismatch_callbacks.append(callback)

        def unregister() -> None:
            with contextlib.suppress(ValueError):
                self._leaf_mismatch_callbacks.remove(callback)

        return unregister

    def _on_leaf_mismatch(self, mismatch: LeafNameMismatch) -> None:
        """Fan the bridge's name-mismatch report out to subscribers.

        Iterates a copy for the same reason the other two fan-outs do: a
        subscriber unregistering from inside its own callback must not mutate
        the list being walked.
        """
        for cb in list(self._leaf_mismatch_callbacks):
            try:
                cb(mismatch)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.warning("Leaf-mismatch callback raised", exc_info=True)

    def register_schema_change_callback(self, callback: Callable[[str | None, str | None], None]) -> Callable[[], None]:
        """Subscribe to the panel changing schema generation mid-session.

        Fires with ``(previous_version, new_version)`` after the parser has been
        rebuilt, so a consumer reading the client inside the callback sees the new
        generation rather than the one being replaced.

        This exists because swapping the parser is not the whole job. It fixes
        *reading* — values resolve again immediately — but a consumer that built
        devices and entities from the old tree still has the old topology: v1.0 adds
        a MID that the flat tree has no equivalent for, and re-keys EVSEs. Only the
        consumer knows how to rebuild that, so it is told rather than guessed at.

        Returns an unregister function. Calling it twice is safe.
        """
        self._schema_change_callbacks.append(callback)

        def unregister() -> None:
            with contextlib.suppress(ValueError):
                self._schema_change_callbacks.remove(callback)

        return unregister

    async def get_snapshot(self) -> SpanPanelSnapshot:
        """Return current snapshot from accumulated MQTT state.

        Raises SpanPanelStaleDataError if the client is not fully live.
        "Live" means: the bridge is connected AND the Homie accumulator
        has reached ready state. Callers can treat SpanPanelStaleDataError
        as the canonical "panel currently unreachable" signal.

        No network call — snapshot is built from in-memory property values
        when the liveness checks pass.
        """
        if self._bridge is None or self._adapter is None:
            raise SpanPanelStaleDataError("Client not connected — call connect() first")
        # Ahead of the staleness checks, because it is the stronger statement:
        # `SpanPanelStaleDataError` is documented as "panel currently
        # unreachable" and consumers poll through it, which is the right response
        # to a disconnect and the wrong one to a transport that has stopped.
        fatal = self._bridge.fatal_error
        if fatal is not None:
            raise fatal
        if not self._bridge.is_connected():
            raise SpanPanelStaleDataError("MQTT broker disconnected")
        if not self._adapter.is_ready():
            raise SpanPanelStaleDataError("Homie device not ready")
        if not self._snapshot_ready(self._adapter):
            raise SpanPanelStaleDataError(
                "Homie device not ready: its tree has not settled (labels still arriving, or its structure still changing)"
            )
        return self._adapter.build_snapshot()

    # -- CircuitControlProtocol --------------------------------------------

    async def set_circuit_relay(self, circuit_id: str, state: str) -> PublishOutcome:
        """Publish relay state change for a circuit.

        Args:
            circuit_id: Dashless UUID (matches wire format)
            state: "OPEN" or "CLOSED"

        Returns:
            What happened to the command. `PublishState.UNCONFIRMED` is not an
            error -- see `PublishState`.

        Raises:
            SpanPanelServerError: the panel carries no such circuit, or declares
                this circuit's relay non-commandable, so there is nothing to
                publish to. Raised the way `set_evse_charge_limit` raises for a
                charger with no settable limit, and recorded through the
                interceptor first.
        """
        adapter = self._require_adapter()
        target = adapter.set_circuit_relay_target(circuit_id)
        if target is None:
            await self._refuse_circuit_control(
                adapter,
                circuit_id=circuit_id,
                value=state,
                detail="relay not commandable",
                message=f"Circuit {circuit_id!r} declares its relay non-commandable",
            )
        return await self._publish_control(target, state, self._control_deadlines.relay)

    async def set_circuit_priority(self, circuit_id: str, priority: str) -> PublishOutcome:
        """Publish a circuit priority change.

        Args:
            circuit_id: Dashless UUID (matches wire format)
            priority: v2 enum value (NEVER, SOC_THRESHOLD, OFF_GRID)

        Returns:
            What happened to the command. See `PublishState`.

        Raises:
            SpanPanelServerError: the panel carries no such circuit, or the
                circuit is commissioned never-backup, so its priority is not
                writable.
        """
        adapter = self._require_adapter()
        target = adapter.set_circuit_priority_target(circuit_id)
        if target is None:
            await self._refuse_circuit_control(
                adapter,
                circuit_id=circuit_id,
                value=priority,
                detail="priority not settable",
                message=f"Circuit {circuit_id!r} declares its shed priority not settable",
            )
        return await self._publish_control(target, priority, self._control_deadlines.priority)

    async def _refuse_circuit_control(
        self,
        adapter: SchemaAdapter,
        *,
        circuit_id: str,
        value: str,
        detail: str,
        message: str,
    ) -> NoReturn:
        """Refuse a circuit command under the reason that is actually true of it.

        A circuit target builder returns None for two unrelated reasons, and
        this picks between them. `detail` and `message` describe the *control*
        being locked, which is the caller's case; an id the panel carries no
        circuit under is this method's case, and it says so instead.

        The distinction is not cosmetic in either direction. "Declares its relay
        non-commandable" reads as a statement about a circuit that exists, so it
        sends whoever is debugging a mistyped id off to look at a panel's
        commissioning. And `detail` reaches a consumer's `after_publish` -- the
        Home Assistant integration writes it into a security log -- where it is
        read as a fact about the panel rather than as this library's best guess.

        `has_circuit` is asked only once a target has already been refused, so a
        panel that answers it strangely cannot turn a permitted command into a
        refused one; the worst it can do is mislabel a refusal that was going to
        happen either way.
        """
        if not adapter.has_circuit(circuit_id):
            await self._refuse_control(
                device_id=circuit_id,
                value=value,
                detail="no such circuit",
                message=f"Panel carries no circuit {circuit_id!r}",
            )
        await self._refuse_control(device_id=circuit_id, value=value, detail=detail, message=message)

    # -- PanelControlProtocol ----------------------------------------------

    async def set_dominant_power_source(self, value: str) -> PublishOutcome:
        """Publish a dominant power source change for the panel.

        Args:
            value: DPS enum value (GRID, BATTERY, NONE, GENERATOR, PV)

        The adapter names both the topic and the payload, because a schema need
        not accept this vocabulary as it stands: v1.0 routes the command to
        `shed/asserted-islanding-state`, whose enum is `NONE`/`ON_GRID`/`OFF_GRID`.
        Publishing `value` unchanged
        would put a string outside that enum on the wire.

        Refused, with nothing published, when the panel does not declare the
        control settable, and under v1.0 for `NONE` and `UNKNOWN`, which the
        panel would ignore. Under v1.0 the panel also ignores `ON_GRID` and
        `OFF_GRID` while its link to the battery is healthy (the battery's
        `status/communication-state` is `OK`), leaving the published value
        unchanged.
        """
        adapter = self._require_adapter()
        target = adapter.set_dominant_power_source_target()
        if target is None:
            await self._refuse_control(
                device_id=self._serial_number,
                value=value,
                detail="no such control",
                message="Panel offers no settable dominant power source control",
            )
        payload = adapter.dominant_power_source_payload(value)
        if payload is None:
            await self._refuse_control(
                target=target,
                device_id=target.device_id,
                value=value,
                detail="value has no representation",
                message=f"{value!r} has no representation on this schema's control",
            )
        return await self._publish_control(target, payload, self._control_deadlines.dominant_power_source)

    # -- EvseControlProtocol -----------------------------------------------

    async def set_evse_charge_limit(self, node_id: str, amps: int) -> PublishOutcome:
        """Publish a charge-current limit for one commissioned EV charger.

        Args:
            node_id: the key this charger has in `SpanPanelSnapshot.evse`
            amps: the new ceiling, in amps

        Shaped like `set_dominant_power_source` and for the same reason: the
        adapter names both the topic and the payload, because only it knows
        which property this panel's charger declares settable and what bounds
        it. Two refusals rather than one, so the error says which happened —
        "no such control" and "that value may not be written" are different
        facts and a user can act on only one of them.
        """
        adapter = self._require_adapter()
        target = adapter.set_evse_charge_limit_target(node_id)
        if target is None:
            await self._refuse_control(
                device_id=node_id,
                value=str(amps),
                detail="no such control",
                message=f"No settable charge-current limit on EVSE {node_id!r}",
            )
        payload = adapter.evse_charge_limit_payload(node_id, amps)
        if payload is None:
            await self._refuse_control(
                target=target,
                device_id=target.device_id,
                value=str(amps),
                detail="value out of range",
                message=f"{amps} A is outside what EVSE {node_id!r} accepts",
            )
        return await self._publish_control(target, payload, self._control_deadlines.evse_charge_limit)

    # -- EvseLockControlProtocol -------------------------------------------

    async def set_evse_lock(self, node_id: str, locked: bool) -> PublishOutcome:
        """Lock or unlock one commissioned charger's connector.

        Args:
            node_id: the key this charger has in `SpanPanelSnapshot.evse`
            locked: True to lock, False to unlock

        **The snapshot is the authorisation**, as for an adopted property: the
        charger's `lock_control` is the topic, and it is set only where the
        charger declares `switch/lock-state` settable. The value must be one the
        declaration's `$format` lists, so a charger that spells its states
        differently is refused rather than sent a word it does not know.
        """
        value = LOCK_STATE_LOCKED if locked else LOCK_STATE_UNLOCKED
        charger = self._require_adapter().build_snapshot().evse.get(node_id)
        target = None if charger is None else charger.lock_control
        if charger is None or target is None:
            await self._refuse_control(
                device_id=node_id,
                value=value,
                detail="no such control",
                message=f"No settable lock on EVSE {node_id!r}",
            )
        if value not in (charger.lock_state_options or ()):
            await self._refuse_control(
                target=target,
                device_id=target.device_id,
                value=value,
                detail="value not declared",
                message=f"EVSE {node_id!r} does not declare the lock state {value}",
            )
        return await self._publish_control(target, value, self._control_deadlines.evse_lock)

    # -- AdoptedControlProtocol --------------------------------------------

    async def set_adopted_property(self, device_id: str, node_id: str, property_id: str, value: str) -> PublishOutcome:
        """Publish a write to one settable property of an adopted device.

        Args:
            device_id: the adopted device's wire id, as `AdoptedDevice.device_id`
            node_id: the Homie node
            property_id: the Homie property
            value: the payload, already in the property's declared vocabulary

        **The lookup is the authorisation.** No topic is accepted from the
        caller: this finds the property in the current snapshot's adopted
        devices and publishes to the topic that property carries. A device the
        adapter models has no `AdoptedDevice`, and a property the device does not
        declare settable carries no `set_topic`, so neither can be reached from
        here however the arguments are spelled. That is what keeps this from
        being a generic write that routes around the curated setters -- which
        would skip real work, since the islanding assertion needs its value
        translated and the charge-current ceiling refuses values above what the
        charger was commissioned for.

        No payload translation and no bounds check, deliberately. Both exist on
        curated controls because this library knows what those properties mean.
        It knows nothing about an adopted one beyond its declaration, and
        inventing a bound would be inventing a fact about somebody's hardware.
        The caller constrains the value to the declared `format`; the panel
        remains the authority on whether to accept it.
        """
        surface = self._adopted_property(device_id, node_id, property_id)
        if surface is None or surface.set_topic is None:
            await self._refuse_control(
                device_id=device_id,
                node_id=node_id,
                property_id=property_id,
                value=value,
                detail="no settable property",
                message=f"No settable adopted property {node_id}/{property_id} on device {device_id!r}",
            )
        target = ControlTarget(
            topic=surface.set_topic,
            device_id=device_id,
            node_id=node_id,
            property_id=property_id,
        )
        return await self._publish_control(target, value, self._control_deadlines.adopted_property)

    # -- ControlInterceptionProtocol ----------------------------------------

    def set_control_interceptor(self, interceptor: ControlInterceptor | None) -> None:
        """Install the one interceptor every control command passes through.

        `None` removes it. Replacing rather than appending is deliberate: two
        interceptors would raise ordering and precedence questions with no
        principled answer, and a consumer that needs several composes them on
        its own side where it knows which wins.

        See `ControlInterceptor` for the contract, and in particular for what
        this is *not* -- it constrains callers of this client, not anything
        holding the broker credential.
        """
        self._control_interceptor = interceptor

    # -- The one place a control command reaches the wire -------------------

    def _observe(self, adapter: SchemaAdapter) -> None:
        """Watch every property this adapter reports, for write-then-verify.

        One subscription for the life of an adapter, rather than one per command:
        registering per write would mean the no-op check had nothing to read,
        because the *pre*-write value has to already be known when the write
        arrives.

        Re-registered whenever the adapter is replaced -- a transport rebuild or
        a schema-generation change -- because the old instance's callback list
        does not survive it. The observed values are dropped at the same moment:
        they describe a tree that is being replaced, and a stale one would answer
        the no-op check for a panel that no longer exists.

        In-flight verifications are deliberately *not* dropped. A write whose
        deadline outlives the rebuild is re-armed against the new tree for free,
        and if the value never arrives it expires into `UNCONFIRMED`, which is
        the honest answer.
        """
        if self._unregister_property_observer is not None:
            self._unregister_property_observer()
        self._observed_values.clear()
        self._unregister_property_observer = adapter.register_property_callback(self._on_property_value)

    def _on_property_value(self, device_id: str, node_id: str, property_id: str, value: str | None) -> None:
        """Record one property's value and resolve any write waiting for it.

        `None` is a property with no value, such as one the panel cleared. Its
        last value is forgotten, so a write of that value is not taken for a
        no-op, and no write is confirmed by it.
        """
        key = (device_id, node_id, property_id)
        if value is None:
            self._observed_values.pop(key, None)
            return
        self._observed_values[key] = value
        for verification in list(self._verifications):
            if verification.key == key and verification.expected == value and not verification.observed.done():
                verification.observed.set_result(True)

    async def _refuse_control(
        self,
        *,
        device_id: str,
        value: str,
        detail: str,
        message: str,
        target: ControlTarget | None = None,
        node_id: str = "",
        property_id: str = "",
    ) -> NoReturn:
        """Record a command this library refused, then raise it to the caller.

        The one place a refusal that happens *before* `_publish_control` becomes
        visible. Every such refusal is an address that did not resolve -- a relay
        the panel declares non-commandable, a charger with no settable limit, a
        value with no representation on this schema -- and it therefore never
        reached the interceptor at all. `after_publish` is contracted to see
        every command, and the commands it was missing were precisely the ones a
        panel refused, which is the half of an audit worth having.

        `before_publish` is deliberately not consulted. It exists to authorise a
        command that would otherwise be published, and this one would not be
        under any answer it could give; running it would let a veto replace a
        specific reason with "vetoed", and would ask a consumer's policy to rule
        on something the library has already ruled out.

        `target` is passed where the refusal happened *after* the address
        resolved -- a payload this schema cannot represent -- so the audit row
        carries the real topic. Where it is absent the row says so with None
        rather than a topic nothing would have been published to, and
        `node_id` / `property_id` stay empty unless the caller knew them without
        the adapter, which only `set_adopted_property` does.

        Raises:
            SpanPanelServerError: always. The refusal is the point.
        """
        interceptor = self._control_interceptor
        if interceptor is not None:
            command = ControlCommand(
                device_id=target.device_id if target is not None else device_id,
                node_id=target.node_id if target is not None else node_id,
                property_id=target.property_id if target is not None else property_id,
                value=value,
                topic=target.topic if target is not None else None,
            )
            self._fire_after_publish(
                interceptor,
                command,
                PublishOutcome(
                    state=PublishState.FAILED,
                    topic=command.topic,
                    value=value,
                    detail=detail,
                ),
            )
        raise SpanPanelServerError(message)

    async def _publish_control(self, target: ControlTarget, value: str, deadline: float) -> PublishOutcome:
        """Run one control command past the interceptor, then deliver it.

        Interception wraps *everything*, including the refusals and the no-op
        short-circuit, because a consumer's authorisation decision has to be
        made before this client decides anything -- and because an interceptor
        that saw only the commands that reached the wire would be an audit with
        a hole in it exactly where the interesting cases are.

        A veto's exception is re-raised untouched. `after_publish` still fires
        for it, with `FAILED` and a `vetoed` detail.
        """
        interceptor = self._control_interceptor
        if interceptor is None:
            return await self._deliver_control(target, value, deadline)

        command = ControlCommand(
            device_id=target.device_id,
            node_id=target.node_id,
            property_id=target.property_id,
            value=value,
            topic=target.topic,
        )
        try:
            await interceptor.before_publish(command)
        except Exception:  # pylint: disable=broad-exception-caught
            # Not caught to handle -- caught to record the refusal, then
            # re-raised unchanged so the caller sees the interceptor's own
            # exception type and message. `CancelledError` is a BaseException
            # and correctly bypasses this: a cancelled call is not a refusal.
            refusal = PublishOutcome(
                state=PublishState.FAILED,
                topic=target.topic,
                value=value,
                detail="vetoed",
            )
            self._fire_after_publish(interceptor, command, refusal)
            raise

        outcome = await self._deliver_control(target, value, deadline)
        self._fire_after_publish(interceptor, command, outcome)
        return outcome

    def _fire_after_publish(
        self,
        interceptor: ControlInterceptor,
        command: ControlCommand,
        outcome: PublishOutcome,
    ) -> None:
        """Hand the result to the interceptor without waiting for it.

        Awaiting would let a sink that merely hangs -- not raises -- stall every
        control call in the process, which is a worse failure than a late audit
        row. Tracked in `_background_tasks` so it is cancelled on `close()`, and
        so it is not garbage-collected mid-flight.
        """
        loop = self._loop or asyncio.get_running_loop()
        task = loop.create_task(self._run_after_publish(interceptor, command, outcome), name="span_mqtt_after_publish")
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _run_after_publish(
        self,
        interceptor: ControlInterceptor,
        command: ControlCommand,
        outcome: PublishOutcome,
    ) -> None:
        """Await `after_publish`, absorbing whatever it does."""
        try:
            await interceptor.after_publish(command, outcome)
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.warning("Control interceptor's after_publish raised", exc_info=True)

    async def _deliver_control(self, target: ControlTarget, value: str, deadline: float) -> PublishOutcome:
        """Publish one control command and report how far it got.

        Every setter funnels through here, which is what makes the refusals and
        the verification below true of all of them rather than of whichever were
        remembered.

        Two refusals, both of which used to be silent successes:

        - **No bridge.** `close()` clears `_bridge` and leaves `_adapter` in
          place, so `_require_adapter()` passed and the setter returned `None`
          having done nothing at all.
        - **Not connected.** The bridge declines to hand the message to paho at
          all, because paho would queue it and deliver it whenever the broker
          returns. See `AsyncMqttBridge.publish`.

        Anything past those was handed over and may still arrive, so no outcome
        beyond this point is `FAILED`.

        **The no-op short-circuit compares wire vocabulary, not the caller's.**
        `value` here is already the adapter's translation -- a dominant-power-
        source request of `BATTERY` reaches this as `OFF_GRID` under v1.0 -- and
        the observed value is what the panel published. Comparing the caller's
        string would compare two different vocabularies and never match, which
        would burn a full deadline on every no-op write.

        **`CONFIRMED` is strong evidence, not proof.** The panel coalesces every
        API client into a single `USER` requester, so an observed transition to
        the value just written cannot be attributed to this write specifically.
        A second client writing the same value at the same moment is
        indistinguishable.

        **No retry, deliberately.** A relay write is not idempotent in its
        physical effect, and a racing external change may have legitimately
        reverted it. The state is reported and the caller decides.
        """
        bridge = self._bridge
        if bridge is None:
            return PublishOutcome(
                state=PublishState.FAILED,
                topic=target.topic,
                value=value,
                detail="transport is closed",
            )

        key = (target.device_id, target.node_id, target.property_id)
        if self._observed_values.get(key) == value:
            # Nothing will transition, because nothing has to. Waiting out the
            # deadline to discover that is the common case for an automation that
            # writes the same value on every run.
            return PublishOutcome(
                state=PublishState.UNCONFIRMED,
                topic=target.topic,
                value=value,
                no_op=True,
                detail="the property already reports this value",
            )

        # Armed before the publish, so a panel that answers immediately cannot
        # transition in the window between the two.
        verification = _Verification(key=key, expected=value, observed=asyncio.get_running_loop().create_future())
        self._verifications.append(verification)
        acknowledged: asyncio.Future[bool] | None = None
        try:
            acknowledged = bridge.publish(target.topic, value)
            if acknowledged is None:
                return PublishOutcome(
                    state=PublishState.FAILED,
                    topic=target.topic,
                    value=value,
                    detail="broker not connected; refused rather than queued",
                )
            # A discarded message ends the wait as surely as a transition does.
            # Without this the deadline is the only thing that ends it, so a
            # relay write would sit out its full five seconds against a transport
            # that had already thrown the message away and can never report back.
            acknowledged.add_done_callback(partial(_discard_verification, verification))
            try:
                transitioned = await asyncio.wait_for(verification.observed, timeout=deadline)
            except TimeoutError:
                return self._unverified_outcome(target, value, deadline, acknowledged)
            if not transitioned:
                return self._unverified_outcome(target, value, deadline, acknowledged)
            return PublishOutcome(state=PublishState.CONFIRMED, topic=target.topic, value=value)
        finally:
            with contextlib.suppress(ValueError):
                self._verifications.remove(verification)
            # A transition can land before the PUBACK does, leaving this future
            # pending with nobody left to read it. Cancelling settles it, which
            # is what triggers the bridge to forget the message id -- otherwise
            # the pending map grows by one for every confirmed write.
            if acknowledged is not None and not acknowledged.done():
                acknowledged.cancel()

    def _unverified_outcome(
        self,
        target: ControlTarget,
        value: str,
        deadline: float,
        acknowledged: asyncio.Future[bool],
    ) -> PublishOutcome:
        """What to say when the deadline passed without the property reporting back.

        Three different facts, and the broker's QoS-1 acknowledgement is what
        separates them. Folding them together would discard information the
        transport is already holding: "the broker took it and the panel did not
        act" points at the panel, "nothing acknowledged it" points at the link,
        and "the transport discarded it" points at neither.
        """
        if not acknowledged.done() or acknowledged.cancelled():
            acknowledged.cancel()
            return PublishOutcome(
                state=PublishState.UNCONFIRMED,
                topic=target.topic,
                value=value,
                detail=f"no broker acknowledgement and no transition within {deadline}s",
            )
        if acknowledged.result():
            return PublishOutcome(
                state=PublishState.ACCEPTED,
                topic=target.topic,
                value=value,
                detail=f"acknowledged by the broker; no transition within {deadline}s",
            )
        return PublishOutcome(
            state=PublishState.UNCONFIRMED,
            topic=target.topic,
            value=value,
            # Says what happened, not which of the two causes caused it. The
            # bridge discards its outbound queue on a rebuild and on teardown
            # alike, and naming one here reported a `close()` as a rebuild.
            detail="the transport discarded this message before the broker acknowledged; delivery is unknown",
        )

    def _adopted_property(self, device_id: str, node_id: str, property_id: str) -> AdoptedProperty | None:
        """The named property of the named adopted device in the current snapshot.

        Built fresh rather than cached: a device that has left the tree must stop
        being writable the moment it does, and a snapshot is the only thing that
        knows.
        """
        for device in self._require_adapter().build_snapshot().adopted_devices:
            if device.device_id != device_id:
                continue
            for surface in device.properties:
                if surface.node_id == node_id and surface.property_id == property_id:
                    return surface
        return None

    # -- StreamingCapableProtocol ------------------------------------------

    def register_snapshot_callback(
        self,
        callback: Callable[[SpanPanelSnapshot], Awaitable[None]],
    ) -> Callable[[], None]:
        """Register a callback to receive snapshot updates.

        Returns an unregister function.
        """
        self._snapshot_callbacks.append(callback)

        def unregister() -> None:
            try:
                self._snapshot_callbacks.remove(callback)
            except ValueError:
                _LOGGER.debug("Snapshot callback already unregistered")

        return unregister

    async def start_streaming(self) -> None:
        """Enable snapshot callback dispatch on property changes."""
        self._streaming = True

    async def stop_streaming(self) -> None:
        """Disable snapshot callback dispatch."""
        self._streaming = False
        self._cancel_snapshot_timer()

    # -- Internal callbacks ------------------------------------------------

    def _on_message(self, topic: str, payload: str) -> None:
        """Handle incoming MQTT message (called from asyncio loop)."""
        # The bootstrap signal, observed rather than parsed, and deliberately ahead of
        # the adapter guard: reading it is what tells the generations apart, so it
        # cannot be something only a chosen parser can do.
        #
        # Matched on suffix so no Homie domain constant has to exist in the transport.
        # Only the root device's copy counts -- under parent/child every device has an
        # `info` node, and a child's copy would otherwise overwrite the panel's answer
        # depending on retained-message ordering.
        if topic.endswith(f"/{self._serial_number}/info/data-model-version"):
            self._observed_data_model_version = payload or None
            # This is the trigger for a mid-session generation change, not the
            # reconnect edge. The edge fires the instant the broker accepts a
            # connection, which on a real upgrade is *before* the panel has bound
            # its HTTP port -- observed as `Cannot reach panel` roughly 25ms after
            # reconnect, with no further edge to retry on because MQTT had already
            # succeeded. The retained tree arrives only once the new panel is
            # actually publishing, which makes this the first moment the answer
            # exists at all.
            self._schedule_redispatch()

        adapter = self._adapter
        if adapter is None:
            return

        was_ready = adapter.is_ready()
        adapter.handle_message(topic, payload)

        # Check if device just became ready
        if not was_ready and adapter.is_ready():
            if self._ready_event is not None:
                self._ready_event.set()
            self._start_settling(adapter)

        # Dispatch snapshot callbacks if streaming
        if self._streaming and self._snapshot_ready(adapter) and self._loop is not None:
            if self._snapshot_interval <= 0:
                # Real-time mode — dispatch immediately, no debounce.
                self._create_dispatch_task()
            elif self._snapshot_timer is None:
                # Schedule debounced dispatch
                self._snapshot_timer = self._loop.call_later(self._snapshot_interval, self._fire_snapshot)

    def _on_connection_change(self, connected: bool) -> None:
        """Handle MQTT connection state change (called from asyncio loop).

        Fans out an edge-only notification to registered connection
        callbacks. Duplicate state transitions are suppressed so subscribers
        only see real edges.

        Subscribing is not this handler's job. The bridge subscribes each
        session on the CONNACK that opened it, before this runs, and
        subscribing again here would not be harmless: the broker answers every
        SUBSCRIBE by replaying the whole retained tree, so each one adds another
        copy of the tree to the burst a connection receives.

        On disconnect, any pending snapshot-debounce timer is cancelled
        so a stale timer cannot dispatch a post-disconnect snapshot.
        """
        if connected:
            _LOGGER.debug("MQTT connection established")
            # A reconnect can be a different panel generation than the one we
            # dispatched on. Checked only on a real edge: connected=True can repeat
            # with no disconnect between, when paho's `reconnect()` replaces a
            # socket without reporting one, and refetching the schema on each of
            # those would be a HTTP round trip per duplicate.
            if not self._live:
                self._schedule_redispatch()
        else:
            _LOGGER.debug("MQTT connection lost")
            # Cancel any pending snapshot-debounce timer so it cannot
            # fire post-disconnect with a stale snapshot.
            self._cancel_snapshot_timer()

        # Edge-only dispatch
        if connected == self._live:
            return
        self._live = connected

        # Iterate a copy — subscribers may unregister during their callback
        for cb in list(self._connection_callbacks):
            try:
                cb(connected)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.warning("Connection callback raised", exc_info=True)

    def _schedule_redispatch(self) -> None:
        """Reconsider the panel's schema generation, off the calling callback.

        Both callers are synchronous — the connection-change handler and the message
        handler — and the work is a HTTP round trip, so it is handed to the loop.

        Cheap to call often: the MQTT trigger fires on every retained
        `info/data-model-version`, and the common case is that it agrees with the
        active adapter. That is answered here without scheduling anything, so a
        steady-state panel costs one string comparison per republish.
        """
        if self._loop is None or self._adapter is None:
            # No loop means connect() never ran, so there is nothing dispatched to
            # reconsider and no loop to schedule the reconsideration on.
            return
        if self._redispatch_in_flight:
            return
        if not self._generation_appears_changed():
            return
        self._redispatch_in_flight = True
        task = self._loop.create_task(self._redispatch_if_generation_changed())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _generation_appears_changed(self) -> bool:
        """Whether any signal we hold suggests a parser other than the active one.

        Deliberately permissive: it gates scheduling, not the swap itself. The
        authoritative comparison happens in `_redispatch_if_generation_changed`
        against a freshly fetched REST schema, so a false positive here costs one
        HTTP request and a false negative costs a missed upgrade.
        """
        try:
            active, _ = select_adapter_key(self._data_model_version)
            observed, _ = select_adapter_key(self._observed_data_model_version)
        except SpanPanelSchemaVersionError:
            # Unreadable version. Let the full path report it properly.
            return True
        return active != observed

    async def _fetch_schema_with_retry(self) -> V2HomieSchema | None:
        """Read the panel's REST schema, waiting for HTTP to catch up with the broker.

        A panel that has just restarted accepts MQTT before it serves HTTP — the
        broker is listening while the application is still binding its port. The
        first attempt at a real upgrade failed 25ms after reconnect with
        `Cannot reach panel`, and because MQTT had reconnected successfully there
        was no further edge to retry on, leaving the wrong parser in place for the
        rest of the session.

        **This waits as long as it takes, and that is deliberate.** Every bounded
        version of it has been wrong, twice for the same reason: the bound was
        sized against a reboot somebody had measured, and the next reboot was not
        that reboot. Giving up has no upside to weigh against being wrong. The
        triggers for another attempt are the reconnect edge and the retained
        `data-model-version` message, and a panel that finishes booting after the
        loop gave up produces neither — so exhausting a bound does not mean
        "try again later", it means stranded until somebody reloads by hand.

        Nor does waiting cost the freshness of anything. Energy sensors already
        hold their last valid reading through an outage on their own grace period,
        which exists precisely so a gap does not become an `unknown` and a
        statistics spike; that mechanism is untouched by how long this waits, and
        it is the thing that would have justified a deadline here. What is left is
        one HTTP GET every thirty seconds to a device on the local network, which
        is less traffic than the ordinary snapshot poll.

        Ends on success, on cancellation — `close()` cancels this task, so unload
        and shutdown are prompt — or on an error that is not the panel still
        coming up, which is left to raise.
        """
        delay = _REDISPATCH_RETRY_INITIAL_S
        attempts = 0
        while True:
            try:
                return await self._fetch_schema()
            except SpanPanelTLSVerificationError:
                # Before its parent, which the next clause would retry forever.
                # A verification failure cannot succeed on a later attempt --
                # the anchor is fixed for the session -- so it is precisely the
                # "error that is not the panel still coming up" this loop's
                # contract leaves to raise. The redispatch wrapper logs it once
                # per trigger, and escalation belongs to the MQTT side: a
                # rotated CA surfaces through the bridge's own diagnosis and
                # fatal-error channel, which reconnects share with this trigger.
                raise
            except (
                SpanPanelConnectionError,
                SpanPanelTimeoutError,
                # The panel answering rather than refusing: a 5xx from its front
                # end while the application behind it starts, or a 200 carrying a
                # body that cannot be a schema. The ordinary shape of a reboot,
                # because a device brings its network stack and proxy up before
                # its application -- and the shape that stranded two live installs
                # when it was not caught here.
                SpanPanelServerError,
            ) as exc:
                attempts += 1
                if attempts == 1 or attempts % _REDISPATCH_LOG_EVERY == 0:
                    # First failure, then occasionally. A panel that never returns
                    # would otherwise write a line every thirty seconds forever,
                    # and the second line is worth no more than the first.
                    _LOGGER.warning(
                        "Panel is not serving its schema yet (%s). Attempt %d; still "
                        "waiting, and the parser stays as it is until it answers.",
                        exc,
                        attempts,
                    )
                await asyncio.sleep(delay)
                delay = min(delay * 2, _REDISPATCH_RETRY_MAX_S)

    async def _redispatch_if_generation_changed(self) -> None:
        """Swap the parser when the panel comes back as a different schema generation.

        The adapter is chosen once, at connect, from the REST `dataModelVersion`.
        Everything after that reuses it: `connect()` short-circuits on the cached
        `self._schema`, the reconnect path re-subscribes with the existing adapter's
        topics, and `_on_pre_rebuild` rebuilds from the cached schema on the stated
        assumption that "the Homie schema cannot change within a session".

        A firmware upgrade breaks that assumption exactly. The panel disconnects and
        returns as a different generation while the consumer's session is still open
        — no reload, no new `connect()`, so nothing ever reconsiders. Observed as a
        flat panel upgrading to v1.0 underneath a live client: the client reconnected,
        kept the flat parser, and read the v1.0 tree with it. It logged one
        `Invalid $description JSON` and then reported every circuit as missing, which
        is a wrong answer rather than an error.

        Failure here is deliberately non-fatal. The panel is reachable over MQTT or
        this callback would not be running, and its HTTP endpoint may lag that by
        seconds while it finishes booting; treating a refused fetch as fatal would
        turn a slow boot into a dead integration. The generation is re-read on the
        next reconnect, and a stale parser reports missing data rather than wrong
        data, because the two schemas do not share a topic shape.
        """
        try:
            await self._redispatch_once()
        except SpanPanelTLSVerificationError:
            # Before the catch-all, whose text blames a slow boot. This is the
            # one refetch failure that is not one: the schema endpoint answered
            # with a certificate the session's anchor rejects, which cannot fix
            # itself on a later attempt and must not steer a user investigating
            # an interception toward waiting. Still non-fatal here for the
            # catch-all's reason -- nothing may escape a fire-and-forget task --
            # and the next reconnect edge re-arms the attempt.
            _LOGGER.error(
                "Could not follow the panel's schema-generation change: the schema refetch "
                "failed certificate verification against the pinned CA, so the %r parser is "
                "unchanged. If the panel's CA rotated with the firmware, the broker "
                "connection will surface it; otherwise check what answers the panel's "
                "HTTPS port.",
                self._data_model_version,
                exc_info=True,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            # Nothing may escape here. This runs as a fire-and-forget task, so an
            # escaping exception becomes "Task exception was never retrieved" in
            # the log and the parser silently stays on the old generation --
            # which is the failure this whole method exists to prevent, arrived at
            # by a different route. That is not hypothetical: a 502 from a
            # rebooting panel did exactly this on two live installs.
            #
            # Logged at ERROR with the consequence spelled out, because the user's
            # remedy is a reload and nothing else will tell them so.
            _LOGGER.error(
                "Could not follow the panel's schema-generation change; the %r parser is "
                "unchanged and its data will read as missing. Reload the integration once "
                "the panel is fully back up.",
                self._data_model_version,
                exc_info=True,
            )
        finally:
            # Released only when the swap is finished, not when the fetch is.
            # Clearing it after the fetch left a window that the slowest step in
            # the method sits inside: `_preload_adapter` imports the new parser in
            # a thread and takes seconds on a cold schema_1 import, and through
            # all of it `_data_model_version` still holds the old value, so
            # `_generation_appears_changed()` was still true. A second retained
            # `data-model-version` message -- or the connect edge -- scheduled a
            # second redispatch, and the consumer got two schema-change callbacks
            # for one upgrade. The integration reloads its config entry off that
            # callback, so that is a reload racing its own teardown.
            self._redispatch_in_flight = False

    async def _redispatch_once(self) -> None:
        """The body of one redispatch. See `_redispatch_if_generation_changed`."""
        schema = await self._fetch_schema_with_retry()
        if schema is None:
            return

        before = self._data_model_version
        try:
            new_key, _ = select_adapter_key(schema.data_model_version)
            old_key, _ = select_adapter_key(before)
        except SpanPanelSchemaVersionError:
            _LOGGER.warning(
                "Panel reports data-model-version %r after reconnect, which no adapter "
                "major can be read from; keeping the %r parser",
                schema.data_model_version,
                before,
            )
            return

        if new_key == old_key:
            return

        # Before anything is mutated, because this is where the upgrade can turn
        # out to be one this install cannot follow: a new generation may need a
        # package this install lacks, and a panel that returns on flat firmware
        # has no parser in any release from 3.11.0 on. The caller is a
        # fire-and-forget task, so an escaping error would surface as a bare
        # traceback; naming the problem and keeping the parser we have is the
        # same non-fatal stance the fetch retry takes above.
        try:
            await self._preload_adapter(schema)
        except SpanPanelFlatSchemaUnsupportedError as exc:
            _LOGGER.error(
                "Panel came back from schema generation %s on flat firmware: %s Keeping the %s "
                "parser, which will report missing data rather than wrong data.",
                old_key,
                exc,
                old_key,
            )
            return
        except (SpanPanelAdapterMissingError, SpanPanelAdapterIncompatibleError) as exc:
            _LOGGER.error(
                "Panel upgraded from schema generation %s to %s, but this install cannot "
                "parse the new one: %s. Keeping the %s parser, which will report missing "
                "data rather than wrong data until the adapter is installed.",
                old_key,
                new_key,
                exc,
                old_key,
            )
            return

        _LOGGER.warning(
            "Panel changed schema generation while connected: data-model-version %r -> "
            "%r (%s -> %s). Rebuilding the parser; entities will repopulate from the "
            "new tree.",
            before,
            schema.data_model_version,
            old_key,
            new_key,
        )
        self._schema = schema
        # Set here rather than relying on `_build_adapter`, which only records it on
        # the dispatching path. A client constructed with an injected `adapter_factory`
        # skips that branch, and would go on reporting the generation it started with
        # after having been rebuilt for a different one.
        self._data_model_version = schema.data_model_version
        # The new parser has seen none of the tree, so it needs the replay a
        # SUBSCRIBE brings. `_build_adapter` hands the bridge its topics, which on a
        # live session subscribes them at once and drops the old generation's
        # filter, and between sessions waits for the next CONNACK.
        self._build_adapter(schema)
        # Ready is a property of the tree, and this is a different tree. Leaving the
        # old event set would let `is_ready()` answer for a parser that has not seen
        # a single message yet.
        self._ready_event = asyncio.Event()

        # Announced after the swap, so a consumer inspecting the client from inside
        # the callback sees the generation it is being told about. Iterate a copy —
        # a subscriber may unregister while handling this, and reloading a config
        # entry (the expected response) tears down the very object that registered.
        for cb in list(self._schema_change_callbacks):
            try:
                cb(before, schema.data_model_version)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.warning("Schema-change callback raised", exc_info=True)

    def _on_pre_rebuild(self) -> None:
        """Reset Homie accumulator state before the bridge rebuilds its paho client.

        Called synchronously from the bridge's `_rebuild_client` before the
        old paho client is torn down and the new one is wired up. Discards
        any stale `$state=disconnected` cached during the outage so the
        new subscription's retained messages repopulate from a clean slate.
        The fresh adapter hands its topics to the bridge, which subscribes the
        rebuilt client's session on its CONNACK. It is unsettled by
        construction, so nothing is dispatched from it until its tree has
        passed the readiness gate.

        Schema-derived state (`_schema`, `_schema_hash`,
        `_previous_schema_types`) is intentionally preserved — the Homie
        schema cannot change within a session, so the cache remains valid
        and a refetch would just add cost. If the panel reboots and the
        schema actually changed, the existing drift-detection log fires on
        the next session's `connect()`. `field_metadata` needs no preserving:
        it reads the live adapter, so it re-derives itself from the rebuilt
        tree once that tree is ready again.

        A cached schema is also what makes the rebuild safe to run from a
        synchronous callback. ``_build_adapter`` can raise — on an unreadable
        version, or on a key nothing provides — but a cached schema means
        connect() already dispatched and resolved successfully on this exact
        value, so neither can fail here. The guard below is what enforces that:
        no schema means connect() never completed, and there is nothing to
        rebuild.
        """
        if self._schema is None:
            # Pre-rebuild fired before connect() cached the schema. Treat as a
            # no-op — there is no accumulator state to reset because connect()
            # never completed.
            return
        _LOGGER.debug("Pre-rebuild — resetting Homie accumulator")
        self._build_adapter(self._schema)

    # -- The readiness gate ------------------------------------------------
    #
    # One gate for every snapshot this client hands out, whichever path built the
    # tree it comes from. A tree is complete once every device has described
    # itself; its labels -- circuit names, DER models, the feed links that key an
    # inverter and type its circuit -- are separate retained values that a broker
    # may replay after the last description. `connect()` used to wait those
    # out on its own, so the first snapshot after a bridge rebuild was dispatched
    # from a tree that had its shape and not its labels: an inverter keyed by its
    # device id, and its feeding circuit read as a load, for one dispatch.
    #
    # Complete is also not finished. A producer announcing its tree on a live
    # connection is complete after its first description, which declares nothing,
    # and at every step on the way to its last. So the gate also waits for the
    # tree to stop changing: no structural event (`structural_generation`) for
    # `_TREE_QUIET_S`, and still ready at the end of it.
    #
    # The adapter answers what is still missing (`circuit_nodes_missing_names`,
    # which also bounds the feed, model and serial waits with its own grace) and how
    # often the tree has changed. The waiting itself lives here, once, and runs
    # for every tree from its ready edge.

    def _snapshot_ready(self, adapter: SchemaAdapter) -> bool:
        """Whether `adapter`'s tree may be handed out: complete, and settled."""
        return adapter.is_ready() and self._settled_adapter is adapter

    def _start_settling(self, adapter: SchemaAdapter) -> None:
        """Start the settle wait for `adapter`'s tree, unless it is settled or already settling.

        Called on every ready edge. A tree can drop out of readiness and return
        within one adapter's life -- a device commissioned mid-session is
        undescribed for a moment -- and that is not a new tree, so it neither
        restarts a wait in progress nor reopens a settled one. A structural
        event during the wait restarts its quiet window instead (`_TreeQuiet`).

        The exception is a wait that ran out while the tree was not ready. It
        settles nothing (see `_settle`), so the tree's next ready edge starts a
        fresh wait here, with its own window, label wait and deadline. Only a
        ready edge starts one, and only one runs at a time, so a tree that keeps
        dropping out of readiness costs at most one bounded wait per edge.
        """
        if self._loop is None or self._settled_adapter is adapter or self._settling_adapter is adapter:
            return
        self._settling_adapter = adapter
        task = self._loop.create_task(self._settle(adapter), name="span_mqtt_settle_labels")
        self._settle_task = task
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _settle(self, adapter: SchemaAdapter) -> None:
        """Wait for `adapter`'s tree to settle, open the gate for it, and dispatch what it now holds.

        A tree replaced while this waited -- a second rebuild, a generation swap --
        is left unsettled: its successor has a wait of its own.

        The dispatch is not optional. The replay is a burst, and a panel can be
        quiet once it ends; without it a streaming consumer would see nothing from
        the rebuilt tree until some value happened to change. It goes out at
        once, past the debounce: the tree has by then held still for the quiet
        window, or the wait has run out and the tree is served as it is.

        A wait that runs out while the tree is ready opens the gate on the tree as
        it is, and an adapter that raises is waited out to the same deadline (see
        `_wait_until_settled`). A wait that runs out while the tree is **not**
        ready opens nothing and settles nothing: nothing could be served then
        anyway, and settling would let the tree's next ready instant through with
        no window and no label wait, however partial it is. Its next ready edge
        starts a fresh bounded wait instead (`_start_settling`). The guard here
        is the last resort behind all that: nothing awaits a rebuild's settle, so
        an exception escaping the wait itself would close the gate for the tree's
        whole life without a word, and the tree is served as it is.
        Cancellation is not a failure and still propagates; `close()` relies on it.

        Only the client's first wait, which is connect's, reports a timeout as a
        warning. A label that is never published would otherwise be warned about
        again on every broker reconnect, and the user can act on it once.
        """
        first = not self._has_settled
        self._has_settled = True
        try:
            ready = await self._wait_until_settled(
                adapter,
                timeout=_SETTLE_TIMEOUT_S,
                timeout_level=logging.WARNING if first else logging.DEBUG,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            _LOGGER.error("Could not tell whether the panel's tree has settled; serving it as it is", exc_info=True)
            ready = True
        if self._settling_adapter is adapter:
            self._settling_adapter = None
        if self._adapter is not adapter or not ready:
            return
        self._settled_adapter = adapter
        if self._streaming:
            self._create_dispatch_task()

    async def _wait_until_settled(self, adapter: SchemaAdapter, timeout: float, timeout_level: int) -> bool:
        """Wait until `adapter`'s tree is quiet, still ready and missing nothing, or the timeout elapses.

        Answers whether the gate may open: False only when the wait ran out on a
        poll whose `is_ready()` said the tree is not ready. A poll that raised
        cannot say, and the tree is then served as it is, as before.

        Polls at short intervals rather than reacting to messages, because both
        the quiet window and the adapter's grace must be able to run out while
        the panel is silent. Each poll asks the adapter three things: its
        `structural_generation()` (fed to `_TreeQuiet`), `is_ready()`, and
        `circuit_nodes_missing_names()`. The timeout runs from the ready edge and
        is not restarted by a structural event, so a tree that never stops
        changing is served at the same deadline as one whose label never
        arrives. A timeout is not fatal: entities fall back to placeholder
        names, and what was still outstanding is logged at `timeout_level`.

        A poll that raises counts as one that found the tree unsettled, and
        restarts the quiet window; the wait goes on to its deadline. A transient
        fault then costs nothing, and cannot open the gate early on whatever
        names happen to have arrived -- which, on a first install, a consumer
        turns into permanent entity ids. The fault is reported at ERROR once per
        wait, with its exception.
        """
        deadline = time.monotonic() + timeout
        quiet = _TreeQuiet()
        fault_reported = False
        while True:
            now = time.monotonic()
            missing: list[str] | None
            ready: bool | None
            try:
                still = quiet.observe(adapter.structural_generation(), now)
                ready = adapter.is_ready()
                missing = adapter.circuit_nodes_missing_names()
            except Exception:  # pylint: disable=broad-exception-caught
                quiet.restart()
                still = False
                ready = None
                missing = None
                if not fault_reported:
                    _LOGGER.error(
                        "Could not ask the parser whether the panel's tree has settled; waiting it out",
                        exc_info=True,
                    )
                    fault_reported = True
            if still and ready and missing is not None and not missing:
                _LOGGER.debug("The panel's tree is complete, labelled and quiet")
                return True
            if now >= deadline:
                break
            await asyncio.sleep(_SETTLE_POLL_INTERVAL_S)

        if ready is False:
            _LOGGER.log(
                timeout_level,
                "Timed out waiting for the panel's device tree to settle: it is not ready, so nothing is "
                "served until its next ready edge, which starts a fresh wait",
            )
            return False
        if missing is None:
            _LOGGER.log(timeout_level, "Timed out waiting for circuit names (the parser could not say which are missing)")
        elif missing:
            _LOGGER.log(
                timeout_level,
                "Timed out waiting for circuit names (%d still missing): %s",
                len(missing),
                missing[:5],
            )
        else:
            _LOGGER.log(
                timeout_level,
                "Timed out waiting for the panel's device tree to settle (it had not held still for the "
                "quiet window); serving it as it is",
            )
        return True

    def _create_dispatch_task(self) -> None:
        """Create a background task to build and dispatch a snapshot."""
        if self._loop is None:
            return
        task = self._loop.create_task(
            self._dispatch_snapshot(),
            name="span_mqtt_dispatch_snapshot",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _fire_snapshot(self) -> None:
        """Timer callback — clear timer and dispatch one snapshot."""
        self._snapshot_timer = None
        self._create_dispatch_task()

    def _cancel_snapshot_timer(self) -> None:
        """Cancel any pending debounce timer."""
        if self._snapshot_timer is not None:
            self._snapshot_timer.cancel()
            self._snapshot_timer = None

    def set_snapshot_interval(self, interval: float) -> None:
        """Update the snapshot debounce interval at runtime.

        Args:
            interval: Seconds between snapshot dispatches. ``0`` (or any
                non-positive value) disables debounce and dispatches a
                snapshot for every incoming property message — real-time
                mode, intended for fast consumers.
        """
        self._snapshot_interval = interval
        # Cancel any pending timer so the new interval takes effect on next message
        self._cancel_snapshot_timer()

    async def _dispatch_snapshot(self) -> None:
        """Build snapshot and send to all registered callbacks.

        Guarded by the same liveness predicate as get_snapshot() — if the
        bridge has disconnected, or the tree is not ready or has not settled,
        no dispatch occurs. This prevents a pending debounce timer
        that was scheduled just before a disconnect or a rebuild from delivering
        a stale or half-replayed snapshot to subscribers after the fact.
        """
        bridge = self._bridge
        adapter = self._adapter
        if bridge is None or not bridge.is_connected() or adapter is None or not self._snapshot_ready(adapter):
            _LOGGER.debug(
                "Skipping stale snapshot dispatch (bridge_connected=%s, homie_ready=%s, tree_settled=%s)",
                bridge is not None and bridge.is_connected(),
                adapter is not None and adapter.is_ready(),
                adapter is not None and self._settled_adapter is adapter,
            )
            return
        snapshot = adapter.build_snapshot()
        for cb in list(self._snapshot_callbacks):
            try:
                await cb(snapshot)
            except Exception:  # pylint: disable=broad-exception-caught
                _LOGGER.warning("Snapshot callback error", exc_info=True)

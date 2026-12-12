"""The readiness gate opens once the tree has stopped changing, not at the first instant it is complete.

A producer that builds its tree on a live connection is complete at many
instants before its last. PanelBench's start-up, recorded as published
(`tests/fixtures/panelbench_startup_stream.json`), has its root `ready` at
message 2 with a description that declares nothing, so a gate that opened on the
first complete instant served a panel with no circuits, no PCS and no MID, and a
consumer comparing structure fingerprints reloaded. The gate now waits for no
structural event (`structural_generation`) for `_TREE_QUIET_S`, and for the tree
to be ready still at the end of it, inside the settle's existing timeout.

Driven through the real transport entry point, `_on_message`, with the real
parent/child parser and one fake clock for both the client and the adapter. The
poll interval is zero so the settle polls between any two messages, as the
bridge's one-packet-per-read callback lets it on a real loop. No test waits on
wall-clock time: every wait is for an observable condition, bounded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from dataclasses import dataclass
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from reference_payloads.startup_stream import PANEL, Message, retained_replay, startup_stream
from span_panel_api import adapters
from span_panel_api.exceptions import SpanPanelStaleDataError
from span_panel_api.models import SpanPanelSnapshot, V2HomieSchema
from span_panel_api.mqtt import client as client_module
from span_panel_api.mqtt.client import SpanMqttClient, _TreeQuiet
from span_panel_api.mqtt.models import MqttClientConfig
from span_panel_api.protocol import ADAPTER_CONTRACT_VERSION
from span_panel_api_schema_1 import SchemaOneAdapter

from conftest import FAST_CONTROL_DEADLINES

_STREAM = startup_stream()
_REPLAY = retained_replay(_STREAM)
_QUIET = client_module._TREE_QUIET_S

_MID = f"{PANEL}-SIM-BESS-32T-TANDEMS-001-mid"
_MID_DESCRIPTION = f"ebus/5/{_MID}/$description"

_GAP_S = 0.005
"""The clock's step between two messages of a live stream.

Received live through mosquitto, PanelBench's structural messages followed one
another within 12 ms, most within 1 ms. Five milliseconds is of that order, and
it takes the recording's announcement past the quiet window end to end, so the
clock moves through the whole announcement as it would live.

It is not what holds the gate in the stream tests below. In this recording
`is_ready()` is False from message 3 until the root's `info/model` is valued,
near the end, so the "still ready" check holds it there; the restarts themselves
are proven by the window tests further down.
"""

_CONDITION_BOUND_S = 5.0


class _Clock:
    """The one clock the client's settle and the adapter's grace both read."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class _Probe:
    """How often the settle has asked the adapter for its structural generation."""

    polls: int = 0


def _schema() -> V2HomieSchema:
    return V2HomieSchema(firmware_version="", types_schema_hash="sha256:test", types={}, data_model_version="1.0")


@pytest.fixture(name="clock")
def _clock_fixture(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(client_module, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(client_module, "_SETTLE_POLL_INTERVAL_S", 0)
    return clock


@pytest.fixture(name="broker")
def _broker(mqtt_client_mock: MagicMock, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """The mocked broker, with a panel whose REST schema says what its tree says."""
    monkeypatch.setattr(client_module, "get_homie_schema", AsyncMock(return_value=_schema()))
    return mqtt_client_mock


def _client(clock: _Clock, probe: _Probe) -> SpanMqttClient:
    class _Probed(SchemaOneAdapter):
        def structural_generation(self) -> int:
            probe.polls += 1
            return super().structural_generation()

    def factory(serial_number: str, schema: V2HomieSchema) -> SchemaOneAdapter:
        return _Probed(serial_number, schema, clock=clock)

    return SpanMqttClient(
        host="192.168.1.1",
        serial_number=PANEL,
        broker_config=MqttClientConfig(broker_host="broker.local", username="user", password="pass"),
        snapshot_interval=0,
        adapter_factory=factory,
        data_model_version="1.0",
        schema=_schema(),
        control_deadlines=FAST_CONTROL_DEADLINES,
    )


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(_CONDITION_BOUND_S):
        while not condition():
            await asyncio.sleep(0)


def _gate_open(client: SpanMqttClient) -> bool:
    adapter = client._adapter
    return adapter is not None and client._snapshot_ready(adapter)


async def _looked(client: SpanMqttClient, probe: _Probe) -> None:
    """The settle has judged the tree as it now stands, twice, or has already opened the gate.

    Twice because quiet is confirmed by a second poll (`_TreeQuiet`).
    """
    start = probe.polls
    await _until(lambda: probe.polls >= start + 2 or _gate_open(client))


async def _between_packets() -> None:
    """What runs between two packets on a real loop: every task that is ready, and those they start.

    The bridge reads one MQTT packet per reader callback, so a settle the last
    packet woke, and the dispatch it schedules, both run before the next packet
    is read. A few turns let that chain finish.
    """
    for _ in range(3):
        await asyncio.sleep(0)


async def _held(probe: _Probe, connect: asyncio.Task[None]) -> bool:
    """Whether the settle is still waiting, so `connect()` has not returned.

    Asked by letting it poll once more: a settle that has finished polls no
    more, and the connect it ended returns within a few loop turns instead.
    """
    start = probe.polls
    await _until(lambda: probe.polls > start or connect.done())
    return not connect.done()


async def _connecting(client: SpanMqttClient) -> asyncio.Task[None]:
    connect = asyncio.create_task(client.connect())
    await _until(lambda: client._bridge is not None and client._bridge.is_connected())
    return connect


def _deliver(client: SpanMqttClient, messages: Iterable[Message]) -> None:
    """Messages arriving at one instant, in one burst."""
    for message in messages:
        client._on_message(message.topic, message.payload)


def _whole(messages: Iterable[Message]) -> SpanPanelSnapshot:
    """The snapshot of the tree `messages` leave, built once every one of them has arrived."""
    adapter = SchemaOneAdapter(PANEL, _schema(), clock=_Clock())
    for message in messages:
        adapter.handle_message(message.topic, message.payload)
    return adapter.build_snapshot()


def _mid_identity(snapshot: SpanPanelSnapshot) -> tuple[str | None, ...] | None:
    mid = snapshot.mid
    if mid is None:
        return None
    return (mid.vendor_name, mid.model, mid.serial_number, mid.hardware_version, mid.software_version)


def _shape(snapshot: SpanPanelSnapshot) -> tuple[object, ...]:
    """What a consumer builds devices and entities from, and compares to decide on a reload."""
    return (
        snapshot.structure_fingerprint,
        frozenset(snapshot.circuits),
        frozenset(snapshot.pv_inverters),
        snapshot.pcs is not None,
        _mid_identity(snapshot),
    )


# ---------------------------------------------------------------------------
# PanelBench's start-up, live
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connect_while_the_panel_announces_its_tree_returns_the_whole_tree(broker: MagicMock, clock: _Clock) -> None:
    """The snapshot a caller can take the moment `connect()` returns is of the final tree.

    The recording arrives message by message, the settle free to poll between
    any two. On a gate that opened at the first complete instant, connect
    returned at message 2 and that snapshot had no circuits at all.
    """
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)

    first: SpanPanelSnapshot | None = None
    for message in _STREAM:
        client._on_message(message.topic, message.payload)
        clock.advance(_GAP_S)
        await _between_packets()
        if first is None and connect.done():
            first = await client.get_snapshot()

    assert first is not None, "connect had not returned when the panel finished starting"

    expected = _whole(_STREAM)
    assert expected.circuits and expected.pcs is not None and expected.mid is not None, "precondition: a whole tree"
    assert _shape(first) == _shape(expected)

    await client.close()


@pytest.mark.asyncio
async def test_a_rebuild_while_the_panel_announces_its_tree_dispatches_only_the_whole_tree(
    broker: MagicMock, clock: _Clock
) -> None:
    """A panel announcing its tree live, met by a fresh parser after a bridge rebuild.

    Every snapshot dispatched is of the final tree. The first complete instant's
    empty tree, dispatched, is what made a consumer reload and log a WARNING for
    each of its MID and PCS sensors.
    """
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    await _looked(client, probe)
    clock.advance(2 * _QUIET)
    await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)

    dispatched: list[SpanPanelSnapshot] = []

    async def record(snapshot: SpanPanelSnapshot) -> None:
        dispatched.append(snapshot)

    client.register_snapshot_callback(record)
    await client.start_streaming()

    client._on_pre_rebuild()
    for message in _STREAM:
        client._on_message(message.topic, message.payload)
        clock.advance(_GAP_S)
        await _between_packets()
    clock.advance(2 * _QUIET)
    await _until(lambda: _gate_open(client))
    await _until(lambda: bool(dispatched))

    expected = _shape(_whole(_STREAM))
    assert [_shape(snapshot) for snapshot in dispatched] == [expected] * len(dispatched)

    await client.close()


def _leftover_states() -> tuple[Message, ...]:
    """What PanelBench leaves retained after a graceful stop: every device's last `$state`.

    The root's is `disconnected`, each child's still `ready`. A subscriber that
    attaches before the panel starts again receives these first.
    """
    root = f"ebus/5/{PANEL}/$state"
    states = dict.fromkeys(message.topic for message in _STREAM if message.topic.endswith("/$state"))
    return tuple(Message(topic, "disconnected" if topic == root else "ready") for topic in states)


@pytest.mark.asyncio
async def test_a_restart_over_leftover_states_returns_the_whole_tree(broker: MagicMock, clock: _Clock) -> None:
    """The leftover states open nothing: the root's is `disconnected`, so the tree is not ready until the live announcement makes it so.

    What this proves is the first snapshot after such a restart: the whole tree,
    not the children's leftover `ready` states nor the announcement's first
    complete instant.
    """
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _leftover_states())
    clock.advance(2 * _QUIET)

    first: SpanPanelSnapshot | None = None
    for message in _STREAM:
        client._on_message(message.topic, message.payload)
        clock.advance(_GAP_S)
        await _between_packets()
        if first is None and connect.done():
            first = await client.get_snapshot()

    assert first is not None, "connect had not returned when the panel finished starting"
    assert _shape(first) == _shape(_whole(_STREAM))

    await client.close()


# ---------------------------------------------------------------------------
# The window itself
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_structural_event_restarts_the_window(broker: MagicMock, clock: _Clock) -> None:
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    await _looked(client, probe)

    clock.advance(0.8 * _QUIET)
    await _looked(client, probe)
    assert await _held(probe, connect), "the gate opened before the window had run"

    description = next(message.payload for message in _REPLAY if message.topic == _MID_DESCRIPTION)
    client._on_message(_MID_DESCRIPTION, description)
    await _looked(client, probe)
    clock.advance(0.4 * _QUIET)
    await _looked(client, probe)
    assert await _held(probe, connect), "a description did not restart the window"

    clock.advance(0.4 * _QUIET)
    await _looked(client, probe)
    assert await _held(probe, connect), "a description did not restart the window"

    clock.advance(0.4 * _QUIET)
    await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)

    await client.close()


@pytest.mark.asyncio
async def test_a_value_does_not_restart_the_window(broker: MagicMock, clock: _Clock) -> None:
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    await _looked(client, probe)

    clock.advance(0.8 * _QUIET)
    await _looked(client, probe)
    client._on_message(f"ebus/5/{PANEL}/power-flows/pv", "1000")
    clock.advance(0.4 * _QUIET)
    await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)

    await client.close()


@pytest.mark.asyncio
async def test_the_tree_must_still_be_ready_when_the_window_ends(broker: MagicMock, clock: _Clock) -> None:
    """A root that goes back to `init` and stays there is not served, however quiet it is.

    And when it is ready again, that is a structural event like any other: the
    window runs again before the gate opens.
    """
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    client._on_message(f"ebus/5/{PANEL}/$state", "init")
    await _looked(client, probe)

    clock.advance(2 * _QUIET)
    await _looked(client, probe)
    assert await _held(probe, connect), "the gate opened on a tree that is not ready"

    client._on_message(f"ebus/5/{PANEL}/$state", "ready")
    await _looked(client, probe)
    assert await _held(probe, connect), "the gate opened at the ready edge, without a window"

    clock.advance(_QUIET)
    await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)

    await client.close()


@pytest.mark.asyncio
async def test_a_tree_that_keeps_changing_is_served_at_the_settle_timeout(
    broker: MagicMock, clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """The timeout runs from the ready edge, and no structural event extends it.

    Connect's own wait says why at WARNING, as it does for a label that never arrives.
    """
    probe = _Probe()
    client = _client(clock, probe)
    description = next(message.payload for message in _REPLAY if message.topic == _MID_DESCRIPTION)

    with caplog.at_level(logging.DEBUG, logger="span_panel_api.mqtt.client"):
        connect = await _connecting(client)
        _deliver(client, _REPLAY)
        await _looked(client, probe)
        ready_edge = clock.now
        while clock.now + 0.5 * _QUIET < ready_edge + client_module._SETTLE_TIMEOUT_S:
            clock.advance(0.5 * _QUIET)
            client._on_message(_MID_DESCRIPTION, description)
            await _looked(client, probe)
            assert await _held(
                probe, connect
            ), f"served {clock.now - ready_edge:.2f}s after the ready edge, before the timeout"

        clock.advance(_QUIET)
        await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "span_panel_api.mqtt.client" and record.levelno == logging.WARNING
    ]
    assert (
        "Timed out waiting for the panel's device tree to settle (it had not held still for the quiet window); "
        "serving it as it is"
    ) in warnings

    await client.close()


# ---------------------------------------------------------------------------
# A wait that runs out on a tree that is not ready
# ---------------------------------------------------------------------------


_ROOT_STATE = f"ebus/5/{PANEL}/$state"


async def _run_out_not_ready(client: SpanMqttClient, clock: _Clock, probe: _Probe, connect: asyncio.Task[None]) -> None:
    """Send the root back to `init` and let connect's wait run out on it."""
    client._on_message(_ROOT_STATE, "init")
    await _looked(client, probe)
    clock.advance(client_module._SETTLE_TIMEOUT_S + _QUIET)
    await asyncio.wait_for(connect, timeout=_CONDITION_BOUND_S)


@pytest.mark.asyncio
async def test_a_wait_that_runs_out_on_a_tree_that_is_not_ready_settles_nothing(
    broker: MagicMock, clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """The gate stays shut, and no wait is left running: nothing polls until the next ready edge.

    Connect's own wait says so at WARNING.
    """
    probe = _Probe()
    client = _client(clock, probe)
    with caplog.at_level(logging.DEBUG, logger="span_panel_api.mqtt.client"):
        connect = await _connecting(client)
        _deliver(client, _REPLAY)
        await _run_out_not_ready(client, clock, probe, connect)

    assert not _gate_open(client)
    with pytest.raises(SpanPanelStaleDataError):
        await client.get_snapshot()

    polls = probe.polls
    clock.advance(client_module._SETTLE_TIMEOUT_S)
    for _ in range(20):
        await asyncio.sleep(0)
    assert probe.polls == polls, "a wait kept polling after it ran out"
    assert not _gate_open(client)

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "span_panel_api.mqtt.client" and record.levelno == logging.WARNING
    ]
    assert (
        "Timed out waiting for the panel's device tree to settle: it is not ready, so nothing is served "
        "until its next ready edge, which starts a fresh wait"
    ) in warnings

    await client.close()


@pytest.mark.asyncio
async def test_the_next_ready_edge_after_such_a_wait_runs_the_whole_window_again(broker: MagicMock, clock: _Clock) -> None:
    """Settling the adapter at the timeout let its next ready instant through at once, however partial."""
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    await _run_out_not_ready(client, clock, probe, connect)

    client._on_message(_ROOT_STATE, "ready")
    await _looked(client, probe)
    assert not _gate_open(client), "the ready edge opened the gate without a window"

    clock.advance(0.8 * _QUIET)
    await _looked(client, probe)
    assert not _gate_open(client), "the gate opened before the window had run"

    clock.advance(0.4 * _QUIET)
    await _until(lambda: _gate_open(client))
    assert _shape(await client.get_snapshot()) == _shape(_whole(_REPLAY))

    await client.close()


@pytest.mark.asyncio
async def test_the_next_ready_edge_after_such_a_wait_waits_for_labels_again(broker: MagicMock, clock: _Clock) -> None:
    """A circuit name still outstanding holds the fresh wait past its quiet window, until the name arrives."""
    name = next(message for message in _REPLAY if message.topic.endswith("/info/name"))
    probe = _Probe()
    client = _client(clock, probe)
    connect = await _connecting(client)
    _deliver(client, (message for message in _REPLAY if message is not name))
    await _run_out_not_ready(client, clock, probe, connect)

    client._on_message(_ROOT_STATE, "ready")
    await _looked(client, probe)
    clock.advance(2 * _QUIET)
    await _looked(client, probe)
    assert not _gate_open(client), "the gate opened with a circuit name outstanding"

    client._on_message(name.topic, name.payload)
    await _until(lambda: _gate_open(client))

    await client.close()


@pytest.mark.asyncio
async def test_the_fresh_wait_is_bounded_like_the_first(broker: MagicMock, clock: _Clock) -> None:
    """A tree that never goes quiet after such a ready edge is still served, at the fresh wait's own deadline."""
    probe = _Probe()
    client = _client(clock, probe)
    description = next(message.payload for message in _REPLAY if message.topic == _MID_DESCRIPTION)
    connect = await _connecting(client)
    _deliver(client, _REPLAY)
    await _run_out_not_ready(client, clock, probe, connect)

    client._on_message(_ROOT_STATE, "ready")
    await _looked(client, probe)
    ready_edge = clock.now
    while clock.now + 0.5 * _QUIET < ready_edge + client_module._SETTLE_TIMEOUT_S:
        clock.advance(0.5 * _QUIET)
        client._on_message(_MID_DESCRIPTION, description)
        await _looked(client, probe)
        assert not _gate_open(client), f"served {clock.now - ready_edge:.2f}s after the ready edge, before the timeout"

    clock.advance(_QUIET)
    await _until(lambda: _gate_open(client))

    await client.close()


# ---------------------------------------------------------------------------
# Quiet is confirmed by a second poll
# ---------------------------------------------------------------------------


def test_a_stalled_loop_does_not_count_as_quiet_on_its_own() -> None:
    """After a stall the first poll finds the window run with the socket's backlog barely read.

    It only marks the window run. A structural message in the backlog, read
    before the next poll, restarts it.
    """
    quiet = _TreeQuiet()
    assert not quiet.observe(1, 0.0)
    assert not quiet.observe(1, 5.0), "a single poll after a stall opened the gate"
    assert not quiet.observe(2, 5.25)
    assert not quiet.observe(2, 5.25 + _QUIET)
    assert quiet.observe(2, 5.5 + _QUIET)


def test_a_poll_that_could_not_read_the_generation_restarts_the_window() -> None:
    quiet = _TreeQuiet()
    assert not quiet.observe(1, 0.0)
    assert not quiet.observe(1, _QUIET)
    quiet.restart()
    assert not quiet.observe(1, _QUIET + 0.25)
    assert not quiet.observe(1, 2 * _QUIET + 0.25)
    assert quiet.observe(1, 2 * _QUIET + 0.5)


# ---------------------------------------------------------------------------
# Every adapter answers it
# ---------------------------------------------------------------------------


def test_an_adapter_without_a_structural_generation_is_refused_at_discovery() -> None:
    """The gate cannot hold a tree still without it, so a stale adapter is named, not driven."""
    assert "structural_generation" in adapters._REQUIRED_MEMBERS
    members: dict[str, object] = {
        name: (lambda self, *args, **kwargs: None) for name in adapters._REQUIRED_MEMBERS if name != "structural_generation"
    }
    members["ADAPTER_CONTRACT"] = ADAPTER_CONTRACT_VERSION
    stale = type("Stale", (), members)

    assert not adapters._is_adapter_class(stale)
    assert "structural_generation" in adapters._describe_defect(stale)

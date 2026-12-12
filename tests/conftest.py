"""Shared pytest configuration and fixtures for SPAN Panel API tests."""

from __future__ import annotations

import ast
import asyncio
import itertools
import json
from pathlib import Path
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator, Mapping
import sys
from unittest.mock import MagicMock, patch

import paho.mqtt.client as paho
import pytest
from paho.mqtt.client import ConnectFlags
from paho.mqtt.reasoncodes import ReasonCode

from expected_failures import EXPECTED_FAILURES
from installed_adapters import DISTRIBUTION_MODULE, install_distribution
import span_panel_api._http as _http_mod
from span_panel_api.adapters import _reset_adapter_cache
from span_panel_api.models import V2HomieSchema
from span_panel_api.mqtt.client import SpanMqttClient
from span_panel_api.mqtt.control import ControlDeadlines
from span_panel_api_schema_1.const import HOMIE_DOMAIN, HOMIE_VERSION, TYPE_CIRCUIT, TYPE_PANEL


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark every test `expected_failures.py` lists as a strict expected failure.

    A row naming a file that does not exist, or a test that file does not
    define, is a typo, a rename or a deletion that would silently mark nothing,
    so it stops the run. The check reads the files themselves rather than what
    this run collected, so a partial run (`-k`, one file) judges every row the
    same way a full one does.
    """
    stale = stale_rows(EXPECTED_FAILURES, config.rootpath)
    if stale:
        raise pytest.UsageError(f"expected_failures.py names tests that do not exist: {', '.join(stale)}")
    for item in items:
        if not isinstance(item, pytest.Function):
            continue
        path = item.nodeid.partition("::")[0]
        reason = EXPECTED_FAILURES.get(f"{path}::{item.originalname}")
        if reason is not None:
            item.add_marker(pytest.mark.xfail(strict=True, reason=reason))


def stale_rows(rows: Iterable[str], root: Path) -> list[str]:
    """The rows, sorted, whose file under `root` is missing or defines no such test."""
    defined: dict[str, frozenset[str]] = {}
    stale: list[str] = []
    for key in rows:
        path, _, name = key.partition("::")
        if path not in defined:
            defined[path] = _test_functions(root / path)
        if name not in defined[path]:
            stale.append(key)
    return sorted(stale)


def _test_functions(path: Path) -> frozenset[str]:
    """The test functions `path` defines under the default `test` prefix, or none if it is not a file.

    At module level or as a method of one of its `Test` classes, read from the
    source, so nothing is imported to answer.
    """
    if not path.is_file():
        return frozenset()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    names = {node.name for node in tree.body if isinstance(node, functions)}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            names.update(member.name for member in node.body if isinstance(member, functions))
    return frozenset(name for name in names if name.startswith("test"))


@pytest.fixture(autouse=True)
def _reset_ssl_cache() -> None:
    """Ensure the module-level SSL context cache doesn't leak between tests."""
    _http_mod._ssl_cache.context = None
    _http_mod._ssl_cache.lock = None


@pytest.fixture(autouse=True)
def _reset_plaintext_warnings() -> None:
    """The plaintext warning is said once per host per process; each test starts unwarned."""
    _http_mod._reset_plaintext_warnings()


@pytest.fixture
def install_adapters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Mapping[str, str]], None]]:
    """Install a distribution registering more schema adapters, beside the shipped one.

    Takes entry-point names to class names in `installed_adapters`. The
    distribution goes on `sys.path` for the test only, so discovery finds it through
    `importlib.metadata` exactly as it finds schema-1, and the loader's cache is reset
    on both sides of it.
    """

    def install(adapters: Mapping[str, str]) -> None:
        install_distribution(tmp_path, adapters)
        monkeypatch.syspath_prepend(str(tmp_path))
        _reset_adapter_cache()

    yield install
    _reset_adapter_cache()
    sys.modules.pop(DISTRIBUTION_MODULE, None)


# ---------------------------------------------------------------------------
# Constants shared across MQTT tests
# ---------------------------------------------------------------------------

SERIAL = "nj-2316-XXXX"
TOPIC_PREFIX = f"{HOMIE_DOMAIN}/{HOMIE_VERSION}"
TOPIC_PREFIX_SERIAL = f"{TOPIC_PREFIX}/{SERIAL}"


def _description(
    device_type: str,
    name: str,
    *,
    nodes: dict[str, dict[str, object]] | None = None,
    children: tuple[str, ...] = (),
    root: str | None = None,
) -> str:
    """A Homie 5 `$description`, as the parent/child parser reads one."""
    document: dict[str, object] = {
        "homie": "5.0",
        "version": 1,
        "type": device_type,
        "name": name,
        "nodes": nodes or {},
        "children": list(children),
        "extensions": [],
    }
    if root is not None:
        document["root"] = root
        document["parent"] = root
    return json.dumps(document)


_INFO_NODE: dict[str, dict[str, object]] = {
    "info": {"type": "info", "properties": {"data-model-version": {"datatype": "string"}}}
}

# The panel declaring only its data model version: with `$state=ready` the
# smallest tree the parent/child parser calls ready. The version itself must be
# published too (`DATA_MODEL_VERSION_TOPIC`), because connect() cross-checks it
# against the REST schema's and refuses a panel whose two answers disagree.
MINIMAL_DESCRIPTION = _description(TYPE_PANEL, "Panel", nodes=_INFO_NODE)

DATA_MODEL_VERSION_TOPIC = f"{TOPIC_PREFIX_SERIAL}/info/data-model-version"
"""Where the panel publishes the data model version `MOCK_SCHEMA` reports over REST, `1.0`."""

DESCRIBED_CIRCUIT = "aabbccdd11223344556677889900aabb"
"""The device id of the one circuit `DESCRIPTION_WITH_CIRCUIT` declares, which is also its circuit id."""

# The same panel with one circuit child, for tests that command one. A circuit
# the panel never declared yields no target and is refused, so
# `MINIMAL_DESCRIPTION` cannot stand in: a control test on it would be asserting
# that a write to an unknown circuit reaches the broker. The circuit itself is
# described by `CIRCUIT_MESSAGES`.
DESCRIPTION_WITH_CIRCUIT = _description(TYPE_PANEL, "Panel", nodes=_INFO_NODE, children=(DESCRIBED_CIRCUIT,))

CIRCUIT_MESSAGES: tuple[tuple[str, str], ...] = (
    (
        f"{TOPIC_PREFIX}/{DESCRIBED_CIRCUIT}/$description",
        _description(
            TYPE_CIRCUIT,
            "Kitchen Lights",
            nodes={
                "info": {"type": "info", "properties": {"name": {"datatype": "string"}}},
                "switch": {
                    "type": "switch",
                    "properties": {"relay": {"datatype": "enum", "format": "OPEN,CLOSED", "settable": True}},
                },
                "load-shed": {
                    "type": "load-shed",
                    "properties": {
                        "priority": {"datatype": "enum", "format": "NEVER,SOC_THRESHOLD,OFF_GRID,UNKNOWN", "settable": True}
                    },
                },
            },
            root=SERIAL,
        ),
    ),
    (f"{TOPIC_PREFIX}/{DESCRIBED_CIRCUIT}/info/name", "Kitchen Lights"),
    (f"{TOPIC_PREFIX}/{DESCRIBED_CIRCUIT}/switch/relay", "CLOSED"),
    (f"{TOPIC_PREFIX}/{DESCRIBED_CIRCUIT}/$state", "ready"),
)
"""The circuit `DESCRIPTION_WITH_CIRCUIT` declares: described, named and ready, with a settable relay and priority."""


def flat_schema(panel_size: int = 32) -> V2HomieSchema:
    """A flat-schema REST response declaring ``panel_size`` breaker spaces.

    No ``data_model_version``: absence is exactly what marks a payload as flat,
    so this is what dispatch reads to refuse the panel as flat firmware.
    """
    return V2HomieSchema(
        firmware_version="test",
        types_schema_hash="sha256:test",
        types={
            "energy.ebus.device.circuit": {
                "space": {"datatype": "integer", "format": f"1:{panel_size}:1"},
            },
        },
    )


def parent_child_schema(data_model_version: str = "1.0") -> V2HomieSchema:
    """A parent/child REST response, as r202633+ firmware serves it.

    ``types`` is empty because that firmware keeps its definitions under
    ``deviceClasses`` — which is exactly why the version has to be read before
    anything tries to parse the payload.
    """
    return V2HomieSchema(
        firmware_version="spanos2/r202633/01",
        types_schema_hash="sha256:test",
        types={},
        data_model_version=data_model_version,
    )


# Mock schema for SpanMqttClient.connect(): a parent/child panel.
MOCK_SCHEMA = parent_child_schema()


# ---------------------------------------------------------------------------
# Mock MQTT client fixture
# ---------------------------------------------------------------------------


def _make_fake_sock() -> MagicMock:
    """Create a fake socket with fileno=-1 (skips add_reader/add_writer)."""
    sock = MagicMock()
    sock.fileno.return_value = -1
    return sock


@pytest.fixture
async def mqtt_client_mock() -> AsyncGenerator[MagicMock, None]:
    """Patch AsyncMQTTClient to return a MagicMock that simulates paho.

    The mock wires up ``connect()`` to trigger the bridge's ``on_connect``
    and ``on_socket_open`` callbacks, exactly matching HA core's mock pattern.

    Yields the mock client instance (``cls.return_value``).
    """
    loop = asyncio.get_running_loop()
    fake_sock = _make_fake_sock()

    def _connect(
        host: str = "",
        port: int = 0,
        keepalive: int = 60,
        **_kwargs: object,
    ) -> int:
        """Simulate paho connect — fire socket + CONNACK callbacks."""
        # Socket open goes through the sync bridge → call_soon_threadsafe
        mock_client.on_socket_open(mock_client, None, fake_sock)
        mock_client.on_socket_register_write(mock_client, None, fake_sock)
        # Schedule on_connect on event loop (we're in executor thread)
        loop.call_soon_threadsafe(
            mock_client.on_connect,
            mock_client,
            None,
            ConnectFlags(session_present=0),
            ReasonCode(packetType=2, aName="Success"),
            None,
        )
        return 0

    mids = itertools.count(1)

    def _publish(topic: str, payload: object = None, qos: int = 0, **_kwargs: object) -> MagicMock:
        """Simulate a QoS-1 publish, PUBACK included.

        The acknowledgement is scheduled rather than fired inline for two
        reasons, and both are how a real broker behaves: a PUBACK is a round
        trip, and `AsyncMqttBridge.publish` registers its waiter after
        `client.publish()` returns, so an inline callback would arrive before
        there was anything to resolve. Without this every setter test waits out
        a real deadline for an acknowledgement that never comes.
        """
        info = MagicMock(rc=0, mid=next(mids))
        if qos > 0:
            loop.call_soon(
                mock_client.on_publish,
                mock_client,
                None,
                info.mid,
                ReasonCode(packetType=4, aName="Success"),
                None,
            )
        return info

    def _reconnect() -> int:
        """Simulate paho reconnect."""
        mock_client.on_socket_open(mock_client, None, fake_sock)
        mock_client.on_socket_register_write(mock_client, None, fake_sock)
        loop.call_soon_threadsafe(
            mock_client.on_connect,
            mock_client,
            None,
            ConnectFlags(session_present=0),
            ReasonCode(packetType=2, aName="Success"),
            None,
        )
        return 0

    with (
        patch("span_panel_api.mqtt.connection.AsyncMQTTClient") as cls,
        patch("span_panel_api.mqtt.connection.download_ca_cert", return_value="FAKE-PEM"),
        patch("span_panel_api.mqtt.connection.build_panel_ssl_context", return_value=MagicMock()),
        patch("span_panel_api.mqtt.client.get_homie_schema", return_value=MOCK_SCHEMA),
        patch("span_panel_api.factory.get_homie_schema", return_value=MOCK_SCHEMA),
    ):
        mock_client = cls.return_value
        mock_client.connect.side_effect = _connect
        mock_client.reconnect.side_effect = _reconnect
        mock_client.subscribe.return_value = (0, 1)
        # A fresh paho client holds no socket until it connects.
        mock_client.socket.return_value = None
        mock_client.publish.side_effect = _publish
        mock_client.disconnect.return_value = 0
        mock_client.loop_read.return_value = 0
        mock_client.loop_write.return_value = 0
        mock_client.loop_misc.return_value = paho.MQTT_ERR_SUCCESS

        yield mock_client


async def until_the_parser_exists(client: SpanMqttClient) -> None:
    """Wait until connect() has built its parser, from which point a delivered message is read.

    For a test that runs connect() in the background and feeds the tree through
    `_on_message`: a message delivered before the parser exists is dropped. A
    fixed sleep guessed at the moment, and connect() reaches the parser only
    after resolving the adapter in a thread, which a loaded machine stretches
    past any guess.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while client.adapter is None:
        assert loop.time() < deadline, "connect() never built its parser"
        await asyncio.sleep(0.005)


def acking_bridge() -> MagicMock:
    """A bridge stub whose publishes are acknowledged immediately.

    `AsyncMqttBridge.publish` hands back a future that resolves when the broker
    PUBACKs, and `SpanMqttClient._publish_control` awaits it to decide between
    `ACCEPTED` and `UNCONFIRMED`. A bare `MagicMock` answers with a `Mock`, which
    cannot be awaited, so every control test needs a real future -- and would
    otherwise each grow its own.
    """
    bridge = MagicMock()

    def _publish(_topic: str, _payload: str) -> asyncio.Future[bool]:
        acknowledged: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        acknowledged.set_result(True)
        return acknowledged

    bridge.publish.side_effect = _publish
    return bridge


#: Control deadlines short enough that a test asserting *where* a command went
#: does not also wait out the real 2--5 second window in which the panel would
#: have reported it back. The production defaults exist for a physical
#: contactor; a mock panel that never echoes anything would burn one per setter.
FAST_CONTROL_DEADLINES = ControlDeadlines(
    relay=0.05,
    priority=0.05,
    dominant_power_source=0.05,
    evse_charge_limit=0.05,
    evse_lock=0.05,
    adopted_property=0.05,
)

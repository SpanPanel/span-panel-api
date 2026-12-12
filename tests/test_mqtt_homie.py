"""MQTT transport tests: the broker configuration and the client's own surface.

Tests cover:
- MqttClientConfig model
- SpanMqttClient capabilities
- Relay, priority and islanding-assertion control reaching the bridge
- Snapshot and ping over a ready parser
- Streaming callbacks
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from reference_payloads.schema_one import parent_child_tree, replay
from reference_payloads.synthetic_trees import FIRMWARE_VERSION, PANEL_ID, panel, tree
from span_panel_api.exceptions import SpanPanelServerError
from span_panel_api.mqtt.client import SpanMqttClient
from span_panel_api.mqtt.connection import AsyncMqttBridge
from span_panel_api.mqtt.const import MQTT_DEFAULT_MQTTS_PORT, MQTT_DEFAULT_WS_PORT, MQTT_DEFAULT_WSS_PORT
from span_panel_api.mqtt.models import MqttClientConfig
from span_panel_api.protocol import PanelCapability

from conftest import FAST_CONTROL_DEADLINES, acking_bridge


class _ConnectedBridge(AsyncMqttBridge):
    """Minimal bridge stub: always reports connected. No I/O setup."""

    def __init__(self) -> None:  # noqa: D107
        # Bypass AsyncMqttBridge.__init__ — avoids TLS/network setup.
        self._fatal_error = None

    def is_connected(self) -> bool:  # noqa: D102
        return True


SERIAL = "nj-2316-XXXX"


# ---------------------------------------------------------------------------
# MqttClientConfig
# ---------------------------------------------------------------------------


class TestMqttClientConfig:
    def test_defaults(self) -> None:
        config = MqttClientConfig(broker_host="broker.local", username="u", password="p")
        assert config.mqtts_port == MQTT_DEFAULT_MQTTS_PORT
        assert config.ws_port == MQTT_DEFAULT_WS_PORT
        assert config.wss_port == MQTT_DEFAULT_WSS_PORT
        assert config.transport == "tcp"
        assert config.use_tls is True

    def test_effective_port_tcp(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p")
        assert config.effective_port == MQTT_DEFAULT_MQTTS_PORT

    def test_effective_port_websockets_tls(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p", transport="websockets", use_tls=True)
        assert config.effective_port == MQTT_DEFAULT_WSS_PORT

    def test_effective_port_websockets_no_tls(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p", transport="websockets", use_tls=False)
        assert config.effective_port == MQTT_DEFAULT_WS_PORT

    def test_frozen(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p")
        with pytest.raises(AttributeError):
            config.broker_host = "other"


# ---------------------------------------------------------------------------
# SpanMqttClient — protocol compliance
# ---------------------------------------------------------------------------


class TestSpanMqttClientProtocol:
    def test_capabilities(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p")
        client = SpanMqttClient(
            host="192.168.1.1",
            serial_number=SERIAL,
            broker_config=config,
            control_deadlines=FAST_CONTROL_DEADLINES,
        )
        caps = client.capabilities
        assert PanelCapability.EBUS_MQTT in caps
        assert PanelCapability.PUSH_STREAMING in caps
        assert PanelCapability.CIRCUIT_CONTROL in caps
        assert PanelCapability.BATTERY_SOE in caps
        assert PanelCapability.EBUS_MQTT in caps  # MQTT-only transport


# ---------------------------------------------------------------------------
# SpanMqttClient — relay, priority and islanding-assertion control
# ---------------------------------------------------------------------------

REFERENCE_PANEL = "example-40t-001"
"""The root of the reference parent/child capture."""

CONTROLLED_CIRCUIT = "0ab966b95f92a6a51ec548485aa85f54"
"""Kitchen Lights in the reference capture, whose relay and priority are declared settable.

The declaration matters: a circuit the panel never published, or published as
not settable, is refused, so a publishing test on one would be asserting that
a write the panel never offered reaches the wire.
"""


def _client(serial_number: str = REFERENCE_PANEL) -> SpanMqttClient:
    config = MqttClientConfig(broker_host="h", username="u", password="p")
    return SpanMqttClient(
        host="192.168.1.1",
        serial_number=serial_number,
        broker_config=config,
        control_deadlines=FAST_CONTROL_DEADLINES,
    )


class TestSpanMqttClientControl:
    @pytest.mark.asyncio
    async def test_set_circuit_relay_publishes(self) -> None:
        client = _client()
        client._adapter = replay(parent_child_tree(), REFERENCE_PANEL)
        mock_bridge = acking_bridge()
        client._bridge = mock_bridge

        await client.set_circuit_relay(CONTROLLED_CIRCUIT, "OPEN")

        mock_bridge.publish.assert_called_once_with(f"ebus/5/{CONTROLLED_CIRCUIT}/switch/relay/set", "OPEN")

    @pytest.mark.asyncio
    async def test_set_circuit_priority_publishes(self) -> None:
        client = _client()
        client._adapter = replay(parent_child_tree(), REFERENCE_PANEL)
        mock_bridge = acking_bridge()
        client._bridge = mock_bridge

        await client.set_circuit_priority(CONTROLLED_CIRCUIT, "NEVER")

        mock_bridge.publish.assert_called_once_with(f"ebus/5/{CONTROLLED_CIRCUIT}/load-shed/priority/set", "NEVER")

    @pytest.mark.asyncio
    async def test_set_dominant_power_source_publishes_the_islanding_assertion(self) -> None:
        """The published vocabulary (`BATTERY`) translated to the panel's (`OFF_GRID`)."""
        client = _client()
        client._adapter = replay(parent_child_tree(), REFERENCE_PANEL)
        mock_bridge = acking_bridge()
        client._bridge = mock_bridge

        await client.set_dominant_power_source("BATTERY")

        mock_bridge.publish.assert_called_once_with(
            f"ebus/5/{REFERENCE_PANEL}/shed/asserted-islanding-state/set",
            "OFF_GRID",
        )

    @pytest.mark.asyncio
    async def test_set_dominant_power_source_without_a_settable_assertion_raises(self) -> None:
        """A panel that declares no settable assertion has no write to aim at."""
        client = _client(PANEL_ID)
        client._adapter = replay(tree(panel()), PANEL_ID)

        with pytest.raises(SpanPanelServerError, match="no settable dominant power source control"):
            await client.set_dominant_power_source("GRID")


# ---------------------------------------------------------------------------
# SpanMqttClient — snapshot and ping
# ---------------------------------------------------------------------------


class TestSpanMqttClientSnapshot:
    @pytest.mark.asyncio
    async def test_get_snapshot_returns_homie_state(self) -> None:
        client = _client(PANEL_ID)
        client._adapter = replay(tree(panel()), PANEL_ID)
        client._bridge = _ConnectedBridge()
        # Fed directly rather than through `_on_message`, so the readiness gate
        # is passed explicitly.
        await client._settle(client._adapter)

        snapshot = await client.get_snapshot()
        assert snapshot.serial_number == PANEL_ID
        assert snapshot.firmware_version == FIRMWARE_VERSION

    @pytest.mark.asyncio
    async def test_ping_false_no_bridge(self) -> None:
        assert await _client().ping() is False

    @pytest.mark.asyncio
    async def test_ping_true_when_connected_and_ready(self) -> None:
        client = _client(PANEL_ID)
        mock_bridge = MagicMock()
        mock_bridge.is_connected.return_value = True
        # ping() consults this first: a MagicMock would answer with a Mock, which
        # is neither None nor raisable.
        mock_bridge.fatal_error = None
        client._bridge = mock_bridge
        client._adapter = replay(tree(panel()), PANEL_ID)

        assert await client.ping() is True


# ---------------------------------------------------------------------------
# SpanMqttClient — streaming callbacks
# ---------------------------------------------------------------------------


class TestSpanMqttClientStreaming:
    @pytest.mark.asyncio
    async def test_register_and_unregister_snapshot_callback(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p")
        client = SpanMqttClient(
            host="192.168.1.1",
            serial_number=SERIAL,
            broker_config=config,
            control_deadlines=FAST_CONTROL_DEADLINES,
        )

        callback = AsyncMock()
        unregister = client.register_snapshot_callback(callback)
        assert len(client._snapshot_callbacks) == 1
        unregister()
        assert len(client._snapshot_callbacks) == 0

    @pytest.mark.asyncio
    async def test_start_stop_streaming(self) -> None:
        config = MqttClientConfig(broker_host="h", username="u", password="p")
        client = SpanMqttClient(
            host="192.168.1.1",
            serial_number=SERIAL,
            broker_config=config,
            control_deadlines=FAST_CONTROL_DEADLINES,
        )

        assert client._streaming is False
        await client.start_streaming()
        assert client._streaming is True
        await client.stop_streaming()
        assert client._streaming is False

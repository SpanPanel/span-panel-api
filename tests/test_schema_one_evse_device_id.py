"""A charger carries its wire device id beside its snapshot key.

`SpanEvseSnapshot.node_id`, the charger's key in `SpanPanelSnapshot.evse`, is its
serial where it publishes one and its device id otherwise, so the key moves if the
serial arrives after the charger was first seen. `device_id` is the id the tree
names it by, the same under either key, so a consumer can recognise the charger
it already holds, as it can a battery (`SpanBatterySnapshot.device_id`) or an
inverter (`SpanPVSnapshot.device_id`).
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from reference_payloads.captures import CAPTURES, capture_snapshot, capture_tree
from reference_payloads.schema_one import replay
from reference_payloads.synthetic_trees import PANEL_ID, SyntheticDevice, evse, panel, tree
from span_panel_api.models import SpanEvseSnapshot

_SERIAL = "info/serial-number"
_CHARGER_TYPE = "energy.ebus.device.evse"


def _chargers(*devices: SyntheticDevice) -> dict[str, SpanEvseSnapshot]:
    return replay(tree(panel(), *devices), PANEL_ID).build_snapshot().evse


def _unserialled(device: SyntheticDevice) -> SyntheticDevice:
    """The same charger with its declared serial not (yet) valued."""
    return replace(device, values={path: value for path, value in device.values.items() if path != _SERIAL})


def test_a_charger_keyed_by_its_serial_carries_its_device_id() -> None:
    chargers = _chargers(evse("evse-a"))

    assert chargers["evse-a-serial"].device_id == "evse-a"


def test_a_charger_keyed_by_its_device_id_carries_the_same_device_id() -> None:
    """The key a consumer saw before the serial arrived, and the id that stays put when it does."""
    before = _chargers(_unserialled(evse("evse-a")))
    after = _chargers(evse("evse-a"))

    assert before["evse-a"].device_id == "evse-a"
    assert after["evse-a-serial"].device_id == before["evse-a"].device_id


def test_two_chargers_each_carry_their_own_device_id() -> None:
    chargers = _chargers(evse("evse-a"), _unserialled(evse("evse-b")))

    assert {key: charger.device_id for key, charger in chargers.items()} == {
        "evse-a-serial": "evse-a",
        "evse-b": "evse-b",
    }


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_captured_charger_carries_the_device_id_the_tree_names_it_by(stem: str) -> None:
    tree_ = capture_tree(stem)
    declared = sorted(device_id for device_id in tree_.devices if tree_.device_type(device_id) == _CHARGER_TYPE)

    assert sorted(str(charger.device_id) for charger in capture_snapshot(stem).evse.values()) == declared

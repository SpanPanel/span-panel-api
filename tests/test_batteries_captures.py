"""Every battery a capture declares reaches `batteries`, keyed as the rule says, over every reference capture.

A battery is keyed by its serial where it publishes a non-empty one, else by
the circuit that feeds it, else by its device id. With one battery,
`battery` is that battery field for field; with none, the absent record. The
legacy key names the first battery in tree order. Each expectation is read
from the capture being replayed.
"""

from __future__ import annotations

import pytest

from reference_payloads.captures import CAPTURES, CaptureTree, capture_snapshot, capture_tree, circuit_fed_batteries
from span_panel_api.models import SpanBatterySnapshot

_BESS_TYPE = "energy.ebus.device.bess"
_SERIAL = "info/serial-number"


def _batteries(tree: CaptureTree) -> tuple[str, ...]:
    """Every battery-typed device, in tree order."""
    return tuple(device_id for device_id in tree.in_tree_order() if tree.device_type(device_id) == _BESS_TYPE)


def _expected_key(tree: CaptureTree, battery_id: str) -> str:
    """The key rule for a capture's lone battery, where no other battery can hold a key first."""
    serial = (tree.value(battery_id, _SERIAL) or "").strip()
    return serial or circuit_fed_batteries(tree).get(battery_id) or battery_id


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_published_battery_is_in_batteries(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)

    assert [record.device_id for record in snapshot.batteries.values()] == list(_batteries(tree))
    assert all(key == record.node_id for key, record in snapshot.batteries.items())


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_battery_is_keyed_by_its_serial(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    batteries = _batteries(tree)
    assert len(batteries) <= 1, "a capture with several batteries needs the several-battery key rule here"

    assert {key: record.device_id for key, record in snapshot.batteries.items()} == {
        _expected_key(tree, battery_id): battery_id for battery_id in batteries
    }


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_lone_battery_is_the_battery_field_for_field(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    batteries = _batteries(tree)

    if not batteries:
        assert snapshot.batteries == {}
        assert snapshot.battery == SpanBatterySnapshot(present=False)
    elif len(batteries) == 1:
        assert len(snapshot.batteries) == 1
        assert snapshot.battery == next(iter(snapshot.batteries.values()))


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_legacy_key_names_the_first_battery_in_tree_order(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    batteries = _batteries(tree)

    if not batteries:
        assert snapshot.legacy_battery_key is None
        return
    assert snapshot.legacy_battery_key is not None
    assert snapshot.batteries[snapshot.legacy_battery_key].device_id == batteries[0]


def test_the_captures_hold_a_battery_keyed_by_its_serial_and_one_without_a_battery() -> None:
    """Non-vacuity: the key rule's first branch and the absent record are both exercised."""
    trees = [capture_tree(stem) for stem in CAPTURES]

    assert any((tree.value(battery_id, _SERIAL) or "").strip() for tree in trees for battery_id in _batteries(tree))
    assert any(not _batteries(tree) for tree in trees)

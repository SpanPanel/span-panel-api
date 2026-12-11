"""Each battery and inverter carries the unit count of the one connection naming it, over every reference capture.

A circuit names a device through its `connection/feeds-device-id`, a lugs
device through its `connection/fed-by-device-id`. Where exactly
one does, the record carries that connection's `connection/count`, `None`
where it publishes none; where several do or none does, `None`. Each
expectation is read from the capture being replayed.
"""

from __future__ import annotations

import pytest

from reference_payloads.captures import CAPTURES, CaptureTree, capture_snapshot, capture_tree, named_by_connection

_BESS_TYPE = "energy.ebus.device.bess"
_PV_TYPE = "energy.ebus.device.pv"
_COUNT = "connection/count"


def _naming(tree: CaptureTree, device_id: str) -> list[str]:
    """The circuits and lugs devices whose connection names `device_id`."""
    return [owner for owner in tree.devices if named_by_connection(tree, owner) == device_id]


def _expected(tree: CaptureTree, device_id: str) -> int | None:
    owners = _naming(tree, device_id)
    if len(owners) != 1:
        return None
    (owner,) = owners
    published = tree.number(owner, _COUNT)
    return None if published is None else int(published)


def _counted_devices(tree: CaptureTree) -> list[str]:
    return [device_id for device_id in tree.devices if tree.device_type(device_id) in (_BESS_TYPE, _PV_TYPE)]


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_unit_count_is_its_single_referencing_connections_count(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    records = {
        **{record.device_id: record.unit_count for record in snapshot.batteries.values()},
        **{record.device_id: record.unit_count for record in snapshot.pv_inverters.values()},
    }
    devices = _counted_devices(tree)

    assert records.keys() == set(devices)
    for device_id in devices:
        assert records[device_id] == _expected(tree, device_id), device_id


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_lone_inverter_carries_its_unit_count_on_pv(stem: str) -> None:
    snapshot = capture_snapshot(stem)

    if len(snapshot.pv_inverters) == 1:
        (inverter,) = snapshot.pv_inverters.values()
        assert snapshot.pv.unit_count == inverter.unit_count
    elif snapshot.pv_inverters:
        assert snapshot.pv.unit_count is None


def test_the_captures_value_a_unit_count() -> None:
    """Non-vacuity: a count valued, one declared and unvalued, and a device no connection names are all seen."""
    valued = declared_unvalued = unnamed = False
    for stem in CAPTURES:
        tree = capture_tree(stem)
        for device_id in _counted_devices(tree):
            owners = _naming(tree, device_id)
            if not owners:
                unnamed = True
            elif len(owners) == 1:
                (owner,) = owners
                if tree.number(owner, _COUNT) is not None:
                    valued = True
                elif tree.declares(owner, _COUNT):
                    declared_unvalued = True

    assert (valued, declared_unvalued, unnamed) == (True, True, True)

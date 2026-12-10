"""Each battery and inverter carries the unit count of the one connection naming it, over every reference capture.

A circuit names a device through its `connection/feeds-device-id`, a lugs
device through either that or its `connection/fed-by-device-id`. Where exactly
one does, the record carries that connection's `connection/count` and whether
it declares one; where several do, no count and `False`; where none does,
`None` for both. Each expectation is read from the capture being replayed.
"""

from __future__ import annotations

import pytest

from reference_payloads.captures import CAPTURES, CaptureTree, capture_snapshot, capture_tree

_CIRCUIT_TYPE = "energy.ebus.device.circuit"
_LUGS_TYPE = "energy.ebus.device.lugs"
_BESS_TYPE = "energy.ebus.device.bess"
_PV_TYPE = "energy.ebus.device.pv"
_REFERENCES = ("connection/feeds-device-id", "connection/fed-by-device-id")
_COUNT = "connection/count"


def _naming(tree: CaptureTree, device_id: str) -> list[str]:
    """The circuits and lugs devices whose connection names `device_id`."""
    return [
        owner
        for owner in tree.devices
        if tree.device_type(owner) in (_CIRCUIT_TYPE, _LUGS_TYPE)
        and any(tree.value(owner, reference) == device_id for reference in _REFERENCES)
    ]


def _expected(tree: CaptureTree, device_id: str) -> tuple[int | None, bool | None]:
    owners = _naming(tree, device_id)
    if not owners:
        return None, None
    if len(owners) > 1:
        return None, False
    (owner,) = owners
    published = tree.number(owner, _COUNT)
    return (None if published is None else int(published)), tree.declares(owner, _COUNT)


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_unit_count_is_its_single_referencing_connections_count(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    records = {
        **{record.device_id: (record.unit_count, record.unit_count_declared) for record in snapshot.batteries.values()},
        **{record.device_id: (record.unit_count, record.unit_count_declared) for record in snapshot.pv_inverters.values()},
    }
    devices = [device_id for device_id in tree.devices if tree.device_type(device_id) in (_BESS_TYPE, _PV_TYPE)]

    assert sorted(records) == sorted(devices)
    for device_id in devices:
        assert records[device_id] == _expected(tree, device_id), device_id


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_lone_inverter_carries_its_unit_count_on_pv(stem: str) -> None:
    snapshot = capture_snapshot(stem)

    if len(snapshot.pv_inverters) == 1:
        (inverter,) = snapshot.pv_inverters.values()
        assert (snapshot.pv.unit_count, snapshot.pv.unit_count_declared) == (
            inverter.unit_count,
            inverter.unit_count_declared,
        )
    elif snapshot.pv_inverters:
        assert (snapshot.pv.unit_count, snapshot.pv.unit_count_declared) == (None, None)


def test_the_captures_value_a_unit_count() -> None:
    """Non-vacuity: a count valued, one declared and unvalued, and a device no connection names are all seen."""
    seen: set[tuple[int | None, bool | None]] = set()
    for stem in CAPTURES:
        snapshot = capture_snapshot(stem)
        for record in (*snapshot.batteries.values(), *snapshot.pv_inverters.values()):
            seen.add((record.unit_count, record.unit_count_declared))

    assert any(count is not None for count, _declared in seen)
    assert (None, True) in seen
    assert (None, None) in seen

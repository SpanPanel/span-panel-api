"""The battery shapes no capture holds: several batteries, a shared or missing serial, a battery named twice.

The specification allows a multi-unit battery as several distinguished
devices, as one device named by several connection points, or as one device
with a `connection/count`. The captures hold only the last, so the first two
are built here from a capture that has a battery (`with_second_battery`,
`with_second_reference`), chosen by what its tree declares and named nowhere.
"""

from __future__ import annotations

import dataclasses
import json
import math

import pytest

from reference_payloads.captures import (
    CAPTURES,
    CaptureTree,
    MutableTree,
    capture_snapshot,
    capture_tree,
    circuit_fed_batteries,
    snapshot_of,
    tree_of,
    with_second_battery,
    with_second_reference,
)
from reference_payloads.schema_one import devices_from_tree
from span_panel_api.models import ExtensionSubject, SpanBatterySnapshot
from span_panel_api_schema_1.devices import battery_keys
from span_panel_api_schema_1.snapshot import _battery_for

_BESS_TYPE = "energy.ebus.device.bess"
_SERIAL = "info/serial-number"
_COUNT = "connection/count"
_REFERENCES = ("connection/feeds-device-id", "connection/fed-by-device-id")
_SECOND = "zz-second-battery"
"""A device id after any capture's battery id, so the battery a capture publishes keeps the lower id."""
_EARLIER = "00-earlier-battery"
"""A device id before any capture's battery id."""


def _battery(tree: CaptureTree) -> str | None:
    found = [device_id for device_id in tree.devices if tree.device_type(device_id) == _BESS_TYPE]
    assert len(found) <= 1, "the shapes here start from a capture with one battery"
    return found[0] if found else None


def _first_stem(*, circuit_fed: bool = False, counted: bool = False) -> tuple[str, str]:
    """The first capture, and its battery, whose battery is fed by a circuit or named by a connection valuing a count."""
    for stem in CAPTURES:
        tree = capture_tree(stem)
        battery = _battery(tree)
        if battery is None:
            continue
        if circuit_fed and battery not in circuit_fed_batteries(tree):
            continue
        if counted and not any(
            tree.value(owner, _COUNT) is not None
            for owner in tree.devices
            if any(tree.value(owner, reference) == battery for reference in _REFERENCES)
        ):
            continue
        return stem, battery
    raise AssertionError("no capture holds the battery shape this test starts from")


def _serial(stem: str, battery: str) -> str:
    serial = (capture_tree(stem).value(battery, _SERIAL) or "").strip()
    assert serial, "precondition: the capture's battery publishes a serial"
    return serial


def _two_batteries() -> tuple[MutableTree, str]:
    """A capture's tree with a second battery, and the capture's own battery."""
    stem, battery = _first_stem()
    return with_second_battery(tree_of(stem), device_id=_SECOND, serial="SYNTHETIC-SERIAL-2"), battery


def test_two_batteries_are_both_kept_and_keyed_by_serial() -> None:
    stem, battery = _first_stem()
    snapshot = snapshot_of(with_second_battery(tree_of(stem), device_id=_SECOND, serial="SYNTHETIC-SERIAL-2"))

    assert {key: record.device_id for key, record in snapshot.batteries.items()} == {
        _serial(stem, battery): battery,
        "SYNTHETIC-SERIAL-2": _SECOND,
    }
    assert all(record.node_id == key for key, record in snapshot.batteries.items())
    assert all(record.present is True for record in snapshot.batteries.values())


def test_the_legacy_key_stays_on_the_first_battery_when_a_second_appears() -> None:
    """The second battery sorts first by device id and by key, and is still not the legacy one."""
    stem, battery = _first_stem()
    before = capture_snapshot(stem)
    after = snapshot_of(with_second_battery(tree_of(stem), device_id=_EARLIER, serial="0000-SYNTHETIC"))

    assert before.legacy_battery_key == _serial(stem, battery)
    assert after.legacy_battery_key == before.legacy_battery_key
    assert after.batteries[after.legacy_battery_key].device_id == battery
    assert after.batteries[after.legacy_battery_key] == before.batteries[before.legacy_battery_key]


def test_a_shared_serial_keeps_the_lower_device_id_on_the_serial() -> None:
    stem, battery = _first_stem()
    serial = _serial(stem, battery)

    later = snapshot_of(with_second_battery(tree_of(stem), device_id=_SECOND, serial=serial))
    assert {key: record.device_id for key, record in later.batteries.items()} == {serial: battery, _SECOND: _SECOND}
    assert later.legacy_battery_key == serial

    # Order-independent: the lower device id takes the serial whichever battery it is.
    earlier = snapshot_of(with_second_battery(tree_of(stem), device_id=_EARLIER, serial=f" {serial} "))
    assert {key: record.device_id for key, record in earlier.batteries.items()} == {serial: _EARLIER, battery: battery}
    assert earlier.legacy_battery_key == battery


def test_a_battery_without_a_serial_is_keyed_by_its_feeding_circuit_else_its_device_id() -> None:
    stem, battery = _first_stem(circuit_fed=True)
    circuit = circuit_fed_batteries(capture_tree(stem))[battery]
    for unpublished in (None, "", "   "):
        tree = tree_of(stem)
        if unpublished is None:
            del tree[battery][_SERIAL]
        else:
            tree[battery][_SERIAL] = unpublished
        snapshot = snapshot_of(with_second_battery(tree, device_id=_SECOND, serial=unpublished))

        assert {key: record.device_id for key, record in snapshot.batteries.items()} == {
            circuit: battery,
            _SECOND: _SECOND,
        }, repr(unpublished)
        assert snapshot.legacy_battery_key == circuit
        # The serial field stays as published; only the key looks past a blank one.
        assert snapshot.batteries[circuit].serial_number == (unpublished or None)


def _set(tree: MutableTree, device_id: str, **values: str | None) -> None:
    for name, value in values.items():
        topic = {"nameplate": "info/nameplate-capacity", "soe": "soc/soe", "soc": "soc/soc", "model": "info/model"}[name]
        if value is None:
            tree[device_id].pop(topic, None)
        else:
            tree[device_id][topic] = value


def test_the_aggregate_follows_the_pv_rules() -> None:
    tree, battery = _two_batteries()
    _set(tree, battery, nameplate="13.5")
    _set(tree, _SECOND, nameplate="27.0")
    snapshot = snapshot_of(tree)
    first, second = snapshot.batteries.values()

    assert snapshot.battery.vendor_name == first.vendor_name == second.vendor_name
    assert snapshot.battery.vendor_name is not None
    assert snapshot.battery.model == first.model
    assert snapshot.battery.nameplate_capacity_kwh == 40.5
    assert snapshot.battery.present is True
    # The copy is named by no connection, so its link is unreported: never up.
    assert second.connected is None
    assert snapshot.battery.connected is (False if first.connected is False else None)

    _set(tree, _SECOND, model="Another Model", nameplate=None)
    differing = snapshot_of(tree)
    assert differing.battery.model is None
    assert differing.battery.vendor_name == first.vendor_name
    assert differing.battery.nameplate_capacity_kwh is None


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        ((True, True), True),
        ((True, False), False),
        ((None, False), False),
        ((True, None), None),
        ((None, None), None),
    ],
)
def test_the_aggregate_link_is_a_three_valued_and(links: tuple[bool | None, ...], expected: bool | None) -> None:
    stem, _battery_id = _first_stem()
    lone = capture_snapshot(stem).battery
    records = [dataclasses.replace(lone, connected=link, node_id=f"k{index}") for index, link in enumerate(links)]

    assert _battery_for(records).connected is expected
    assert _battery_for(records[::-1]).connected is expected


def test_the_aggregate_state_of_charge_is_energy_weighted() -> None:
    tree, battery = _two_batteries()
    _set(tree, battery, soe="5", nameplate="10", soc="50")
    _set(tree, _SECOND, soe="15", nameplate="20", soc="75")
    snapshot = snapshot_of(tree)

    assert snapshot.battery.soe_kwh == 20.0
    assert snapshot.battery.nameplate_capacity_kwh == 30.0
    assert snapshot.battery.soe_percentage is not None
    assert math.isclose(snapshot.battery.soe_percentage, 200.0 / 3.0)


def test_the_aggregate_has_no_charge_when_one_battery_publishes_none() -> None:
    tree, battery = _two_batteries()
    _set(tree, battery, soe="5", nameplate="10")
    _set(tree, _SECOND, soe=None, nameplate="20")
    no_energy = snapshot_of(tree).battery
    assert (no_energy.soe_kwh, no_energy.soe_percentage) == (None, None)

    _set(tree, _SECOND, soe="15", nameplate=None)
    no_capacity = snapshot_of(tree).battery
    assert (no_capacity.soe_kwh, no_capacity.soe_percentage, no_capacity.nameplate_capacity_kwh) == (20.0, None, None)

    _set(tree, battery, nameplate="0")
    _set(tree, _SECOND, nameplate="0")
    no_size = snapshot_of(tree).battery
    assert (no_size.soe_kwh, no_size.soe_percentage, no_size.nameplate_capacity_kwh) == (20.0, None, 0.0)


def test_the_aggregate_has_no_power_key_serial_or_unit_count() -> None:
    stem, battery = _first_stem(counted=True)
    snapshot = snapshot_of(with_second_battery(tree_of(stem), device_id=_SECOND, serial="SYNTHETIC-SERIAL-2"))
    first = next(record for record in snapshot.batteries.values() if record.device_id == battery)
    assert first.unit_count is not None, "precondition: the first battery carries a unit count"

    aggregate = snapshot.battery
    assert (
        aggregate.node_id,
        aggregate.device_id,
        aggregate.serial_number,
        aggregate.part_number,
        aggregate.software_version,
        aggregate.power_w,
        aggregate.communication_state,
        aggregate.feed_circuit_id,
        aggregate.unit_count,
        aggregate.unit_count_declared,
    ) == (None,) * 10
    assert aggregate.present is True


def test_two_connections_referencing_one_battery_give_no_unit_count() -> None:
    stem, battery = _first_stem(counted=True)
    assert capture_snapshot(stem).battery.unit_count is not None, "precondition: one connection values a count"

    snapshot = snapshot_of(with_second_reference(tree_of(stem), battery_id=battery))

    assert (snapshot.battery.unit_count, snapshot.battery.unit_count_declared) == (None, False)


_VENDOR_NODE = "acme-pack"


def _with_vendor_reading(tree: MutableTree, device_id: str) -> None:
    description = json.loads(tree[device_id]["$description"])
    description["nodes"][_VENDOR_NODE] = {
        "name": _VENDOR_NODE,
        "type": "energy.ebus.capability.vendor.acme.pack",
        "properties": {"cell-temperature": {"name": "Cell temperature", "datatype": "float", "unit": "°C"}},
    }
    tree[device_id]["$description"] = json.dumps(description)
    tree[device_id][f"{_VENDOR_NODE}/cell-temperature"] = "31.4"


def _battery_subjects(snapshot_tree: MutableTree) -> set[ExtensionSubject]:
    return {row.subject for row in snapshot_of(snapshot_tree).extension_properties if row.subject.kind == "battery"}


def test_several_batteries_take_keyed_extension_subjects() -> None:
    stem, battery = _first_stem()
    tree = tree_of(stem)
    _with_vendor_reading(tree, battery)
    assert _battery_subjects(tree) == {ExtensionSubject(kind="battery")}

    two = with_second_battery(tree, device_id=_SECOND, serial="SYNTHETIC-SERIAL-2")
    assert _battery_subjects(two) == {
        ExtensionSubject(kind="battery", instance_key=_serial(stem, battery)),
        ExtensionSubject(kind="battery", instance_key="SYNTHETIC-SERIAL-2"),
    }


def test_no_battery_keeps_the_absent_record() -> None:
    stem = next(stem for stem in CAPTURES if _battery(capture_tree(stem)) is None)
    snapshot = capture_snapshot(stem)

    assert snapshot.batteries == {}
    assert snapshot.battery == SpanBatterySnapshot(present=False)
    assert snapshot.legacy_battery_key is None


def test_a_second_battery_types_no_circuit() -> None:
    """Circuit typing reads inverters and chargers only, so no circuit's label, and so no power sign, moves."""
    stem, _battery_id = _first_stem()
    tree = tree_of(stem)
    changed = with_second_reference(
        with_second_battery(tree, device_id=_SECOND, serial="SYNTHETIC-SERIAL-2"), battery_id=_SECOND
    )
    before, after = snapshot_of(tree), snapshot_of(changed)

    assert any(record.feed_circuit_id for record in after.batteries.values() if record.device_id == _SECOND)
    assert {circuit_id: circuit.device_type for circuit_id, circuit in after.circuits.items()} == {
        circuit_id: circuit.device_type for circuit_id, circuit in before.circuits.items()
    }
    assert {circuit_id: circuit.instant_power_w for circuit_id, circuit in after.circuits.items()} == {
        circuit_id: circuit.instant_power_w for circuit_id, circuit in before.circuits.items()
    }


# --- the two rules on their own ----------------------------------------------


def test_a_key_never_takes_another_batterys_device_id() -> None:
    """A serial equal to another battery's device id would leave that battery no key of its own."""
    stem, battery = _first_stem()
    tree = with_second_battery(tree_of(stem), device_id=_SECOND, serial=None)
    tree[battery][_SERIAL] = _SECOND
    bess = [device for device in devices_from_tree(tree) if device.device_id in (battery, _SECOND)]

    keys = battery_keys(bess, {})
    assert len(set(keys.values())) == 2
    assert keys == {battery: battery, _SECOND: _SECOND}

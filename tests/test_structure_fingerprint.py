"""`SpanPanelSnapshot.structure_fingerprint`: it moves when the declared tree does, and never otherwise.

A consumer reloads when the fingerprint changes, so a change that is not
structural costs a needless reload and a structural change it misses leaves
stale entities. Each change is checked on every capture it can be built from
(an added battery needs a capture with one to copy), live -- the change
delivered to the adapter that already holds the capture, as a broker would
deliver it -- and against a fresh replay of the changed tree, so that a
fingerprint left over from before the change cannot pass for the new one.

The changed trees are built from each capture by what it declares
(`with_second_battery`, `with_description_edited`, `without_device`) and name no
capture, device id or value.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
import math
from typing import TYPE_CHECKING

import pytest

from reference_payloads.captures import (
    CAPTURES,
    MutableTree,
    capture_adapter,
    capture_snapshot,
    capture_tree,
    snapshot_of,
    tree_of,
    with_description_edited,
    with_second_battery,
    without_device,
)
from reference_payloads.schema_one import deliver, devices_from_tree, replay, send
from span_panel_api.models import SpanPanelSnapshot
from span_panel_api_schema_1 import SchemaOneAdapter, adapter as adapter_module
from span_panel_api_schema_1.fingerprint import structure_fingerprint

if TYPE_CHECKING:
    from ebus_sdk.homie import DiscoveredDevice

_CIRCUIT_TYPE = "energy.ebus.device.circuit"
_BESS_TYPE = "energy.ebus.device.bess"
_SECOND = "zz-second-battery"
"""A device id after any capture's battery id."""
_ADDED_PROPERTY = "synthetic-added"
"""A property id no capture declares."""
_UNDESCRIBED_CHILD = "zz-undescribed-child"
"""A device id no capture declares, named as a child by a parent and never described."""

_WITH_BATTERY = tuple(
    stem
    for stem in CAPTURES
    if any(capture_tree(stem).device_type(device_id) == _BESS_TYPE for device_id in capture_tree(stem).devices)
)


def _fingerprint(adapter: SchemaOneAdapter) -> str | None:
    return adapter.build_snapshot().structure_fingerprint


def _root(stem: str) -> str:
    return capture_tree(stem).root_id


def _circuits_in_tree_order(stem: str) -> tuple[str, ...]:
    tree = capture_tree(stem)
    circuits = tuple(device_id for device_id in tree.in_tree_order() if tree.device_type(device_id) == _CIRCUIT_TYPE)
    assert circuits, "precondition: the capture holds a circuit"
    return circuits


def _later_version(description: dict[str, object]) -> None:
    version = description["version"]
    assert isinstance(version, int), "precondition: the description's version is the integer the panel stamps"
    description["version"] = version + 1


def _renamed(description: dict[str, object]) -> None:
    description["name"] = f"{description['name']} (renamed)"


def _declared_children(description: dict[str, object]) -> list[object]:
    children = description["children"]
    assert isinstance(children, list) and len(set(children)) > 1, "precondition: the description declares two children"
    return list(children)


def _children_reversed(description: dict[str, object]) -> None:
    description["children"] = list(reversed(_declared_children(description)))


def _first_child_dropped(description: dict[str, object]) -> None:
    description["children"] = _declared_children(description)[1:]


def _child_added(description: dict[str, object]) -> None:
    children = _declared_children(description)
    assert _UNDESCRIBED_CHILD not in children
    description["children"] = [*children, _UNDESCRIBED_CHILD]


def _non_id_child_added(description: dict[str, object]) -> None:
    description["children"] = [*_declared_children(description), 0]


def _gains_a_property(description: dict[str, object]) -> None:
    nodes = description["nodes"]
    assert isinstance(nodes, dict) and nodes, "precondition: the description declares a node"
    node = next(iter(nodes.values()))
    assert isinstance(node, dict)
    properties = node["properties"]
    assert isinstance(properties, dict) and _ADDED_PROPERTY not in properties
    properties[_ADDED_PROPERTY] = {"name": "Added", "datatype": "string"}


def _changed_reading(value: str) -> str | None:
    """A different reading of the same kind, or None for a value that is not a number."""
    try:
        return str(int(value) + 1)
    except ValueError:
        pass
    try:
        number = float(value)
    except ValueError:
        return None
    return str(number + 1) if math.isfinite(number) else None


def _readings_changed(tree: MutableTree) -> MutableTree:
    """The tree with every numeric value moved, as the panel's readings move between messages."""
    return {
        device_id: {
            topic: changed
            for topic, value in topics.items()
            if not topic.startswith("$") and (changed := _changed_reading(value)) is not None
        }
        for device_id, topics in tree.items()
    }


class _Spy:
    """Counts the adapter's digests of the tree, passing each through."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        self._digest = structure_fingerprint
        monkeypatch.setattr(adapter_module, "structure_fingerprint", self)

    def __call__(self, devices: Iterable[DiscoveredDevice]) -> str:
        self.calls += 1
        return self._digest(devices)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_same_tree_replayed_gives_the_same_fingerprint(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    assert isinstance(before, str) and before

    # A reconnect: the broker replays the whole retained tree to the adapter that holds it.
    deliver(adapter, tree_of(stem), _root(stem))

    assert _fingerprint(adapter) == before


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_rebuilt_adapter_gives_the_same_fingerprint(stem: str) -> None:
    # The tree arrives in the opposite order the second time; the root comes first either way.
    tree = tree_of(stem)
    reversed_tree = dict(reversed(list(tree.items())))

    rebuilt = replay(reversed_tree, _root(stem))

    assert list(reversed_tree) != list(tree)
    assert _fingerprint(rebuilt) == capture_snapshot(stem).structure_fingerprint


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_order_devices_are_digested_in_leaves_the_fingerprint_alone(stem: str) -> None:
    # The adapter hands over its tree in discovery order, which follows each
    # description's `children`; the digest must not depend on it.
    devices = devices_from_tree(tree_of(stem))

    assert structure_fingerprint(reversed(devices)) == structure_fingerprint(devices)
    assert structure_fingerprint(devices) == capture_snapshot(stem).structure_fingerprint


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_republished_version_leaves_the_fingerprint_alone(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    republished = tree_of(stem)
    for device_id in capture_tree(stem).devices:
        republished = with_description_edited(republished, device_id, _later_version)

    deliver(adapter, republished, _root(stem))

    assert _fingerprint(adapter) == before
    assert snapshot_of(republished).structure_fingerprint == before


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_renamed_device_leaves_the_fingerprint_alone(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    renamed = with_description_edited(tree_of(stem), _circuits_in_tree_order(stem)[0], _renamed)

    deliver(adapter, renamed, _root(stem))

    assert _fingerprint(adapter) == before
    assert snapshot_of(renamed).structure_fingerprint == before


@pytest.mark.parametrize("stem", CAPTURES)
def test_reordered_children_leave_the_fingerprint_alone(stem: str) -> None:
    # Homie's `children` lists child device ids in an order that carries no
    # meaning, so a panel that republishes them in another order declares the
    # same tree.
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    reordered = with_description_edited(tree_of(stem), _root(stem), _children_reversed)

    deliver(adapter, reordered, _root(stem))

    assert _fingerprint(adapter) == before
    assert snapshot_of(reordered).structure_fingerprint == before


@pytest.mark.parametrize("edit", [_first_child_dropped, _child_added], ids=["dropped", "added"])
@pytest.mark.parametrize("stem", CAPTURES)
def test_a_changed_children_list_changes_the_fingerprint(stem: str, edit: Callable[[dict[str, object]], None]) -> None:
    # Only the root's list changes: the same devices are digested either way,
    # so what moves the digest is the list's membership alone.
    tree = tree_of(stem)
    changed = with_description_edited(tree, _root(stem), edit)

    assert structure_fingerprint(devices_from_tree(changed)) != structure_fingerprint(devices_from_tree(tree))


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_children_list_holding_a_non_id_is_digested_as_published(stem: str) -> None:
    # A list that is not all device ids is not read as a set: it is digested
    # in the order the panel published it.
    malformed = with_description_edited(tree_of(stem), _root(stem), _non_id_child_added)
    reordered = with_description_edited(malformed, _root(stem), _children_reversed)

    assert structure_fingerprint(devices_from_tree(reordered)) != structure_fingerprint(devices_from_tree(malformed))


@pytest.mark.parametrize("stem", _WITH_BATTERY)
def test_an_added_device_changes_the_fingerprint(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    added = with_second_battery(tree_of(stem), device_id=_SECOND, serial="SYNTHETIC-SERIAL-2")

    deliver(adapter, added, _root(stem))

    after = _fingerprint(adapter)
    assert after is not None and after != before
    assert snapshot_of(added).structure_fingerprint == after


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_removed_device_changes_the_fingerprint(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    removed_id = _circuits_in_tree_order(stem)[-1]
    removed = without_device(tree_of(stem), removed_id)

    deliver(adapter, removed, _root(stem))
    # Homie's removal: the device's retained `$state` is cleared.
    send(adapter, removed_id, "$state", "")

    after = _fingerprint(adapter)
    assert after is not None and after != before
    assert snapshot_of(removed).structure_fingerprint == after


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_declaration_gaining_a_property_changes_the_fingerprint(stem: str) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    gained = with_description_edited(tree_of(stem), _circuits_in_tree_order(stem)[0], _gains_a_property)

    deliver(adapter, gained, _root(stem))

    after = _fingerprint(adapter)
    assert after is not None and after != before
    assert snapshot_of(gained).structure_fingerprint == after


@pytest.mark.parametrize("stem", CAPTURES)
def test_no_snapshot_carries_a_partial_tree_fingerprint(stem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    whole = capture_snapshot(stem).structure_fingerprint
    spy = _Spy(monkeypatch)
    tree = tree_of(stem)
    pending = _circuits_in_tree_order(stem)[0]

    # Declared by its parent, its values arrived, its own description not yet.
    adapter = replay(tree, _root(stem), withhold_description_of=pending)

    assert not adapter.is_ready()
    with pytest.raises(RuntimeError, match="not ready"):
        adapter.build_snapshot()
    assert spy.calls == 0

    send(adapter, pending, "$description", tree[pending]["$description"])
    send(adapter, pending, "$state", tree[pending].get("$state", "ready"))

    assert _fingerprint(adapter) == whole
    assert spy.calls == 1


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_fingerprint_is_computed_once_per_change(stem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = capture_adapter(stem)
    spy = _Spy(monkeypatch)

    first = _fingerprint(adapter)
    second = _fingerprint(adapter)

    assert spy.calls == 1
    assert second == first

    # A tree event digests the tree again, once, however many snapshots follow.
    send(adapter, _root(stem), "$description", tree_of(stem)[_root(stem)]["$description"])
    third = _fingerprint(adapter)
    fourth = _fingerprint(adapter)

    assert spy.calls == 2
    assert third == fourth == first


@pytest.mark.parametrize("stem", CAPTURES)
def test_changed_readings_leave_the_fingerprint_alone(stem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = capture_adapter(stem)
    before = _fingerprint(adapter)
    spy = _Spy(monkeypatch)
    changed = _readings_changed(tree_of(stem))
    assert any(changed.values()), "precondition: the capture publishes a numeric reading"

    for device_id, topics in changed.items():
        for topic, value in topics.items():
            send(adapter, device_id, topic, value)

    assert _fingerprint(adapter) == before
    assert spy.calls == 0


def test_the_empty_snapshot_has_no_fingerprint() -> None:
    # Only the fields every snapshot must have: what a producer that fills no fingerprint gives.
    snapshot = SpanPanelSnapshot(
        serial_number="synthetic-serial",
        firmware_version="0.0.0",
        main_relay_state="CLOSED",
        instant_grid_power_w=None,
        feedthrough_power_w=None,
        main_meter_energy_consumed_wh=None,
        main_meter_energy_produced_wh=None,
        feedthrough_energy_consumed_wh=None,
        feedthrough_energy_produced_wh=None,
        dsm_state="DSM_ON_GRID",
        current_run_config="PANEL_ON_GRID",
        door_state="CLOSED",
        proximity_proven=None,
        uptime_s=None,
        eth0_link=False,
        wlan_link=False,
        wwan_link=False,
        panel_size=0,
    )

    assert snapshot.structure_fingerprint is None

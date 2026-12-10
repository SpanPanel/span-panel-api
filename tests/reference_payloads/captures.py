"""The reference captures, and the replay that turns each into a snapshot.

`tests/fixtures/captures/` holds masked captures of real panels on firmware
`spanos3/r202633` to `spanos3/r202645`, vendored byte for byte from an upstream
tag and pinned by SHA-256 (see that directory's README). Unlike the payloads
`schema_one` reads, they are not package data: no emitter release produces
them, so there is nothing to regenerate them from, and the pin is what keeps the
copies honest.

A capture is in the emitter's `tree-v1` form: each device's parsed
`$description`, and its retained values split into `properties` and
`numeric_properties`. Both halves are the wire strings the panel published, in
its own literal form, so `CaptureTree.retained` merges them back into the
`RetainedTopicTree` a broker holds and `replay` feeds that to the adapter like
any other tree. Nothing here interprets a value.

Tests over the captures are properties: they iterate `CAPTURES`, select what to
check by what each tree declares (the selectors below), and read the values they
expect from the same `CaptureTree` they replay. No capture name, device id or
value belongs in a test.

`with_second_battery`, `with_second_reference`, `with_description_edited` and
`without_device` build, from a capture's tree, shapes no capture holds;
`snapshot_of` replays the result. The tests that use
them are kept apart from the capture properties, in files of their own.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import time
from types import MappingProxyType
from typing import Final

from span_panel_api.models import SpanPanelSnapshot
from span_panel_api_schema_1 import SchemaOneAdapter

from .schema_one import RetainedTopicTree, replay

CAPTURES_DIR: Final = Path(__file__).resolve().parent.parent / "fixtures" / "captures"
"""Where the vendored captures, their `SHA256SUMS` and their provenance live."""

_SUFFIX: Final = "-tree-v1.json"

CAPTURES: Final[tuple[str, ...]] = tuple(
    sorted(path.name.removesuffix(_SUFFIX) for path in CAPTURES_DIR.glob(f"*{_SUFFIX}"))
)
"""Every capture's stem, sorted: the parametrize list of each property."""

_TYPE_PANEL: Final = "energy.ebus.device.distribution-enclosure"
_TYPE_CIRCUIT: Final = "energy.ebus.device.circuit"
_TYPE_BESS: Final = "energy.ebus.device.bess"
_TYPE_PV: Final = "energy.ebus.device.pv"
_TYPE_LUGS: Final = "energy.ebus.device.lugs"

_SPACES: Final = "info/spaces"
_FEEDS_DEVICE_ID: Final = "connection/feeds-device-id"
_FED_BY_DEVICE_ID: Final = "connection/fed-by-device-id"
_METER_SHARED_WITH: Final = "meter/shared-with-device-ids"


@dataclass(frozen=True)
class CapturedDevice:
    """One device of a capture: what its description declares and what it retained.

    `declared` holds every `node/property` the description declares, valued or
    not; `values` holds the retained values, keyed the same way. A property in
    `declared` and absent from `values` was declared and never published.
    """

    device_id: str
    device_type: str
    description: str
    declared: frozenset[str]
    values: Mapping[str, str]


@dataclass(frozen=True)
class CaptureTree:
    """A parsed capture: its devices in the capture's order, and its panel."""

    devices: Mapping[str, CapturedDevice]
    root_id: str

    def device_type(self, device_id: str) -> str:
        return self.devices[device_id].device_type

    def circuits(self) -> tuple[str, ...]:
        """Every circuit-typed device, hosted in a breaker space or not."""
        return tuple(device_id for device_id, device in self.devices.items() if device.device_type == _TYPE_CIRCUIT)

    def declares(self, device_id: str, topic: str) -> bool:
        """Whether the device's description declares `node/property`."""
        return topic in self.devices[device_id].declared

    def value(self, device_id: str, topic: str) -> str | None:
        """The retained `node/property` value as the wire carries it, or None if unpublished."""
        return self.devices[device_id].values.get(topic)

    def number(self, device_id: str, topic: str) -> float | None:
        """The retained value read as a number, or None if unpublished."""
        value = self.value(device_id, topic)
        return None if value is None else float(value)

    def in_tree_order(self) -> tuple[str, ...]:
        """Every device the panel reaches, breadth-first by each description's declared `children`.

        The order the adapter discovers the tree in, and so the order its roles
        keep their devices in.
        """
        order: list[str] = []
        queue = [self.root_id]
        while queue:
            device_id = queue.pop(0)
            if device_id in order or device_id not in self.devices:
                continue
            order.append(device_id)
            queue.extend(_declared_children(self.devices[device_id].description))
        return tuple(order)

    def retained(self, *, drop_values_of: str | None = None) -> RetainedTopicTree:
        """The tree as a broker retains it, optionally withholding one device's values.

        A withheld device keeps its description, so it is declared and unvalued:
        what the adapter sees between a device describing itself and its values
        arriving.
        """
        if drop_values_of is not None and drop_values_of not in self.devices:
            raise KeyError(f"no device {drop_values_of!r} to withhold")
        return {
            device_id: {
                "$description": device.description,
                **({} if device_id == drop_values_of else device.values),
            }
            for device_id, device in self.devices.items()
        }


def capture_path(stem: str) -> Path:
    return CAPTURES_DIR / f"{stem}{_SUFFIX}"


_TREES: Final[dict[str, CaptureTree]] = {}


def capture_tree(stem: str) -> CaptureTree:
    """Parse one capture. Cached and read-only, so every test reads the same tree."""
    if stem not in _TREES:
        _TREES[stem] = _parse(capture_path(stem))
    return _TREES[stem]


def _parse(path: Path) -> CaptureTree:
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    return capture_tree_from_document(_json_object(raw, path.name), path.name)


def capture_tree_from_document(document: Mapping[str, object], where: str) -> CaptureTree:
    """Parse a `tree-v1` document already read from JSON; `where` names it in errors."""
    devices = {
        device_id: _device(device_id, body, f"{where}: {device_id}")
        for device_id, body in _json_object(document["devices"], f"{where}: devices").items()
    }
    roots = [device_id for device_id, device in devices.items() if device.device_type == _TYPE_PANEL]
    if len(roots) != 1:
        raise ValueError(f"{where} holds {len(roots)} panels, not one")
    return CaptureTree(devices=MappingProxyType(devices), root_id=roots[0])


def capture_adapter(
    stem: str, *, drop_values_of: str | None = None, clock: Callable[[], float] = time.monotonic
) -> SchemaOneAdapter:
    """A fresh adapter that has received the whole capture, the way a broker replays it.

    `clock` is the adapter's monotonic source, as `replay` takes it.
    """
    tree = capture_tree(stem)
    return replay(tree.retained(drop_values_of=drop_values_of), tree.root_id, clock=clock)


def capture_snapshot(stem: str, *, drop_values_of: str | None = None) -> SpanPanelSnapshot:
    """The snapshot the adapter builds from the replayed capture."""
    return capture_adapter(stem, drop_values_of=drop_values_of).build_snapshot()


type MutableTree = dict[str, dict[str, str]]
"""A retained tree a test may change: device id -> topic -> payload, as `CaptureTree.retained` gives it."""

_SERIAL_NUMBER: Final = "info/serial-number"


def tree_of(stem: str) -> MutableTree:
    """A copy of one capture's retained tree for a test to change; the cached capture is untouched."""
    return {device_id: dict(topics) for device_id, topics in capture_tree(stem).retained().items()}


def snapshot_of(tree: MutableTree) -> SpanPanelSnapshot:
    """The snapshot the adapter builds from a retained tree, its panel found by declared type."""
    return replay(tree, _root_of(tree)).build_snapshot()


def with_second_battery(tree: MutableTree, *, device_id: str, serial: str | None) -> MutableTree:
    """The tree with the first battery copied under `device_id`: the "N distinguished devices" shape.

    The copy publishes `serial` as its `info/serial-number`, or leaves the
    declared serial unpublished when `serial` is None. No connection names it,
    and it claims none of the first battery's children, so it is a second
    battery with no feed and no MID of its own. Its parent declares it after
    every child it already declared, so the first battery stays first in tree
    order.
    """
    if device_id in tree:
        raise ValueError(f"{device_id!r} is already in the tree")
    first = next((source for source in tree if _type_of(tree, source) == _TYPE_BESS), None)
    if first is None:
        raise ValueError("the tree has no battery to copy")
    description = _description_of(tree, first)
    description["children"] = []
    parent = description.get("parent")
    if not isinstance(parent, str) or parent not in tree:
        raise ValueError(f"battery {first!r} names no parent in the tree")
    parent_description = _description_of(tree, parent)
    parent_description["children"] = [*_children_of(parent_description), device_id]
    copy = {topic: value for topic, value in tree[first].items() if topic != _SERIAL_NUMBER}
    copy["$description"] = json.dumps(description)
    if serial is not None:
        copy[_SERIAL_NUMBER] = serial
    changed = {source: dict(topics) for source, topics in tree.items()}
    changed[parent]["$description"] = json.dumps(parent_description)
    changed[device_id] = copy
    return changed


def with_second_reference(tree: MutableTree, *, battery_id: str) -> MutableTree:
    """The tree with one more circuit naming `battery_id`: the "N connection points" shape.

    The first circuit, in the tree's order, that declares `connection/feeds-device-id`
    and publishes none now publishes `battery_id` there.
    """
    if battery_id not in tree:
        raise ValueError(f"no device {battery_id!r} to reference")
    circuit = next(
        (
            device_id
            for device_id in tree
            if _type_of(tree, device_id) == _TYPE_CIRCUIT
            and _FEEDS_DEVICE_ID in _declared_of(tree, device_id)
            and not tree[device_id].get(_FEEDS_DEVICE_ID)
        ),
        None,
    )
    if circuit is None:
        raise ValueError("no circuit declares an unvalued connection/feeds-device-id")
    changed = {device_id: dict(topics) for device_id, topics in tree.items()}
    changed[circuit][_FEEDS_DEVICE_ID] = battery_id
    return changed


def with_description_edited(tree: MutableTree, device_id: str, edit: Callable[[dict[str, object]], None]) -> MutableTree:
    """The tree with one device's `$description` as `edit` changes it: a description the panel republished.

    `edit` changes the parsed description in place. Every other topic, the
    device's values included, is kept as it was.
    """
    description = _description_of(tree, device_id)
    edit(description)
    changed = {source: dict(topics) for source, topics in tree.items()}
    changed[device_id]["$description"] = json.dumps(description)
    return changed


def without_device(tree: MutableTree, device_id: str) -> MutableTree:
    """The tree with one childless device gone and its parent no longer declaring it: a device the panel removed."""
    if _children_of(_description_of(tree, device_id)):
        raise ValueError(f"{device_id!r} declares children; remove them first")
    parent = _description_of(tree, device_id).get("parent")
    if not isinstance(parent, str) or parent not in tree:
        raise ValueError(f"{device_id!r} names no parent in the tree")
    changed = with_description_edited(
        tree,
        parent,
        lambda description: description.update(
            children=[child for child in _children_of(description) if child != device_id]
        ),
    )
    del changed[device_id]
    return changed


def _description_of(tree: MutableTree, device_id: str) -> dict[str, object]:
    return _json_object(json.loads(tree[device_id]["$description"]), f"{device_id}: description")


def _type_of(tree: MutableTree, device_id: str) -> object:
    return _description_of(tree, device_id).get("type")


def _declared_of(tree: MutableTree, device_id: str) -> frozenset[str]:
    nodes = _json_object(_description_of(tree, device_id).get("nodes", {}), f"{device_id}: nodes")
    return frozenset(
        f"{node_id}/{property_id}"
        for node_id, node in nodes.items()
        for property_id in _json_object(_json_object(node, f"{device_id}: {node_id}").get("properties", {}), node_id)
    )


def _root_of(tree: MutableTree) -> str:
    roots = [device_id for device_id in tree if _type_of(tree, device_id) == _TYPE_PANEL]
    if len(roots) != 1:
        raise ValueError(f"the tree holds {len(roots)} panels, not one")
    return roots[0]


def _declared_children(description: str) -> tuple[str, ...]:
    """The device ids a `$description`, as published, declares as its children, in declared order."""
    return _children_of(_json_object(json.loads(description), "description"))


def _children_of(description: Mapping[str, object]) -> tuple[str, ...]:
    children = description.get("children")
    if not isinstance(children, list):
        return ()
    return tuple(child for child in children if isinstance(child, str))


def hosted_circuits(tree: CaptureTree) -> tuple[str, ...]:
    """Circuits whose description declares the breaker spaces they occupy."""
    return tuple(circuit_id for circuit_id in tree.circuits() if tree.declares(circuit_id, _SPACES))


def space_less_meters(tree: CaptureTree) -> tuple[str, ...]:
    """Circuit-typed devices whose description declares no breaker space."""
    return tuple(circuit_id for circuit_id in tree.circuits() if not tree.declares(circuit_id, _SPACES))


def circuit_fed_batteries(tree: CaptureTree) -> Mapping[str, str]:
    """Battery id -> the circuit whose `connection/feeds-device-id` names it.

    A battery named by two circuits raises: no capture has that shape, and a
    property written for one feeding circuit would silently check only one.
    """
    fed: dict[str, str] = {}
    for circuit_id in tree.circuits():
        target = tree.value(circuit_id, _FEEDS_DEVICE_ID)
        if target is not None and target in tree.devices and tree.device_type(target) == _TYPE_BESS:
            if target in fed:
                raise ValueError(f"battery {target!r} is fed by both {fed[target]!r} and {circuit_id!r}")
            fed[target] = circuit_id
    return fed


def named_by_connection(tree: CaptureTree, owner: str) -> str | None:
    """The device `owner`'s connection names: a circuit's `connection/feeds-device-id`, a lugs device's `connection/fed-by-device-id`.

    The two references the panel values, and so the two `unit_counts` reads.
    None for any other device type, and where the reference is unpublished.
    """
    device_type = tree.device_type(owner)
    if device_type == _TYPE_CIRCUIT:
        return tree.value(owner, _FEEDS_DEVICE_ID)
    if device_type == _TYPE_LUGS:
        return tree.value(owner, _FED_BY_DEVICE_ID)
    return None


def feeds_awaited_for_unplaced_inverters(tree: CaptureTree) -> tuple[str, ...]:
    """Circuits that declare `connection/feeds-device-id` and publish none, while an inverter is unplaced.

    An inverter is placed when a circuit's `connection/feeds-device-id` or a lugs
    device's `connection/fed-by-device-id` names it. While one is not, an
    unvalued feed could still name it and so decide its key, which is the one
    case the adapter waits on such a feed (for the grace only). Empty when every
    inverter is placed, and in a tree with no inverter.
    """
    named = {
        value
        for device_id, device in tree.devices.items()
        for value in (
            tree.value(device_id, _FEEDS_DEVICE_ID) if device.device_type == _TYPE_CIRCUIT else None,
            tree.value(device_id, _FED_BY_DEVICE_ID) if device.device_type == _TYPE_LUGS else None,
        )
        if value
    }
    inverters = [device_id for device_id, device in tree.devices.items() if device.device_type == _TYPE_PV]
    if all(inverter in named for inverter in inverters):
        return ()
    return tuple(
        circuit_id
        for circuit_id in tree.circuits()
        if tree.declares(circuit_id, _FEEDS_DEVICE_ID) and tree.value(circuit_id, _FEEDS_DEVICE_ID) is None
    )


def shared_meter_peers(tree: CaptureTree) -> Mapping[str, tuple[str, ...]]:
    """Circuit id -> the ids its `meter/shared-with-device-ids` value lists, as published.

    Read from the wire value alone, split on commas as the eBus meter catalog
    defines the property, so a property can compare the adapter's grouping with
    what each circuit declared. Circuits that publish no value, or an empty one,
    are absent.
    """
    peers: dict[str, tuple[str, ...]] = {}
    for circuit_id in tree.circuits():
        listed = tuple(
            part.strip() for part in (tree.value(circuit_id, _METER_SHARED_WITH) or "").split(",") if part.strip()
        )
        if listed:
            peers[circuit_id] = listed
    return peers


def _device(device_id: str, body: object, where: str) -> CapturedDevice:
    fields = _json_object(body, where)
    description = _json_object(fields["description"], f"{where}: description")
    device_type = description["type"]
    if not isinstance(device_type, str):
        raise TypeError(f"{where}: description type is not a string")
    declared = frozenset(
        f"{node_id}/{property_id}"
        for node_id, node in _json_object(description["nodes"], f"{where}: nodes").items()
        for property_id in _json_object(_json_object(node, f"{where}: {node_id}")["properties"], f"{where}: {node_id}")
    )
    properties = _json_strings(fields["properties"], f"{where}: properties")
    numeric = _json_strings(fields["numeric_properties"], f"{where}: numeric_properties")
    if properties.keys() & numeric.keys():
        raise ValueError(f"{where} retains {sorted(properties.keys() & numeric.keys())} twice")
    values = {**properties, **numeric}
    undeclared = sorted(set(values) - declared)
    if undeclared:
        raise ValueError(f"{where} retains values it does not declare: {undeclared}")
    return CapturedDevice(
        device_id=device_id,
        device_type=device_type,
        description=json.dumps(description),
        declared=declared,
        values=MappingProxyType(values),
    )


def _json_object(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"{where} is not a JSON object")
    entries: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise TypeError(f"{where} has a non-string key")
        entries[key] = item
    return entries


def _json_strings(value: object, where: str) -> dict[str, str]:
    strings: dict[str, str] = {}
    for key, item in _json_object(value, where).items():
        if not isinstance(item, str):
            raise TypeError(f"{where}: {key} is not a string")
        strings[key] = item
    return strings

"""Devices this adapter models nothing for are adopted whole; modelled ones never are.

The rule under test has two halves and both are failure modes. Adopting a device
the snapshot builder already reads would stand a machine-named device card beside
a curated one describing the same hardware. *Not* adopting one the builder
ignores is the silence this module exists to end -- a panel publishing a device
nobody modelled, and no sign of it anywhere.

Every case is built by putting a device on the reference tree and reading what
comes back, never by calling the classifier directly: the question is what a
panel gets, and a classifier that agrees with itself proves nothing about that.
"""

from __future__ import annotations

import dataclasses
import json
from typing import TYPE_CHECKING

import pytest
from reference_payloads.schema_one import device_from_topics, parent_child_tree
from span_panel_api.models import DISCOVERY_NAMESPACE, FieldMetadata, SpanPanelSnapshot
from span_panel_api_schema_1.adoption import MODELLED_TYPES
from span_panel_api_schema_1.const import (
    DEVICE_TYPE_PREFIX,
    TYPE_BESS,
    TYPE_CIRCUIT,
    TYPE_EVSE,
    TYPE_INVERTER,
    TYPE_LUGS,
    TYPE_MID,
    TYPE_PANEL,
    TYPE_PV,
)
from span_panel_api_schema_1.field_metadata import build_discovery, build_field_metadata
from span_panel_api_schema_1.snapshot import build_snapshot

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ebus_sdk.homie import DiscoveredDevice
    from span_panel_api.models import AdoptedDevice

PANEL = "example-40t-001"

UNMODELLED_TYPE = "energy.ebus.device.generator"
"""A type this adapter models nothing for.

A generator rather than an invented string: the eBus vocabulary already names one
as a grid-forming device class, and the schema is explicitly vendor-extensible,
so an unmodelled arrival is the expected case rather than a hypothetical.
"""


def _tree() -> dict[str, dict[str, str]]:
    return {device_id: dict(topics) for device_id, topics in parent_child_tree().items()}


def _snapshot(tree: dict[str, dict[str, str]]) -> SpanPanelSnapshot:
    panel = device_from_topics(PANEL, tree[PANEL])
    children = [device_from_topics(device_id, topics) for device_id, topics in tree.items() if device_id != PANEL]
    return build_snapshot(panel, children)


def _device(
    device_type: str,
    *,
    name: str = "Backup Generator",
    nodes: dict[str, dict[str, dict[str, object]]] | None = None,
    values: dict[str, str] | None = None,
    parent: str = PANEL,
) -> dict[str, str]:
    """One device's retained topics, as the broker hands them back.

    `$description` is a JSON *string* rather than a nested object, which is how
    the transport carries it and how the reference payload stores it.
    """
    description: dict[str, object] = {
        "homie": "5.0",
        "version": 1,
        "type": device_type,
        "name": name,
        "nodes": nodes or {},
        "parent": parent,
        "root": PANEL,
    }
    topics = {"$description": json.dumps(description), "$state": "ready"}
    topics.update(values or {})
    return topics


def _with(tree: dict[str, dict[str, str]], device_id: str, topics: dict[str, str]) -> dict[str, dict[str, str]]:
    tree[device_id] = topics
    return tree


def _adopted(snapshot: SpanPanelSnapshot) -> dict[str, AdoptedDevice]:
    return {device.device_id: device for device in snapshot.adopted_devices}


# -- The reference tree adopts nothing ---------------------------------------


def test_a_tree_of_modelled_devices_adopts_nothing() -> None:
    """The captured tree is fourteen devices this adapter reads, so it adopts none.

    The baseline the rest of this module measures against: anything that shows up
    here is a modelled device leaking into adoption, which is the failure that
    duplicates a curated device card.
    """
    assert _snapshot(_tree()).adopted_devices == ()


@pytest.mark.parametrize("modelled", MODELLED_TYPES)
def test_no_modelled_type_is_ever_adopted(modelled: str) -> None:
    """Every type the snapshot builder sorts into a role stays out of adoption.

    Parametrised over the declared tuple and asserted through `build_snapshot`,
    so the tuple cannot drift from the builder silently: a type dropped from
    `TreeRoles` while left in `MODELLED_TYPES` would make its devices invisible
    to both paths at once, and this is what fails instead.
    """
    tree = _with(_tree(), "extra-device", _device(modelled))
    assert "extra-device" not in _adopted(_snapshot(tree))


@pytest.mark.parametrize("subtype", [f"{TYPE}.upstream" for TYPE in MODELLED_TYPES])
def test_a_subtype_of_a_modelled_type_is_not_adopted(subtype: str) -> None:
    """Firmware may subtype a device class, and the builder matches lugs by prefix.

    A subtype adopted behind the builder's back is the same duplicate-device
    failure, arriving through a spelling rather than through a type.
    """
    tree = _with(_tree(), "extra-device", _device(subtype))
    assert "extra-device" not in _adopted(_snapshot(tree))


# -- A subtype is read as its class, and a look-alike is not -----------------
#
# Not adopting a subtype is half the rule. The other half is that the snapshot
# reads it, or the device is invisible to both paths at once -- the failure
# `MODELLED_TYPES` exists to rule out, arriving through a spelling (#228).

INVERTER = "bess-inverter"

_Reading = tuple[SpanPanelSnapshot, dict[str, FieldMetadata]]


def _tree_with_an_inverter() -> dict[str, dict[str, str]]:
    """The reference tree plus a BESS inverter that declares it can form a grid.

    The emitter models no inverter child, so without one the inverter class
    would have nothing to retype and its case below would pass on an empty tree.
    """
    capable: dict[str, object] = {"name": "Can form a grid", "datatype": "boolean"}
    inverter = _device(
        TYPE_INVERTER,
        name="BESS Inverter",
        nodes={"grid-forming": {"properties": {"capable": capable}}},
        values={"grid-forming/capable": "true"},
        parent="bess",
    )
    return _with(_tree(), INVERTER, inverter)


def _retyped(
    tree: dict[str, dict[str, str]], declared: str, replacement: str
) -> tuple[dict[str, dict[str, str]], frozenset[str]]:
    """A copy of the tree with every device declaring exactly `declared` declaring `replacement`.

    Returned with the ids it retyped, so a case can assert it changed something.
    """
    retyped: dict[str, dict[str, str]] = {}
    ids: set[str] = set()
    for device_id, topics in tree.items():
        description = json.loads(topics["$description"])
        if description.get("type") == declared:
            description["type"] = replacement
            ids.add(device_id)
        retyped[device_id] = {**topics, "$description": json.dumps(description)}
    return retyped, frozenset(ids)


def _devices(tree: dict[str, dict[str, str]]) -> list[DiscoveredDevice]:
    """Every device in the tree, the root included, as the adapter hands them to field metadata."""
    return [device_from_topics(device_id, topics) for device_id, topics in tree.items()]


def _read(tree: dict[str, dict[str, str]]) -> _Reading:
    return _snapshot(tree), build_field_metadata(_devices(tree))


def _renamed(rows: Mapping[str, FieldMetadata], declared: str, replacement: str) -> dict[str, FieldMetadata]:
    """Metadata rows with `declared`'s discovery paths spelled as `replacement`'s.

    A discovery path carries the declaring device's type, so the same property
    on a retyped device is a differently spelled path. Renaming it back is what
    lets two trees that differ only in that spelling be compared whole.
    """
    old = f"{DISCOVERY_NAMESPACE}.{declared.removeprefix(DEVICE_TYPE_PREFIX)}/"
    new = f"{DISCOVERY_NAMESPACE}.{replacement.removeprefix(DEVICE_TYPE_PREFIX)}/"
    return {(new + path.removeprefix(old) if path.startswith(old) else path): row for path, row in rows.items()}


_ROLE: dict[str, Callable[[_Reading], object]] = {
    # The root is read as the panel whatever it declares; its type decides
    # only which metadata rows answer for it.
    TYPE_PANEL: lambda reading: reading[1].get("panel.firmware_version"),
    TYPE_CIRCUIT: lambda reading: reading[0].circuits,
    TYPE_LUGS: lambda reading: (reading[0].instant_grid_power_w, reading[0].feedthrough_power_w),
    TYPE_EVSE: lambda reading: reading[0].evse,
    TYPE_BESS: lambda reading: (reading[0].battery.present, reading[0].battery.soe_percentage),
    TYPE_PV: lambda reading: reading[0].pv_inverters,
    TYPE_MID: lambda reading: reading[0].mid,
    TYPE_INVERTER: lambda reading: reading[0].grid_islandable,
}
"""What each modelled type fills, for a failure that names the role rather than a diff."""


def test_every_modelled_type_names_the_role_it_fills() -> None:
    assert set(_ROLE) == set(MODELLED_TYPES)


@pytest.mark.parametrize("modelled", MODELLED_TYPES)
def test_a_subtype_of_a_modelled_type_is_read_as_that_type(modelled: str) -> None:
    """A device typed `X.hybrid` reaches the snapshot exactly as a device typed `X` does.

    eBus device types are hierarchical, and a subtype carries its parent's class.
    Asserted on the whole snapshot and the whole field-metadata map, discovery
    rows included, so no reader of the type can be left exact-matching: a
    battery that drops out of `snapshot.battery`, or whose mapped properties
    resurface as discovered, fails here.
    """
    base = _tree_with_an_inverter()
    subtype = f"{modelled}.hybrid"
    subtyped, retyped = _retyped(base, modelled, subtype)
    unmodelled, _ = _retyped(base, modelled, UNMODELLED_TYPE)
    assert retyped, f"precondition: the tree carries a {modelled} device"

    role = _ROLE[modelled]
    expected = _read(base)
    assert role(expected) != role(_read(unmodelled)), f"precondition: {modelled} fills its role"

    snapshot, metadata = _read(subtyped)
    assert role((snapshot, metadata)) == role(expected)
    assert snapshot == expected[0]
    assert _renamed(metadata, subtype, modelled) == expected[1]
    assert _renamed(build_discovery(_devices(subtyped)), subtype, modelled) == build_discovery(_devices(base))


def _adopted_as_untyped(snapshot: SpanPanelSnapshot) -> SpanPanelSnapshot:
    """The snapshot with each adopted device's declared type blanked, for comparing two spellings."""
    return dataclasses.replace(
        snapshot,
        adopted_devices=tuple(dataclasses.replace(device, device_type="") for device in snapshot.adopted_devices),
    )


@pytest.mark.parametrize("modelled", MODELLED_TYPES)
def test_a_type_that_merely_begins_with_a_modelled_type_is_unmodelled(modelled: str) -> None:
    """`…lugsfoo` is not a subtype of `…lugs`; it is a different class, read as any unmodelled one is.

    The hierarchy is dotted, so a subtype begins with its parent's type *and a
    dot*. A bare prefix match would read a look-alike as the class it resembles
    -- into the snapshot and the metadata -- while adoption, which honours the
    dot, adopts it as well: one device, two surfaces.
    """
    base = _tree_with_an_inverter()
    lookalike = f"{modelled}foo"
    retyped_tree, retyped = _retyped(base, modelled, lookalike)
    unmodelled_tree, _ = _retyped(base, modelled, UNMODELLED_TYPE)
    assert retyped, f"precondition: the tree carries a {modelled} device"

    snapshot, metadata = _read(retyped_tree)
    unmodelled_snapshot, unmodelled_metadata = _read(unmodelled_tree)
    assert set(_adopted(snapshot)) == retyped - {PANEL}
    assert _adopted_as_untyped(snapshot) == _adopted_as_untyped(unmodelled_snapshot)
    assert _renamed(metadata, lookalike, UNMODELLED_TYPE) == unmodelled_metadata


def test_lugs_subtyped_by_direction_are_lugs_and_a_look_alike_is_not() -> None:
    """The case `TreeRoles` was written for, and the look-alike its prefix match let in."""
    expected = _snapshot(_tree()).instant_grid_power_w
    assert expected is not None, "precondition: the upstream lugs publish grid power"

    tree = _tree()
    upstream = json.loads(tree["lugs-upstream"]["$description"])

    upstream["type"] = f"{TYPE_LUGS}.upstream"
    tree["lugs-upstream"]["$description"] = json.dumps(upstream)
    subtyped = _snapshot(tree)
    assert subtyped.instant_grid_power_w == expected
    assert "lugs-upstream" not in _adopted(subtyped)

    upstream["type"] = f"{TYPE_LUGS}foo"
    tree["lugs-upstream"]["$description"] = json.dumps(upstream)
    lookalike = _snapshot(tree)
    assert lookalike.instant_grid_power_w is None
    assert "lugs-upstream" in _adopted(lookalike)


@pytest.mark.parametrize(
    ("forming", "device_id", "run_config", "power_source"),
    [(TYPE_BESS, "bess", "PANEL_BACKUP", "BATTERY"), (TYPE_PV, "pv", "PANEL_OFF_GRID", "PV")],
)
def test_a_subtyped_grid_forming_device_resolves_to_its_class(
    forming: str, device_id: str, run_config: str, power_source: str
) -> None:
    """The MID names the device forming the grid, and its class is what the run config reads.

    A battery forming the grid is backup whatever subtype it declares; resolved
    by exact type, a `bess.<x>` would read as some other device forming it.
    """
    tree = _tree()
    tree["bess-mid"] = {**tree["bess-mid"], "grid/grid-forming-entity": device_id, "grid/islanding-state": "OFF_GRID"}
    base = _snapshot(tree)
    assert (base.current_run_config, base.dominant_power_source) == (run_config, power_source), "precondition"

    subtyped_tree, retyped = _retyped(tree, forming, f"{forming}.hybrid")
    assert retyped == {device_id}
    subtyped = _snapshot(subtyped_tree)
    assert (subtyped.current_run_config, subtyped.dominant_power_source) == (run_config, power_source)


def test_a_grid_forming_look_alike_is_not_a_battery() -> None:
    """A device typed `bessfoo` forming the grid is some other device, not backup from a battery."""
    tree = _tree()
    tree["bess-mid"] = {**tree["bess-mid"], "grid/grid-forming-entity": "bess", "grid/islanding-state": "OFF_GRID"}
    lookalike_tree, retyped = _retyped(tree, TYPE_BESS, f"{TYPE_BESS}foo")
    assert retyped == {"bess"}

    lookalike = _snapshot(lookalike_tree)
    assert (lookalike.current_run_config, lookalike.dominant_power_source) == ("PANEL_OFF_GRID", "UNKNOWN")


def test_a_device_declaring_no_type_yet_is_skipped_rather_than_adopted() -> None:
    """A device describing itself without a type yet is not an unmodelled device.

    Mid-discovery is a normal state rather than an error -- `device_type` answers
    `""` for it by design. Adopting on that would mint a device card for
    something whose type is about to arrive, and then leave it standing when the
    real type turns out to be one this adapter models.
    """
    untyped = json.dumps({"homie": "5.0", "version": 1, "name": "Arriving", "nodes": {}})
    tree = _with(_tree(), "still-arriving", {"$description": untyped, "$state": "init"})
    assert _snapshot(tree).adopted_devices == ()


# -- An unmodelled type is adopted whole -------------------------------------


def test_an_unmodelled_type_is_adopted() -> None:
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE))
    adopted = _adopted(_snapshot(tree))

    assert set(adopted) == {"generator-1"}
    assert adopted["generator-1"].device_type == UNMODELLED_TYPE
    assert adopted["generator-1"].name == "Backup Generator"


def test_adoption_carries_the_value_where_discovery_carries_only_the_declaration() -> None:
    """The one difference between the two records, and the reason they are two types.

    A discovery row is built to be forwarded in diagnostics, which leave the
    machine, so it has no member a reading can go in. An adopted property is
    built to become an entity on the machine that made it, so it must carry one.
    """
    nodes = {"meter": {"properties": {"active-power": {"datatype": "float", "unit": "W"}}}}
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes, values={"meter/active-power": "2400"}))

    (reading,) = _adopted(_snapshot(tree))["generator-1"].properties
    assert (reading.node_id, reading.property_id) == ("meter", "active-power")
    assert (reading.datatype, reading.unit) == ("float", "W")
    assert reading.value == "2400"
    assert reading.path == "meter/active-power"


def test_a_declared_property_with_nothing_published_adopts_with_no_value() -> None:
    """Declared-and-never-valued is a state to report, not a property to drop.

    Dropping it would make the entity appear only once the panel first published,
    which reads to a user as an entity that comes and goes.
    """
    nodes = {"meter": {"properties": {"active-power": {"datatype": "float", "unit": "W"}}}}
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    (reading,) = _adopted(_snapshot(tree))["generator-1"].properties
    assert reading.value is None


def test_the_declared_format_and_settable_flag_survive_adoption() -> None:
    """Both halves of what a consumer needs to build a control rather than a reading.

    `settable` says a write is accepted; `format` is the value domain that makes
    the control constructible. A select with no option list is not a safer
    control, it is a broken one, so the consumer needs to see both.
    """
    nodes = {
        "generator": {
            "properties": {
                "mode": {
                    "datatype": "enum",
                    "format": "AUTO,MANUAL,OFF",
                    "settable": True,
                }
            }
        }
    }
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    (control,) = _adopted(_snapshot(tree))["generator-1"].properties
    assert control.settable is True
    assert control.format == "AUTO,MANUAL,OFF"
    assert control.unit is None


# -- info and connection resolve away from entities --------------------------


def test_info_becomes_the_device_card_and_not_properties() -> None:
    """`info` describes the thing rather than reporting a reading.

    The same treatment `bess_device_info` has given a curated device since v1.0,
    applied to an adopted one for the same reason.
    """
    nodes = {
        "info": {
            "properties": {
                "vendor-name": {"datatype": "string"},
                "model": {"datatype": "string"},
                "serial-number": {"datatype": "string"},
                "firmware-version": {"datatype": "string"},
                "hardware-version": {"datatype": "string"},
            }
        }
    }
    values = {
        "info/vendor-name": "Example Power",
        "info/model": "GEN-9000",
        "info/serial-number": "EX-0000-0001",
        "info/firmware-version": "3.2.1",
        "info/hardware-version": "rev-C",
    }
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes, values=values))

    device = _adopted(_snapshot(tree))["generator-1"]
    assert device.properties == ()
    assert device.vendor_name == "Example Power"
    assert device.model == "GEN-9000"
    assert device.serial_number == "EX-0000-0001"
    assert device.software_version == "3.2.1"
    assert device.hardware_version == "rev-C"


def test_connection_is_dropped_rather_than_surfaced() -> None:
    """`connection` is the device tree, which is `via_device`, not a sensor.

    Excluded by node rather than by property name on purpose. The catalogs carry
    no marker for "this string is a device reference", so a name list is the only
    alternative -- and a name list goes stale silently, which is what `ebus-sdk`'s
    own `topology.py` does by covering two such properties and omitting a third.
    """
    nodes = {
        "connection": {
            "properties": {
                "fed-by-device-id": {"datatype": "string"},
                "feeds-device-type": {"datatype": "string"},
            }
        },
        "meter": {"properties": {"active-power": {"datatype": "float", "unit": "W"}}},
    }
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    device = _adopted(_snapshot(tree))["generator-1"]
    assert [reading.path for reading in device.properties] == ["meter/active-power"]


def test_an_info_property_the_card_has_no_field_for_is_not_promoted_to_an_entity() -> None:
    """`info` is excluded by node, so an unrecognised member of it is dropped too.

    The alternative -- dropping only the five the card reads -- would surface
    `info/nominal-power` and its siblings as string sensors the moment a vendor
    declared one, which is the metadata-as-entities failure the node rule exists
    to prevent.
    """
    nodes = {"info": {"properties": {"nominal-power": {"datatype": "float", "unit": "W"}}}}
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes, values={"info/nominal-power": "9000"}))

    assert _adopted(_snapshot(tree))["generator-1"].properties == ()


# -- Multiplicity is not adoption --------------------------------------------


def test_a_second_bess_is_modelled_not_adopted() -> None:
    """A modelled type arriving twice is modelled twice, not adopted.

    `TreeRoles` keeps every BESS, and each is a record in `batteries`. Adopting
    the second as well would stand a machine-named device card beside the
    curated one describing the same hardware.
    """
    tree = _with(_tree(), "bess-2", _device("energy.ebus.device.bess", name="Second Battery"))
    snapshot = _snapshot(tree)

    assert snapshot.adopted_devices == ()
    assert {record.device_id for record in snapshot.batteries.values()} == {"bess", "bess-2"}


# -- schema_0 adopts nothing -------------------------------------------------


def test_the_snapshot_field_defaults_empty() -> None:
    """What makes the field additive rather than a protocol change.

    schema_0 never populates it: flat has no device tree to find an unmodelled
    device in. A default of `()` is what lets that adapter stay untouched and
    keeps `adopted_devices` off `SchemaAdapter`, whose members are required of
    every adapter package.
    """
    assert SpanPanelSnapshot.__dataclass_fields__["adopted_devices"].default == ()


# -- The set topic exists only where a write is legal ------------------------


def test_a_settable_property_carries_the_topic_a_write_goes_to() -> None:
    nodes = {"generator": {"properties": {"mode": {"datatype": "enum", "format": "AUTO,OFF", "settable": True}}}}
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    (control,) = _adopted(_snapshot(tree))["generator-1"].properties
    assert control.set_topic == "ebus/5/generator-1/generator/mode/set"


def test_a_property_the_device_does_not_declare_settable_carries_no_topic() -> None:
    """The absence is the authorisation, not a flag a caller is trusted to read.

    A consumer cannot construct a write for a property that carries no topic, so
    "is this writable" is answered by the declaration once, here, rather than by
    every caller remembering to ask.
    """
    nodes = {"meter": {"properties": {"active-power": {"datatype": "float", "unit": "W"}}}}
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    (reading,) = _adopted(_snapshot(tree))["generator-1"].properties
    assert reading.set_topic is None


def test_a_settable_serialised_as_text_is_read_as_the_boolean_it_spells() -> None:
    """Homie attributes travel as text, and `bool("false")` is True.

    A publisher that serialises its description by hand may not re-type the
    booleans, so both spellings arrive here as strings. Reading them for
    truthiness authorised a write on the declaration that most explicitly
    refuses one; `description.declared_settable` reads the word instead, and
    reads it the same way for a curated control and an adopted one.
    """
    nodes = {
        "generator": {
            "properties": {
                "mode": {"datatype": "enum", "format": "AUTO,OFF", "settable": "true"},
                "state": {"datatype": "enum", "format": "AUTO,OFF", "settable": "false"},
            }
        }
    }
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE, nodes=nodes))

    topics = {prop.property_id: prop.set_topic for prop in _adopted(_snapshot(tree))["generator-1"].properties}
    assert topics["mode"] == "ebus/5/generator-1/generator/mode/set"
    assert topics["state"] is None


def test_no_topic_reachable_this_way_can_name_a_modelled_device() -> None:
    """The property that keeps this from being a generic write.

    A generic `set_property_topic(device, node, property)` would put every
    curated control one argument away -- including the two that do real work on
    the way out: the islanding assertion translates its value, and the charge
    ceiling refuses one above what the charger was commissioned for. Because a
    modelled device produces no `AdoptedDevice` at all, no topic produced here
    can address one, whatever a caller passes.
    """
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE))
    snapshot = _snapshot(tree)

    addressable = {device.device_id for device in snapshot.adopted_devices for prop in device.properties if prop.set_topic}
    modelled = {device_id for device_id in _tree() if device_id != PANEL}
    assert not (addressable & modelled)


def test_a_settable_property_on_a_modelled_device_is_never_adopted_and_so_never_writable() -> None:
    """Stated against a circuit, which really does declare settable properties.

    The reference tree's circuits declare `switch/relay` and `load-shed/priority`
    settable, and both have curated setters. Adoption must not offer a second
    route to either.
    """
    snapshot = _snapshot(_tree())
    assert snapshot.adopted_devices == ()


# -- The proxy link is carried, not acted on ---------------------------------


def test_a_device_the_enclosure_itself_declares_is_not_proxied() -> None:
    """The ordinary case: a child of the tree root."""
    tree = _with(_tree(), "generator-1", _device(UNMODELLED_TYPE))

    device = _adopted(_snapshot(tree))["generator-1"]
    assert device.parent == PANEL
    assert device.proxied is False


def test_a_device_proxied_by_a_peer_says_so() -> None:
    """The shape the specification names, and the reason the field exists.

    The reference tree's own `bess-mid` declares `parent: bess` -- the
    `{proxier-id}-{proxied-id}` naming of `devices/proxy.md`. A vendor gateway
    proxying its own sub-devices arrives the same way, and the parent link is the
    only structural information about how they relate.
    """
    tree = _with(_tree(), "gateway-1", _device(UNMODELLED_TYPE, name="Vendor Gateway"))
    tree = _with(tree, "gateway-1-sensor", _device(UNMODELLED_TYPE, name="Gateway Sensor", parent="gateway-1"))

    adopted = _adopted(_snapshot(tree))
    assert adopted["gateway-1"].proxied is False
    assert adopted["gateway-1-sensor"].parent == "gateway-1"
    assert adopted["gateway-1-sensor"].proxied is True


def test_the_parent_link_changes_no_topology_here() -> None:
    """Carried, not acted on -- see `AdoptedDevice.parent`.

    Both devices are adopted as peers; nothing in this library nests one under
    the other. Pinned so that if nesting is built later it is a deliberate change
    with a test to update, rather than something that drifts in.
    """
    tree = _with(_tree(), "gateway-1", _device(UNMODELLED_TYPE))
    tree = _with(tree, "gateway-1-sensor", _device(UNMODELLED_TYPE, parent="gateway-1"))

    assert {d.device_id for d in _snapshot(tree).adopted_devices} == {"gateway-1", "gateway-1-sensor"}


def test_a_description_declaring_no_parent_is_not_proxied() -> None:
    """Absence is not a proxy claim.

    `proxied` requires both a parent and a root to compare it against, so a
    partial description answers False rather than guessing.
    """
    untyped = json.dumps({"homie": "5.0", "version": 1, "type": UNMODELLED_TYPE, "name": "Orphan", "nodes": {}})
    tree = _with(_tree(), "orphan-1", {"$description": untyped, "$state": "ready"})

    device = _adopted(_snapshot(tree))["orphan-1"]
    assert device.parent is None
    assert device.proxied is False

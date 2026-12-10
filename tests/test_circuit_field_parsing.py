"""How a circuit's pole count, labels, dedication and connection point are read off the wire.

Synthetic circuits publish each shape the reference captures do not: an empty
list, spaces and trailing commas, a value that is not a wire boolean, an enum
member outside the set, and a pole count that is not a number. An unpublishable
value reads as `None`, never as an empty tuple or `False`.
"""

from __future__ import annotations

from typing import get_args

import pytest

from conftest import flat_schema
from reference_payloads.schema_one import devices_from_tree, replay
from reference_payloads.synthetic_trees import PANEL_ID, SyntheticDevice, hosted_circuit, panel, tree, without_values
from span_panel_api import ConnectionPoint, SpanCircuitSnapshot
from span_panel_api.models import CONNECTION_POINTS, FieldMetadata
from span_panel_api_schema_0 import SchemaZeroAdapter
from span_panel_api_schema_1.field_metadata import build_field_metadata


def _circuit(device: SyntheticDevice) -> SpanCircuitSnapshot:
    return replay(tree(panel(), device), PANEL_ID).build_snapshot().circuits[device.device_id]


def test_the_connection_point_set_is_the_literal() -> None:
    assert set(CONNECTION_POINTS) == set(get_args(ConnectionPoint.__value__))
    assert len(CONNECTION_POINTS) == len(set(CONNECTION_POINTS))


@pytest.mark.parametrize(
    ("wire", "expected"),
    [("", None), ("A", ("A",)), ("A, B", ("A", "B")), ("A,B,", ("A", "B")), (" , ", None)],
)
def test_a_comma_list_is_split_stripped_and_never_empty(wire: str, expected: tuple[str, ...] | None) -> None:
    circuit = _circuit(hosted_circuit("c-1", (1,), tags=wire, locations=wire))

    assert circuit.tags == expected
    assert circuit.locations == expected


def test_a_comma_list_keeps_its_published_order() -> None:
    circuit = _circuit(hosted_circuit("c-1", (1,), tags="OVEN,HEAT_STRIP", locations="KITCHEN, BEDROOM"))

    assert (circuit.tags, circuit.locations) == (("OVEN", "HEAT_STRIP"), ("KITCHEN", "BEDROOM"))


@pytest.mark.parametrize(("wire", "expected"), [("true", True), ("false", False), ("yes", None), ("", None)])
def test_dedicated_reads_only_a_wire_boolean(wire: str, expected: bool | None) -> None:
    assert _circuit(hosted_circuit("c-1", (1,), dedicated=wire)).dedicated is expected


@pytest.mark.parametrize(("wire", "expected"), [("BRANCH", "BRANCH"), ("MONITORED", "MONITORED"), ("OTHER", None)])
def test_connection_point_reads_only_a_known_value(wire: str, expected: str | None) -> None:
    assert _circuit(hosted_circuit("c-1", (1,), connection_point=wire)).connection_point == expected


@pytest.mark.parametrize("wire", ["two", "nan", "inf", "-inf"])
def test_unparseable_poles_is_none(wire: str) -> None:
    circuit = _circuit(hosted_circuit("c-1", (1, 3), poles=wire))

    assert circuit.poles is None
    assert circuit.is_240v is None


@pytest.mark.parametrize(("wire", "expected", "is_240v"), [("1", 1, False), ("2", 2, True), ("3", 3, True)])
def test_poles_is_the_published_count_and_decides_is_240v(wire: str, expected: int, is_240v: bool) -> None:
    circuit = _circuit(hosted_circuit("c-1", (1,), poles=wire))

    assert type(circuit.poles) is int
    assert (circuit.poles, circuit.is_240v) == (expected, is_240v)


def test_an_undeclared_field_reads_none() -> None:
    circuit = _circuit(hosted_circuit("c-1", (1,)))

    assert (circuit.tags, circuit.locations, circuit.dedicated, circuit.connection_point) == (None, None, None, None)


def test_a_declared_field_not_yet_published_reads_none() -> None:
    declared = hosted_circuit("c-1", (1,), tags="OVEN", locations="KITCHEN", dedicated="true", connection_point="BRANCH")
    circuit = _circuit(
        without_values(
            declared, "info/tags", "info/locations", "info/dedicated", "connection/connection-point", "breaker/poles"
        )
    )

    assert (circuit.poles, circuit.tags, circuit.locations, circuit.dedicated, circuit.connection_point) == (
        None,
        None,
        None,
        None,
        None,
    )


def test_the_new_fields_carry_metadata_from_their_declarations() -> None:
    circuit = hosted_circuit("c-1", (1,), tags="OVEN", locations="KITCHEN", dedicated="true", connection_point="BRANCH")
    metadata = build_field_metadata(devices_from_tree(tree(panel(), circuit)))

    assert metadata["circuit.poles"] == FieldMetadata(unit=None, datatype="integer")
    assert metadata["circuit.tags"] == FieldMetadata(unit=None, datatype="string")
    assert metadata["circuit.locations"] == FieldMetadata(unit=None, datatype="string")
    assert metadata["circuit.dedicated"] == FieldMetadata(unit=None, datatype="boolean")
    assert metadata["circuit.connection_point"] == FieldMetadata(unit=None, datatype="enum")


def test_an_undeclared_optional_field_has_no_metadata_rather_than_a_gap() -> None:
    metadata = build_field_metadata(devices_from_tree(tree(panel(), hosted_circuit("c-1", (1,), feeds_role="LOADS"))))

    for path in ("circuit.tags", "circuit.locations", "circuit.dedicated", "circuit.connection_point"):
        assert path not in metadata


def test_a_flat_panel_reports_none_of_them() -> None:
    snapshot = SchemaZeroAdapter(serial_number="sim-40t-001", schema=flat_schema(40)).build_snapshot()

    assert all(
        (circuit.poles, circuit.tags, circuit.locations, circuit.dedicated, circuit.connection_point)
        == (None, None, None, None, None)
        for circuit in snapshot.circuits.values()
    )

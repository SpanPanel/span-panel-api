"""Each circuit's pole count, labels, dedication and connection point, over every reference capture.

A circuit carries `breaker/poles`, `info/tags`, `info/locations`,
`info/dedicated` and `connection/connection-point` as its capture publishes
them, and `None` wherever the capture declares one and leaves it unvalued or
does not declare it. Each expectation is read from the capture being replayed.
"""

from __future__ import annotations

import pytest

from reference_payloads.captures import CAPTURES, capture_adapter, capture_snapshot, capture_tree

_POLES = "breaker/poles"
_TAGS = "info/tags"
_LOCATIONS = "info/locations"
_DEDICATED = "info/dedicated"
_CONNECTION_POINT = "connection/connection-point"
_NEW_ROWS = ("circuit.poles", "circuit.tags", "circuit.locations", "circuit.dedicated", "circuit.connection_point")


def _listed(published: str | None) -> tuple[str, ...] | None:
    """The comma-separated items as published, stripped, without empty ones; None where none remain."""
    if published is None:
        return None
    return tuple(item.strip() for item in published.split(",") if item.strip()) or None


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_circuit_carries_its_published_poles(stem: str) -> None:
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        published = tree.number(circuit_id, _POLES)
        expected = None if published is None else int(published)

        assert circuits[circuit_id].poles == expected
        assert circuits[circuit_id].is_240v == (None if expected is None else expected >= 2)


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_circuit_carries_its_tags_and_locations_as_published(stem: str) -> None:
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        assert circuits[circuit_id].tags == _listed(tree.value(circuit_id, _TAGS))
        assert circuits[circuit_id].locations == _listed(tree.value(circuit_id, _LOCATIONS))


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_circuit_carries_dedicated_only_where_valued(stem: str) -> None:
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        published = tree.value(circuit_id, _DEDICATED)
        expected = {"true": True, "false": False}.get(published) if published is not None else None

        assert circuits[circuit_id].dedicated is expected


@pytest.mark.parametrize("stem", CAPTURES)
def test_every_circuit_carries_its_connection_point(stem: str) -> None:
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        published = tree.value(circuit_id, _CONNECTION_POINT)
        expected = published if published in ("BRANCH", "MONITORED") else None

        assert circuits[circuit_id].connection_point == expected


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_connection_point_leaves_the_outside_panel_reading_to_the_declaration(stem: str) -> None:
    """`measures_outside_panel` is still decided by whether breaker spaces are declared."""
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        assert circuits[circuit_id].measures_outside_panel is not tree.declares(circuit_id, "info/spaces")


def test_the_captures_value_each_new_circuit_field() -> None:
    circuits = [circuit for stem in CAPTURES for circuit in capture_snapshot(stem).circuits.values()]

    assert any(circuit.poles is not None for circuit in circuits)
    assert any(circuit.tags for circuit in circuits)
    assert any(circuit.tags is not None and len(circuit.tags) > 1 for circuit in circuits)
    assert any(circuit.locations for circuit in circuits)
    assert any(circuit.dedicated is True for circuit in circuits)
    assert any(circuit.dedicated is False for circuit in circuits)
    assert any(circuit.connection_point == "BRANCH" for circuit in circuits)
    assert any(circuit.connection_point == "MONITORED" for circuit in circuits)


def test_the_captures_leave_each_new_label_declared_and_unvalued_somewhere() -> None:
    """So `None` for a declared, unvalued label is checked above, not only for an undeclared one."""
    for topic in (_TAGS, _LOCATIONS, _DEDICATED):
        assert any(
            tree.declares(circuit_id, topic) and tree.value(circuit_id, topic) is None
            for tree in (capture_tree(stem) for stem in CAPTURES)
            for circuit_id in tree.circuits()
        ), topic


@pytest.mark.parametrize("stem", CAPTURES)
def test_poles_equal_the_space_count_wherever_both_are_published(stem: str) -> None:
    """The pole count and the occupied spaces agree, so reading voltage from either changes nothing."""
    tree, circuits = capture_tree(stem), capture_snapshot(stem).circuits
    for circuit_id in tree.circuits():
        circuit = circuits[circuit_id]
        if circuit.poles is not None:
            assert circuit.poles == len(circuit.tabs)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_new_fields_carry_resolved_metadata_and_leave_discovery(stem: str) -> None:
    tree, metadata = capture_tree(stem), capture_adapter(stem).build_field_metadata()
    declared = {
        topic
        for circuit_id in tree.circuits()
        for topic in (_POLES, _TAGS, _LOCATIONS, _DEDICATED, _CONNECTION_POINT)
        if tree.declares(circuit_id, topic)
    }

    assert not [path for path in _NEW_ROWS if path in metadata and not metadata[path].resolved]
    assert {path for path in _NEW_ROWS if path in metadata} == {
        f"circuit.{topic.split('/', 1)[1].replace('-', '_')}" for topic in declared
    }
    assert not [path for path in metadata if path.endswith(("/tags", "/locations", "/dedicated", "/connection-point"))]

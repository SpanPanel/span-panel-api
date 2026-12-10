"""An integer property published as `nan`, `inf` or `-inf` reads as unpublished.

Each parses as a float and has no integer, so converting it would raise and
take the whole snapshot down with one malformed value. Each integer the adapter
reads is republished non-finite on the reference tree (or on a synthetic one,
where the reference tree does not declare the property), and the snapshot is
still built, with that field `None`. A unit count, which the reference tree
does not declare, is republished on the reference capture that values one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from reference_payloads.captures import CAPTURES, capture_tree, snapshot_of, tree_of
from reference_payloads.schema_one import parent_child_tree, replay
from reference_payloads.synthetic_trees import PANEL_ID, lugs, panel, tree
from span_panel_api import SpanEvseSnapshot, SpanPanelSnapshot
from span_panel_api_schema_1 import SchemaOneAdapter

_PANEL = "example-40t-001"
_CIRCUIT = "0ab966b95f92a6a51ec548485aa85f54"
"""A circuit that publishes a pole count and a PCS priority."""
_EVSE = "evse"
_NON_FINITE = ("nan", "inf", "-inf")


def _adapter(device_id: str, topic: str, value: str) -> SchemaOneAdapter:
    topics: dict[str, dict[str, str]] = {other: dict(published) for other, published in parent_child_tree().items()}
    assert topic.endswith("/$target") or topic in topics[device_id], f"{device_id} publishes no {topic}"
    topics[device_id] = {**topics[device_id], topic: value}
    return replay(topics, _PANEL)


def _charger_key() -> str:
    """The charger's snapshot key, which is its published serial rather than its device id."""
    return parent_child_tree()[_EVSE]["info/serial-number"]


def _charger(snapshot: SpanPanelSnapshot) -> SpanEvseSnapshot:
    return snapshot.evse[_charger_key()]


_READINGS: dict[str, tuple[str, str, Callable[[SpanPanelSnapshot], object]]] = {
    "main_breaker_rating_a": (_PANEL, "breaker/rating", lambda snapshot: snapshot.main_breaker_rating_a),
    "shed_time_to_priority_shed_min": (
        _PANEL,
        "shed-forecast/time-to-priority-shed",
        lambda snapshot: snapshot.shed_time_to_priority_shed_min,
    ),
    "shed_total_time_remaining_min": (
        _PANEL,
        "shed-forecast/total-time-remaining",
        lambda snapshot: snapshot.shed_total_time_remaining_min,
    ),
    "shed_full_charge_time_to_priority_shed_min": (
        _PANEL,
        "shed-forecast/full-charge-time-to-priority-shed",
        lambda snapshot: snapshot.shed_full_charge_time_to_priority_shed_min,
    ),
    "shed_full_charge_total_time_remaining_min": (
        _PANEL,
        "shed-forecast/full-charge-total-time-remaining",
        lambda snapshot: snapshot.shed_full_charge_total_time_remaining_min,
    ),
    "poles": (_CIRCUIT, "breaker/poles", lambda snapshot: snapshot.circuits[_CIRCUIT].poles),
    "is_240v": (_CIRCUIT, "breaker/poles", lambda snapshot: snapshot.circuits[_CIRCUIT].is_240v),
    "pcs_priority": (_CIRCUIT, "pcs/priority", lambda snapshot: snapshot.circuits[_CIRCUIT].pcs_priority),
    "charge_current_ceiling_a": (
        _EVSE,
        "config/max-charge-current",
        lambda snapshot: _charger(snapshot).charge_current_ceiling_a,
    ),
    "charge_current_limit_target_a": (
        _EVSE,
        "config/user-max-charge-current/$target",
        lambda snapshot: _charger(snapshot).charge_current_limit_target_a,
    ),
}


@pytest.mark.parametrize("value", _NON_FINITE)
@pytest.mark.parametrize("field", sorted(_READINGS))
def test_a_non_finite_integer_reads_none(field: str, value: str) -> None:
    device_id, topic, read = _READINGS[field]

    assert read(_adapter(device_id, topic, value).build_snapshot()) is None


@pytest.mark.parametrize("value", _NON_FINITE)
def test_a_non_finite_upstream_protection_rating_reads_none(value: str) -> None:
    upstream = lugs("UPSTREAM", overcurrent_protection_a=150)
    upstream = replace(upstream, values={**upstream.values, "connection/overcurrent-protection": value})

    assert replay(tree(panel(), upstream), PANEL_ID).build_snapshot().upstream_protection_rating_a is None


@pytest.mark.parametrize("value", _NON_FINITE)
def test_a_non_finite_service_rating_reads_none(value: str) -> None:
    upstream = lugs("UPSTREAM", service_rating_a=200)
    upstream = replace(upstream, values={**upstream.values, "connection/service-rating": value})

    assert replay(tree(panel(), upstream), PANEL_ID).build_snapshot().service_rating_a is None


@pytest.mark.parametrize("value", _NON_FINITE)
def test_a_non_finite_ceiling_refuses_every_write(value: str) -> None:
    """The charger declares a ceiling and its value cannot be read, so no write is known to be inside it."""
    adapter = _adapter(_EVSE, "config/max-charge-current", value)

    assert adapter.evse_charge_limit_payload(_charger_key(), 20) is None


def _counted_owner() -> tuple[str, str, str]:
    """The first capture, a connection valuing `connection/count`, and the battery it names."""
    for stem in CAPTURES:
        captured = capture_tree(stem)
        for owner in captured.devices:
            if captured.value(owner, "connection/count") is None:
                continue
            for reference in ("connection/feeds-device-id", "connection/fed-by-device-id"):
                named = captured.value(owner, reference)
                if named in captured.devices and captured.device_type(named) == "energy.ebus.device.bess":
                    return stem, owner, named
    raise AssertionError("no capture values a count on the connection naming a battery")


@pytest.mark.parametrize("value", _NON_FINITE)
def test_a_non_finite_unit_count_reads_none(value: str) -> None:
    """The count is declared, so the battery still says so; only its value is unreadable."""
    stem, owner, battery = _counted_owner()
    retained = tree_of(stem)
    retained[owner]["connection/count"] = value
    (record,) = (record for record in snapshot_of(retained).batteries.values() if record.device_id == battery)

    assert (record.unit_count, record.unit_count_declared) == (None, True)

"""Declared but unvalued properties, over every reference capture.

A panel can declare a property and never publish a value for it. Declaring it
still says something: a declared battery is there before it reports, and a
declared feed for the upstream lugs that carries no value says the panel has
not told us what feeds them. Neither may stall connecting, and neither may be
read as a value nobody published.

Properties over the whole capture set: each test selects its cases by what the
capture declares and reads the values it expects from the same capture.
"""

from __future__ import annotations

import logging

import pytest

from reference_payloads.captures import (
    CAPTURES,
    CaptureTree,
    capture_adapter,
    capture_snapshot,
    capture_tree,
    feeds_awaited_for_unplaced_inverters,
)
from span_panel_api_schema_1.adapter import FEED_GRACE_S

_BATTERY_TYPE = "energy.ebus.device.bess"
_CHARGER_TYPE = "energy.ebus.device.evse"
_LUGS_TYPE = "energy.ebus.device.lugs"
_DER_TYPES = frozenset({_BATTERY_TYPE, "energy.ebus.device.pv", _CHARGER_TYPE})
_KEYED_BY_SERIAL = frozenset({_BATTERY_TYPE, _CHARGER_TYPE})

_MODEL = "info/model"
_SERIAL = "info/serial-number"
_DIRECTION = "info/direction"
_FED_BY_DEVICE_ID = "connection/fed-by-device-id"
_FEEDS_DEVICE_ID = "connection/feeds-device-id"


def _batteries(tree: CaptureTree) -> tuple[str, ...]:
    return tuple(device_id for device_id in tree.devices if tree.device_type(device_id) == _BATTERY_TYPE)


def _unvalued_models(tree: CaptureTree) -> tuple[str, ...]:
    """Battery, inverter and charger devices that declare a model and publish none."""
    return tuple(
        device_id
        for device_id in tree.devices
        if tree.device_type(device_id) in _DER_TYPES
        and tree.declares(device_id, _MODEL)
        and tree.value(device_id, _MODEL) is None
    )


def _unvalued_serials(tree: CaptureTree) -> tuple[str, ...]:
    """Batteries and chargers that declare a serial and publish none: their key is still to come."""
    return tuple(
        device_id
        for device_id in tree.devices
        if tree.device_type(device_id) in _KEYED_BY_SERIAL
        and tree.declares(device_id, _SERIAL)
        and tree.value(device_id, _SERIAL) is None
    )


def test_every_captured_charger_publishes_the_serial_it_declares() -> None:
    """So the charger serial wait costs a real panel nothing: no capture's charger leaves it to the grace.

    Every charger in the captures declares `info/serial-number`, and every one values it.
    """
    chargers = [
        (stem, device_id)
        for stem in CAPTURES
        for device_id in capture_tree(stem).devices
        if capture_tree(stem).device_type(device_id) == _CHARGER_TYPE
    ]
    assert chargers, "precondition: the captures hold chargers"
    for stem, device_id in chargers:
        tree = capture_tree(stem)
        assert tree.declares(device_id, _SERIAL), (stem, device_id)
        assert tree.value(device_id, _SERIAL), (stem, device_id)


def _upstream_lugs(tree: CaptureTree) -> str | None:
    lugs = [
        device_id
        for device_id in tree.devices
        if tree.device_type(device_id) == _LUGS_TYPE and tree.value(device_id, _DIRECTION) == "UPSTREAM"
    ]
    assert len(lugs) <= 1, lugs
    return lugs[0] if lugs else None


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_declared_battery_is_present_before_it_reports(stem: str) -> None:
    tree, snapshot = capture_tree(stem), capture_snapshot(stem)
    for battery_id in _batteries(tree):
        assert snapshot.battery.present is True
        assert snapshot.battery.soe_kwh == tree.number(battery_id, "soc/soe")
        assert snapshot.battery.soe_percentage == tree.number(battery_id, "soc/soc")


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_tree_without_a_battery_reports_absent(stem: str) -> None:
    tree = capture_tree(stem)
    if not _batteries(tree):
        assert capture_snapshot(stem).battery.present is False


def test_the_captures_hold_a_battery_that_has_not_reported() -> None:
    """At least one capture declares a battery whose state of energy is unvalued."""
    assert any(
        capture_tree(stem).value(battery_id, "soc/soe") is None
        for stem in CAPTURES
        for battery_id in _batteries(capture_tree(stem))
    )


def _graced(tree: CaptureTree) -> dict[str, str]:
    """Device id -> the declared, unvalued `node/property` the adapter waits on for the grace only.

    A DER's model, a battery's or charger's serial, and the feed of a circuit while some
    inverter is unplaced. A battery missing both is reported for its model.
    Exact, so a capture whose batteries publish their serials waits on none.
    """
    return {
        **dict.fromkeys(_unvalued_serials(tree), _SERIAL),
        **dict.fromkeys(_unvalued_models(tree), _MODEL),
        **dict.fromkeys(feeds_awaited_for_unplaced_inverters(tree), _FEEDS_DEVICE_ID),
    }


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_model_serial_and_feed_waits_release_after_the_grace(stem: str, caplog: pytest.LogCaptureFixture) -> None:
    """A declared model, serial or feed that is never published holds connecting for the grace only.

    Before the grace has run the device is still waited on, so a value landing in
    the same burst as the rest of the tree still makes the first snapshot; in an
    intact capture nothing else is. After it, no device is waited on, and each is
    reported once at INFO with the property it did not publish.
    """
    graced = _graced(capture_tree(stem))
    now = [100.0]
    adapter = capture_adapter(stem, clock=lambda: now[0])

    assert sorted(adapter.circuit_nodes_missing_names()) == sorted(graced)

    now[0] += FEED_GRACE_S
    with caplog.at_level(logging.INFO, logger="span_panel_api_schema_1.adapter"):
        assert adapter.circuit_nodes_missing_names() == []
        assert adapter.circuit_nodes_missing_names() == []

    reported = [record.getMessage() for record in caplog.records if record.levelno == logging.INFO]
    named = [
        (device_id, path)
        for message in reported
        for device_id, path in graced.items()
        if message.startswith(f"{device_id} declares {path} ")
    ]
    assert sorted(named) == sorted(graced.items())
    assert len(reported) == len(graced)


def test_the_captures_hold_a_device_model_that_is_never_published() -> None:
    assert any(_unvalued_models(capture_tree(stem)) for stem in CAPTURES)


def test_the_captures_hold_a_feed_awaited_for_an_unplaced_inverter() -> None:
    assert any(feeds_awaited_for_unplaced_inverters(capture_tree(stem)) for stem in CAPTURES)


@pytest.mark.parametrize("stem", CAPTURES)
def test_unvalued_upstream_feed_leaves_the_service_entrance_unknown(stem: str) -> None:
    """Unknown where the upstream lugs declare their feed and publish none.

    `False` where the feed names a device and `True` where the lugs do not
    declare a feed or publish it empty.
    """
    tree = capture_tree(stem)
    lugs = _upstream_lugs(tree)
    expected: bool | None = True
    if lugs is not None and tree.declares(lugs, _FED_BY_DEVICE_ID):
        fed_by = tree.value(lugs, _FED_BY_DEVICE_ID)
        expected = None if fed_by is None else not fed_by

    assert capture_snapshot(stem).lugs_at_service_entrance is expected

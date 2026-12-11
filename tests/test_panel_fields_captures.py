"""The panel's service rating, feedthrough role, lugs feed type and data model version, over every reference capture.

The upstream lugs' `connection/service-rating` and `connection/fed-by-device-type`,
the downstream lugs' `connection/feeds-role` and the panel's
`info/data-model-version` reach the snapshot as their capture publishes them, and
`None` wherever the capture leaves one unvalued, does not declare it, or has no
lugs in that direction. The lugs are told apart by their `info/direction`, as the
adapter tells them apart. Each expectation is read from the capture being
replayed.
"""

from __future__ import annotations

import pytest

from reference_payloads.captures import CAPTURES, CaptureTree, capture_snapshot, capture_tree
from reference_payloads.schema_one import replay
from span_panel_api import FEEDS_ROLES
from span_panel_api_schema_1.const import DEVICE_TYPE_PREFIX

_LUGS_TYPE = "energy.ebus.device.lugs"
_DIRECTION = "info/direction"
_SERVICE_RATING = "connection/service-rating"
_FEEDS_ROLE = "connection/feeds-role"
_FED_BY_DEVICE_TYPE = "connection/fed-by-device-type"
_DATA_MODEL_VERSION = "info/data-model-version"
_OVERCURRENT_PROTECTION = "connection/overcurrent-protection"
_MAIN_BREAKER_RATING = "breaker/rating"


def _lugs(tree: CaptureTree, direction: str) -> str | None:
    """The lugs device whose `info/direction` is `direction`, or None where the capture has none."""
    found = [
        device_id
        for device_id in tree.devices
        if tree.device_type(device_id) == _LUGS_TYPE and tree.value(device_id, _DIRECTION) == direction
    ]
    assert len(found) <= 1, f"{direction} lugs: {found}"
    return found[0] if found else None


def _whole(tree: CaptureTree, device_id: str | None, topic: str) -> int | None:
    published = None if device_id is None else tree.number(device_id, topic)
    return None if published is None else int(published)


def _value(tree: CaptureTree, device_id: str | None, topic: str) -> str | None:
    return None if device_id is None else tree.value(device_id, topic)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_service_rating_is_the_upstream_lugs_value(stem: str) -> None:
    tree = capture_tree(stem)

    assert capture_snapshot(stem).service_rating_a == _whole(tree, _lugs(tree, "UPSTREAM"), _SERVICE_RATING)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_feedthrough_role_is_the_downstream_lugs_value(stem: str) -> None:
    tree = capture_tree(stem)
    published = _value(tree, _lugs(tree, "DOWNSTREAM"), _FEEDS_ROLE)

    assert capture_snapshot(stem).feedthrough_feeds_role == (published if published in FEEDS_ROLES else None)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_lugs_fed_by_type_is_the_short_class(stem: str) -> None:
    tree = capture_tree(stem)
    published = _value(tree, _lugs(tree, "UPSTREAM"), _FED_BY_DEVICE_TYPE)
    expected = None if published is None else published.removeprefix(DEVICE_TYPE_PREFIX) or None

    assert capture_snapshot(stem).lugs_fed_by_device_type == expected


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_data_model_version_is_the_panels(stem: str) -> None:
    tree = capture_tree(stem)

    assert capture_snapshot(stem).data_model_version == tree.value(tree.root_id, _DATA_MODEL_VERSION)


@pytest.mark.parametrize("stem", CAPTURES)
def test_the_service_rating_leaves_the_monitoring_ratings_alone(stem: str) -> None:
    """The two ratings monitoring judges against stay the wire's own, whatever the service rating reads."""
    tree = capture_tree(stem)
    upstream = _lugs(tree, "UPSTREAM")
    snapshot = capture_snapshot(stem)

    assert snapshot.main_breaker_rating_a == _whole(tree, tree.root_id, _MAIN_BREAKER_RATING)
    assert snapshot.upstream_protection_rating_a == _whole(tree, upstream, _OVERCURRENT_PROTECTION)

    rating = _whole(tree, upstream, _SERVICE_RATING)
    if upstream is None or rating is None:
        return
    retained = tree.retained()
    retained[upstream][_SERVICE_RATING] = str(rating + 7)
    changed = replay(retained, tree.root_id).build_snapshot()

    assert changed.service_rating_a == rating + 7
    assert (changed.main_breaker_rating_a, changed.upstream_protection_rating_a) == (
        snapshot.main_breaker_rating_a,
        snapshot.upstream_protection_rating_a,
    )


def test_the_captures_value_each_new_panel_field() -> None:
    snapshots = [capture_snapshot(stem) for stem in CAPTURES]

    assert any(snapshot.service_rating_a is not None for snapshot in snapshots)
    assert any(snapshot.feedthrough_feeds_role is not None for snapshot in snapshots)
    assert any(snapshot.lugs_fed_by_device_type is not None for snapshot in snapshots)
    assert any(snapshot.data_model_version is not None for snapshot in snapshots)

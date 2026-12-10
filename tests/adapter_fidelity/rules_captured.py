"""What is right for the reference-capture cells, and the code that makes each entry so.

The transforms and the drop reasons are the ones every cell shares
(`rules.TRANSFORMS`, `rules.DROPS`): a transform states what the library does,
whichever capture shows it. The derivations are only the ones these captures
need, as `test_every_derivation_is_needed` holds them to, so they are chosen
here rather than inherited. The one deferral is the MAIN 32 cells' own, since
the same wire shape reaches the same gap whichever cell replays it, and it
applies only to a capture with that shape.

Four of them are exceptions rather than derivations, and say so: the snapshot
holds `"UNKNOWN"` in a `str` field where the panel publishes nothing for it.
That is the field's long-standing absence value, not a reading; whether those
fields become optional is a type question deferred past 3.8.0.

`captured_rules` chooses a capture's rules by what its tree declares: where it
declares several inverters, `pv` is their aggregate rather than the lone
inverter, and its transforms say so; and the upstream lugs' link status is
deferred only where it names no battery in the tree, so wherever the library
reads it a dropped value is a silent drop, never a deferral.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import math
from typing import Final

from reference_payloads.captures import CaptureTree
from span_panel_api_schema_1.const import TYPE_BESS, TYPE_LUGS, TYPE_PV

from .harness import CellRules, Derivation, RowKey, Transform, TransformKind
from .rules import DROPS, MAIN32_RULES, TRANSFORMS

_SHARED: Final = frozenset(
    {
        "battery.device_id",
        "battery.present",
        "circuit.breaker_rating_declared",
        "circuit.circuit_id",
        "circuit.device_type",
        "circuit.is_never_backup",
        "circuit.is_sheddable",
        "circuit.measures_outside_panel",
        "ctl.dps_target",
        "ctl.priority_target",
        "panel.publishes_shared_meters",
        "panel.publishes_solar_roles",
        "panel.structure_fingerprint",
        "pv.device_id",
        "pv.node_id",
        "pv_inverter.device_id",
        "pv_inverter.node_id",
    }
)
"""The MAIN 32 derivations these captures need as well."""

_NO_RELAY = (
    "circuits.build_circuit: a device that declares no switch node has no relay, "
    "so it is not controllable, not sheddable and not always on"
)
_STR_SENTINEL = "pre-existing str sentinel; type question deferred past 3.8.0"

_DERIVATIONS: Final = (
    *(derivation for derivation in MAIN32_RULES.derivations if derivation.family in _SHARED),
    Derivation("circuit.is_user_controllable", _NO_RELAY, values=(False,)),
    Derivation("circuit.is_sheddable", _NO_RELAY, values=(False,)),
    Derivation("circuit.always_on", _NO_RELAY, values=(False,)),
    Derivation(
        "panel.dominant_power_source",
        "panel.resolve_dominant_power_source: with no MID, GRID is an elimination, since nothing else can form the grid",
        values=("GRID",),
    ),
    Derivation(
        "panel.dsm_state",
        "panel.resolve_islanding_state: with no MID, on-grid is the same elimination, since nothing can island the panel",
        values=("DSM_ON_GRID",),
    ),
    Derivation(
        "panel.current_run_config",
        "panel.resolve_islanding_state: with no MID, on-grid is the same elimination, since nothing can island the panel",
        values=("PANEL_ON_GRID",),
    ),
    Derivation(
        "circuit.relay_state",
        f"{_STR_SENTINEL}: circuits.build_circuit reads UNKNOWN where the device publishes no switch/relay",
        values=("UNKNOWN",),
    ),
    Derivation(
        "circuit.relay_requester",
        f"{_STR_SENTINEL}: circuits.build_circuit reads UNKNOWN where the device publishes no switch/relay-requester",
        values=("UNKNOWN",),
    ),
    Derivation(
        "circuit.priority",
        f"{_STR_SENTINEL}: circuits.build_circuit reads UNKNOWN where the device publishes no load-shed/priority",
        values=("UNKNOWN",),
    ),
    Derivation(
        "panel.main_relay_state",
        f"{_STR_SENTINEL}: panel.PanelFields reads UNKNOWN while status/relay is unpublished",
        values=("UNKNOWN",),
    ),
)

CAPTURED_RULES: Final = CellRules(transforms=TRANSFORMS, derivations=_DERIVATIONS, drops=DROPS, deferred={})
"""What every capture's rules start from: `captured_rules` adds what a capture's own shape needs."""


# --- the upstream lugs' link status ----------------------------------------

LUGS_LINK_STATUS: Final = RowKey("lugs-upstream", "connection/fed-by-device-status")


def upstream_lugs_link(tree: CaptureTree) -> tuple[str | None, str | None] | None:
    """The upstream lugs' valued `(fed-by-device-id, fed-by-device-status)`, or None with no upstream lugs.

    The lugs are recognised as the harness names their role: a lugs-typed device
    whose `info/direction` reads `upstream`.
    """
    for device_id, device in tree.devices.items():
        direction = (tree.value(device_id, "info/direction") or "").strip().lower()
        if device.device_type.startswith(TYPE_LUGS) and direction == "upstream":
            return (
                tree.value(device_id, "connection/fed-by-device-id"),
                tree.value(device_id, LUGS_LINK_STATUS.node_property),
            )
    return None


def _link_status_reaches_nothing(tree: CaptureTree) -> bool:
    """The upstream lugs value their link status, and their source is no battery in the tree.

    `devices.connection_status_for` reads the status for the battery the lugs name
    as their source; the status of a link to anything else reaches no snapshot
    field (`MAIN32_RULES.deferred`).
    """
    link = upstream_lugs_link(tree)
    if link is None or link[1] is None:
        return False
    source = link[0]
    return not (source and source in tree.devices and tree.device_type(source) == TYPE_BESS)


# --- several inverters ------------------------------------------------------

_VENDOR: Final = RowKey("pv", "info/vendor-name")
_MODEL: Final = RowKey("pv", "info/model")
_SERIAL: Final = RowKey("pv", "info/serial-number")
_FIRMWARE: Final = RowKey("pv", "info/firmware-version")
_NOMINAL_POWER: Final = RowKey("pv", "info/nominal-power")

_AGGREGATE: Final = "snapshot._pv_for (several inverters)"


def _label(raw: str | None) -> str | None:
    """`devices.build_pv` reads an unpublished or empty label as None."""
    return raw or None


def _size(raw: str | None) -> float | None:
    """`panel.number` reads an unpublished, empty or unparseable size as None."""
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _shared(labels: Sequence[str | None]) -> str | None:
    """The label every inverter shares, else None."""
    distinct = set(labels)
    return distinct.pop() if len(distinct) == 1 else None


def _total(sizes: Sequence[float | None]) -> float | None:
    """The sum of the sizes where every inverter publishes one, else None."""
    published = [size for size in sizes if size is not None]
    return math.fsum(published) if len(published) == len(sizes) else None


def _replacing_one(captured: Sequence[str | None], raw: str) -> list[list[str | None]]:
    """Every inverter's wire value with one of them published as ``raw`` instead, once per inverter.

    The check sees the value one inverter published, not which inverter: the
    aggregate must follow from ``raw`` on one of them and the captured values on
    the rest.
    """
    return [[raw, *(value for other, value in enumerate(captured) if other != index)] for index in range(len(captured))]


def _shared_label(captured: Sequence[str | None]) -> Callable[[str, object], bool]:
    def holds(raw: str, value: object) -> bool:
        return any(value == _shared([_label(wire) for wire in published]) for published in _replacing_one(captured, raw))

    return holds


def _total_size(captured: Sequence[str | None]) -> Callable[[str, object], bool]:
    def holds(raw: str, value: object) -> bool:
        for published in _replacing_one(captured, raw):
            expected = _total([_size(wire) for wire in published])
            if expected is None and value is None:
                return True
            # Summed in another order than the library sums them, so equal within rounding.
            if expected is not None and isinstance(value, float) and math.isclose(value, expected, rel_tol=1e-12):
                return True
        return False

    return holds


def _identifies_none(raw: str, value: object) -> bool:
    """With several inverters `pv` identifies none of them, so no inverter's identity reaches it."""
    return value is None


def _aggregate_transforms(tree: CaptureTree, inverters: Sequence[str]) -> dict[RowKey, dict[str, Transform]]:
    def captured(row: RowKey) -> list[str | None]:
        return [tree.value(inverter, row.node_property) for inverter in inverters]

    aggregate = {
        (_VENDOR, "pv.vendor_name"): Transform(
            TransformKind.DERIVED, f"{_AGGREGATE}: the vendor every inverter shares", holds=_shared_label(captured(_VENDOR))
        ),
        (_MODEL, "pv.model"): Transform(
            TransformKind.DERIVED, f"{_AGGREGATE}: the model every inverter shares", holds=_shared_label(captured(_MODEL))
        ),
        (_NOMINAL_POWER, "pv.nameplate_capacity_w"): Transform(
            TransformKind.DERIVED,
            f"{_AGGREGATE}: the sum where every inverter publishes a size",
            holds=_total_size(captured(_NOMINAL_POWER)),
        ),
        (_SERIAL, "pv.serial_number"): Transform(
            TransformKind.DERIVED, f"{_AGGREGATE}: no inverter's serial", holds=_identifies_none
        ),
        (_FIRMWARE, "pv.software_version"): Transform(
            TransformKind.DERIVED, f"{_AGGREGATE}: no inverter's firmware", holds=_identifies_none
        ),
    }
    transforms = {key: dict(by_family) for key, by_family in TRANSFORMS.items()}
    for (key, family_name), transform in aggregate.items():
        assert family_name in transforms[key], f"{key} has no {family_name} transform to describe as the aggregate"
        transforms[key][family_name] = transform
    return transforms


def captured_rules(tree: CaptureTree) -> CellRules:
    """The rules for one capture, from `CAPTURED_RULES` and what the capture's tree declares.

    `pv` is the aggregate where the tree declares several inverters, and the
    upstream lugs' link status is deferred only where it reaches nothing.
    """
    inverters = [device_id for device_id in tree.devices if tree.device_type(device_id) == TYPE_PV]
    deferred = {LUGS_LINK_STATUS: MAIN32_RULES.deferred[LUGS_LINK_STATUS]} if _link_status_reaches_nothing(tree) else {}
    return CellRules(
        transforms=_aggregate_transforms(tree, inverters) if len(inverters) > 1 else CAPTURED_RULES.transforms,
        derivations=CAPTURED_RULES.derivations,
        drops=CAPTURED_RULES.drops,
        deferred=deferred,
    )

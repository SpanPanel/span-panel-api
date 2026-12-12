"""Assemble a ``SpanPanelSnapshot`` from a discovered v1.0 device tree.

Sorting the tree into roles is the one job here, and it is done by **declared
device type**, never by device id. The reference tree's ids (``bess``, ``pv``,
``lugs-upstream``) are the simulator's naming; real firmware uses whatever it
likes, and the type string is what the schema defines.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from span_panel_api.models import ExtensionSubject, SpanBatterySnapshot, SpanPanelSnapshot, SpanPVSnapshot
from span_panel_api_schema_1.adoption import build_adopted_devices
from span_panel_api_schema_1.circuits import build_circuit
from span_panel_api_schema_1.const import (
    NODE_CONNECTION,
    NODE_INFO,
    NODE_METER,
    PROP_FEEDS_DEVICE_ID,
    PROP_FEEDS_ROLE,
    PROP_MODEL,
    PROP_SERIAL_NUMBER,
    PROP_SHARED_WITH_DEVICE_IDS,
    TYPE_BESS,
    TYPE_CIRCUIT,
    TYPE_EVSE,
    TYPE_INVERTER,
    TYPE_LUGS,
    TYPE_MID,
    TYPE_PV,
)
from span_panel_api_schema_1.description import declares_class, device_type, node_properties
from span_panel_api_schema_1.devices import (
    battery_keys,
    build_battery,
    build_evse,
    build_mid,
    build_pv,
    feed_circuit_ids,
    feed_connection_statuses,
    pv_inverter_key,
    unit_counts,
)
from span_panel_api_schema_1.extension import build_extension_properties
from span_panel_api_schema_1.field_metadata import addressed_rows
from span_panel_api_schema_1.panel import (
    PanelFields,
    build_pcs,
    device_display_name,
    find_lugs,
    panel_positions,
    panel_size_from_model,
    resolve_dominant_power_source,
    resolve_dsm_state,
    resolve_grid_islandable,
    resolve_islanding_state,
    resolve_run_config,
    text,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ebus_sdk.homie import DiscoveredDevice


class TreeRoles:
    """The tree sorted into the roles a snapshot needs.

    Each role takes its class and every subtype of it (`declares_class`),
    because firmware may declare either the base ``…device.lugs`` type with a
    ``direction`` property or a subtyped ``…device.lugs.upstream`` — the flat
    adapter already had to handle both conventions for lugs, and the same
    hierarchy applies to every class here. Matching the others by exact type
    left a subtype read by no role, while adoption, which honours the
    hierarchy, declined it as modelled (#228).
    """

    def __init__(self, devices: list[DiscoveredDevice]) -> None:
        self.circuits: list[DiscoveredDevice] = []
        self.lugs: list[DiscoveredDevice] = []
        self.evse: list[DiscoveredDevice] = []
        # Every battery, in tree order. The first is the one this role kept
        # when it kept only one, so it is the legacy battery.
        self.bess: list[DiscoveredDevice] = []
        # Every inverter, in tree order. From r202639 each commissioned inverter
        # is its own device; earlier firmware published one. None of them is
        # primary.
        self.pvs: list[DiscoveredDevice] = []
        self.mid: DiscoveredDevice | None = None

        for device in devices:
            declared = device_type(device)
            if declares_class(declared, TYPE_CIRCUIT):
                self.circuits.append(device)
            elif declares_class(declared, TYPE_LUGS):
                self.lugs.append(device)
            elif declares_class(declared, TYPE_EVSE):
                self.evse.append(device)
            elif declares_class(declared, TYPE_BESS):
                self.bess.append(device)
            elif declares_class(declared, TYPE_PV):
                self.pvs.append(device)
            elif declares_class(declared, TYPE_MID) and self.mid is None:
                self.mid = device


def _pv_for(inverters: Sequence[SpanPVSnapshot]) -> SpanPVSnapshot:
    """`SpanPanelSnapshot.pv`: the lone inverter, or the inverters together.

    No inverter stands for the others. With several, `pv` identifies none of
    them -- no device id, key, serial, firmware, feeding circuit or position --
    and carries only what describes them together: the vendor and model where
    every inverter shares one, the sum of their installed DC sizes where every
    inverter publishes one, and their link as a three-valued AND (down if any
    is reported down, up if every one is reported up, unknown otherwise).
    Independent of order.
    """
    if not inverters:
        return SpanPVSnapshot()
    if len(inverters) == 1:
        return inverters[0]
    vendors = {inverter.vendor_name for inverter in inverters}
    models = {inverter.model for inverter in inverters}
    nameplates = [inverter.nameplate_capacity_w for inverter in inverters if inverter.nameplate_capacity_w is not None]
    links = [inverter.connected for inverter in inverters]
    connected: bool | None = None
    if any(link is False for link in links):
        connected = False
    elif all(link is True for link in links):
        connected = True
    return SpanPVSnapshot(
        vendor_name=vendors.pop() if len(vendors) == 1 else None,
        model=models.pop() if len(models) == 1 else None,
        nameplate_capacity_w=sum(nameplates) if len(nameplates) == len(inverters) else None,
        connected=connected,
    )


def _battery_for(batteries: Sequence[SpanBatterySnapshot]) -> SpanBatterySnapshot:
    """`SpanPanelSnapshot.battery`: the lone battery, or the batteries together.

    With none, the record marked absent. With several, `battery` identifies
    none of them -- no key, device id, serial, part number, firmware, power,
    communication state, feeding circuit or unit count -- and carries what
    describes them together, under `_pv_for`'s rules: the vendor and model
    where every battery shares one, the sum of their nameplate capacities where
    every battery publishes one, and their link as a three-valued AND. Their
    stored energy is summed under the same all-or-nothing rule, and their state
    of charge is that sum over the summed nameplate capacity, as a percentage,
    where every battery publishes both and the capacity is above zero
    (`capabilities/info.md` states the percentage against the nameplate).
    Independent of order.
    """
    if not batteries:
        return SpanBatterySnapshot(present=False)
    if len(batteries) == 1:
        return batteries[0]
    vendors = {battery.vendor_name for battery in batteries}
    models = {battery.model for battery in batteries}
    nameplates = [battery.nameplate_capacity_kwh for battery in batteries if battery.nameplate_capacity_kwh is not None]
    energies = [battery.soe_kwh for battery in batteries if battery.soe_kwh is not None]
    links = [battery.connected for battery in batteries]
    connected: bool | None = None
    if any(link is False for link in links):
        connected = False
    elif all(link is True for link in links):
        connected = True
    nameplate = math.fsum(nameplates) if len(nameplates) == len(batteries) else None
    stored = math.fsum(energies) if len(energies) == len(batteries) else None
    return SpanBatterySnapshot(
        vendor_name=vendors.pop() if len(vendors) == 1 else None,
        model=models.pop() if len(models) == 1 else None,
        nameplate_capacity_kwh=nameplate,
        soe_kwh=stored,
        soe_percentage=(
            stored / nameplate * 100.0 if stored is not None and nameplate is not None and nameplate > 0 else None
        ),
        connected=connected,
        present=True,
    )


def build_snapshot(
    panel: DiscoveredDevice, children: list[DiscoveredDevice], *, structure_fingerprint: str | None = None
) -> SpanPanelSnapshot:
    """Build a full snapshot from the panel and its descendants.

    `structure_fingerprint` is carried through as given: the adapter digests
    the tree when it changes, not once per snapshot (see `fingerprint.py`).
    """
    roles = TreeRoles(children)
    upstream = find_lugs(roles.lugs, upstream=True)
    downstream = find_lugs(roles.lugs, upstream=False)
    fields = PanelFields(panel=panel, upstream_lugs=upstream, downstream_lugs=downstream, mid=roles.mid)

    feeds = feed_circuit_ids(roles.circuits)
    # The other half of the same circuit-side records: which DER each circuit
    # feeds, and what the enclosure says about the link to it. Read once here
    # and handed to whichever DER it names, exactly as `feeds` is.
    feed_statuses = feed_connection_statuses(roles.circuits)
    # A DER's device type decides how its feeding circuit is labelled, so the
    # circuit inherits it — matching the flat adapter, where the same circuit
    # reports device_type "pv" rather than "circuit". Every inverter's circuit,
    # however many are commissioned: a PV circuit left labeled "circuit" is
    # read as a load, with its power in the opposite sign. Read from the
    # circuit side rather than through `feeds`, which keeps one circuit per
    # DER: every circuit of a DER fed by several carries its power.
    kind_by_der = {device.device_id: "pv" for device in roles.pvs} | {device.device_id: "evse" for device in roles.evse}
    der_type_by_circuit = {
        circuit.device_id: kind
        for circuit in roles.circuits
        if (kind := kind_by_der.get(text(circuit, NODE_CONNECTION, PROP_FEEDS_DEVICE_ID)))
    }

    circuits = {}
    # Paired with their snapshot key as they are built, for `extension.py`. The
    # key a multi-instance subject carries has to be the one the snapshot map
    # uses, and this loop is where a circuit's is decided -- deriving it a
    # second time downstream would be a second implementation free to drift.
    circuit_subjects: list[tuple[DiscoveredDevice, ExtensionSubject]] = []
    circuit_ids = frozenset(circuit.device_id for circuit in roles.circuits)
    for circuit in roles.circuits:
        snapshot = build_circuit(
            circuit, device_type=der_type_by_circuit.get(circuit.device_id, "circuit"), circuit_ids=circuit_ids
        )
        circuits[snapshot.circuit_id] = snapshot
        circuit_subjects.append((circuit, ExtensionSubject(kind="circuit", instance_key=snapshot.circuit_id)))

    # An unknown model yields size 0 rather than a guessed total.
    panel_size = panel_size_from_model(text(panel, NODE_INFO, PROP_MODEL))
    first_position, last_position = panel_positions(
        fields.model, (tab for circuit in circuits.values() for tab in circuit.tabs)
    )

    # Owners are every device that can claim a DER through a `connection` node.
    owners = [*roles.lugs, *roles.circuits, panel]
    # How many units stand behind each DER, from the one circuit or lugs
    # connection that names it. Read once, like `feeds`, and handed to every
    # battery and inverter.
    counts = unit_counts(roles.circuits, roles.lugs)

    # Grid answers are read from the MID rather than derived, per the recorded
    # decision. `device_types` resolves `grid-forming-entity` to a device class, which
    # is what makes PANEL_BACKUP distinguishable from PANEL_OFF_GRID authoritatively
    # instead of guessed from a power source the way flat had to.
    device_types = {device.device_id: device_type(device) for device in children}
    device_names = {device.device_id: name for device in children if (name := device_display_name(device)) is not None}
    inverters = [device for device in children if declares_class(device_type(device), TYPE_INVERTER)]
    islanding = resolve_islanding_state(roles.mid, panel)

    # Vendor extensions on devices this adapter *does* model. The pairing is
    # built here, where each subject's snapshot key is already decided: the
    # singletons key on nothing, the EVSEs on the harmonised key their snapshot
    # map uses, the circuits on the ids collected above.
    evse_subjects = [
        (device, ExtensionSubject(kind="evse", instance_key=key)) for device, key in harmonised_evse_keys(roles.evse).items()
    ]
    # **Lugs are their own subject, keyed by direction.** Pairing both with the
    # `panel` subject makes the subject non-unique: a consumer keys an identity on
    # `(kind, instance_key, node/property)`, and the two lugs devices run the
    # same firmware, so a vendor extension on one is the *expected* case of a
    # vendor extension on both -- two wire addresses collapsing onto one
    # identity, with whichever sorted first winning. `find_lugs` matches
    # direction rather than device id for the reason it documents, and the same
    # reasoning keys the subject: ids in the reference tree are the simulator's
    # naming, while `info/direction` is what the schema defines. A lugs device
    # declaring no direction is left unpaired rather than keyed on something
    # unstable -- its properties stay in discovery, which is where an
    # unidentifiable device belongs.
    lugs_subjects = [
        (device, ExtensionSubject(kind="lugs", instance_key=key))
        for key, device in (("upstream", upstream), ("downstream", downstream))
        if device is not None
    ]
    singleton_subjects = [
        (device, ExtensionSubject(kind=kind))
        for kind, device in (
            ("panel", panel),
            *((("battery", roles.bess[0]),) if len(roles.bess) == 1 else ()),
            ("mid", roles.mid),
            *((("pv", roles.pvs[0]),) if len(roles.pvs) == 1 else ()),
        )
        if device is not None
    ]
    # One inverter keeps the singleton `pv` subject it always had. With more
    # than one, each inverter is its own subject keyed like `pv_inverters`, so
    # no inverter's vendor properties are filed under another's.
    pv_subjects = (
        [(device, ExtensionSubject(kind="pv", instance_key=pv_inverter_key(device, feeds))) for device in roles.pvs]
        if len(roles.pvs) > 1
        else []
    )
    pv_inverters = {
        pv_inverter_key(device, feeds): build_pv(
            device, feeds, upstream, downstream, feed_statuses=feed_statuses, counts=counts
        )
        for device in roles.pvs
    }
    # Every battery, keyed as `battery_keys` decides. One battery keeps the
    # singleton `battery` subject it always had; with more than one, each is
    # its own subject keyed like `batteries`, as the inverters are.
    keys = battery_keys(roles.bess, feeds)
    battery_subjects = (
        [(device, ExtensionSubject(kind="battery", instance_key=keys[device.device_id])) for device in roles.bess]
        if len(roles.bess) > 1
        else []
    )
    batteries = {
        keys[device.device_id]: build_battery(
            device,
            owners,
            key=keys[device.device_id],
            counts=counts,
            feeds=feeds,
            feed_statuses=feed_statuses,
            firmware_version=fields.firmware_version,
            power_flow_battery=fields.power_flow_battery,
        )
        for device in roles.bess
    }

    extension_properties = build_extension_properties(
        [*singleton_subjects, *battery_subjects, *pv_subjects, *lugs_subjects, *evse_subjects, *circuit_subjects],
        addressed_rows(children),
    )

    return SpanPanelSnapshot(
        serial_number=fields.serial_number,
        firmware_version=fields.firmware_version,
        main_relay_state=fields.main_relay_state,
        instant_grid_power_w=fields.instant_grid_power_w,
        lugs_at_service_entrance=fields.lugs_at_service_entrance,
        feedthrough_feeds_role=fields.feedthrough_feeds_role,
        lugs_fed_by_device_type=fields.lugs_fed_by_device_type,
        data_model_version=fields.data_model_version,
        feedthrough_power_w=fields.feedthrough_power_w,
        main_meter_energy_consumed_wh=fields.main_meter_energy_consumed_wh,
        main_meter_energy_produced_wh=fields.main_meter_energy_produced_wh,
        feedthrough_energy_consumed_wh=fields.feedthrough_energy_consumed_wh,
        feedthrough_energy_produced_wh=fields.feedthrough_energy_produced_wh,
        # Read, not derived. Flat had to infer both from `dominant-power-source`
        # plus grid power because nothing stated them; v1.0 states them on the MID,
        # so the multi-signal heuristic is gone, and a panel with no MID is on-grid
        # by elimination. The user-visible value set is unchanged.
        dsm_state=resolve_dsm_state(islanding),
        current_run_config=resolve_run_config(roles.mid, islanding, device_types),
        door_state=fields.door_state,
        # The panel publishes no proximity property, and being connected and
        # ready is not one, so the snapshot does not know.
        proximity_proven=None,
        # No device publishes an uptime, and this adapter keeps no readiness
        # clock of its own to measure one from.
        uptime_s=None,
        eth0_link=fields.eth0_link,
        wlan_link=fields.wlan_link,
        wwan_link=fields.wwan_link,
        panel_size=panel_size,
        dominant_power_source=resolve_dominant_power_source(roles.mid, device_types),
        grid_state=fields.grid_state,
        grid_islandable=resolve_grid_islandable(inverters),
        l1_voltage=fields.l1_voltage,
        l2_voltage=fields.l2_voltage,
        main_breaker_rating_a=fields.main_breaker_rating_a,
        wifi_ssid=fields.wifi_ssid,
        vendor_cloud=fields.vendor_cloud,
        vendor_name=fields.vendor_name,
        model=fields.model,
        hardware_version=fields.hardware_version,
        busbar_current_a=fields.busbar_current_a,
        frequency_hz=fields.frequency_hz,
        upstream_protection_rating_a=fields.upstream_protection_rating_a,
        service_rating_a=fields.service_rating_a,
        first_position=first_position,
        last_position=last_position,
        publishes_solar_roles=any(
            PROP_FEEDS_ROLE in node_properties(circuit, NODE_CONNECTION) for circuit in roles.circuits
        ),
        publishes_shared_meters=any(
            PROP_SHARED_WITH_DEVICE_IDS in node_properties(circuit, NODE_METER) for circuit in roles.circuits
        ),
        shed_policy=fields.shed_policy,
        shed_policy_algorithm=fields.shed_policy_algorithm,
        shed_soc_threshold_shed_percent=fields.shed_soc_threshold_shed_percent,
        shed_soc_threshold_release_percent=fields.shed_soc_threshold_release_percent,
        power_flow_pv=fields.power_flow_pv,
        power_flow_battery=fields.power_flow_battery,
        power_flow_grid=fields.power_flow_grid,
        power_flow_site=fields.power_flow_site,
        shed_time_to_priority_shed_min=fields.shed_time_to_priority_shed_min,
        shed_total_time_remaining_min=fields.shed_total_time_remaining_min,
        shed_full_charge_time_to_priority_shed_min=fields.shed_full_charge_time_to_priority_shed_min,
        shed_full_charge_total_time_remaining_min=fields.shed_full_charge_total_time_remaining_min,
        shed_forecast_confidence=fields.shed_forecast_confidence,
        upstream_l1_current_a=fields.upstream_l1_current_a,
        upstream_l2_current_a=fields.upstream_l2_current_a,
        downstream_l1_current_a=fields.downstream_l1_current_a,
        downstream_l2_current_a=fields.downstream_l2_current_a,
        circuits=circuits,
        battery=_battery_for(list(batteries.values())),
        pv=_pv_for(list(pv_inverters.values())),
        pv_inverters=pv_inverters,
        batteries=batteries,
        # The first battery in tree order: the one `TreeRoles.bess` kept when it
        # kept only one, so a consumer that showed one battery can stay on it.
        legacy_battery_key=keys[roles.bess[0].device_id] if roles.bess else None,
        mid=build_mid(roles.mid, device_names),
        # Gated on the node being declared, not on any value: every limit this
        # capability publishes is legally `0.0`, so there is no reading that can
        # distinguish a switched-off PCS from an absent one. See `build_pcs`.
        pcs=build_pcs(panel),
        # Every child whose type nothing above sorts into a role. Built from the
        # same `children` the roles were sorted from, so a type dropping out of
        # `TreeRoles` surfaces here rather than vanishing from both.
        adopted_devices=build_adopted_devices(children),
        extension_properties=extension_properties,
        structure_fingerprint=structure_fingerprint,
        evse={
            key: build_evse(device, feeds, node_id=key, feed_statuses=feed_statuses)
            for device, key in harmonised_evse_keys(roles.evse).items()
        },
    )


def harmonised_evse_keys(evse_devices: Sequence[DiscoveredDevice]) -> dict[DiscoveredDevice, str]:
    """Key each EVSE by its serial, which is what flat firmware keys it by.

    Public because the command topics need the inverse of it: a caller holds a
    snapshot key and the wire is addressed by device id, and rebuilding that
    correspondence anywhere else is how a control ends up writing to the wrong
    charger.

    **This library is the harmonisation layer.** The integration builds an EVSE
    entity's `unique_id` and its device-registry `identifiers` from what it finds
    here, so a key that changes between schemas orphans a user's charger and stands a
    duplicate up beside it. Presenting the same handle for the same physical device is
    this seam's job, not the integration's.

    On real flat firmware the EVSE **node id is the Drive's serial**. Confirmed on a
    live panel in SpanPanel/span#214: the reporter's topic is
    `ebus/5/<panel-serial>/<drive-serial>`, their diagnostics show the snapshot keyed
    `"evse": {"<drive-serial>": ...}`, and the whole thread turns on that node id being
    what the `unique_id` is built from. The flat adapter, retired in 3.11.0, wrote
    `result[node_id]` verbatim, so against firmware it was serial-keyed without
    knowing it.

    v1.0 names the same device `<panel>-<serial>`, the proxied form, so stripping to
    the serial reproduces flat's key exactly. The proxy model prescribes the same
    thing independently: `devices/proxy.md` says a proxied device id is *not* stable
    across the proxy-to-native transition, and that "consumers that need
    cross-transition stable identity use `info/serial-number`".

    **The flat simulator does not do this**, and it briefly cost us the wrong design.
    It names EVSE nodes `evse` / `evse-2` -- positional slots no panel publishes --
    which made this look like an ordering problem, needing a rule to reconstruct
    firmware's enumeration and needing SPAN to confirm that rule. There was no
    ordering problem; there was an unfaithful fixture.

    A device with no serial keeps its v1.0 device id. Inventing an ordinal is the
    thing this function exists to avoid, and an unkeyable EVSE is better left
    obviously distinct than quietly merged with another.
    """
    return {device: (text(device, NODE_INFO, PROP_SERIAL_NUMBER) or device.device_id) for device in evse_devices}

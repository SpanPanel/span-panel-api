"""Wire vocabulary for the parent/child schema (data-model-version 1.x).

Every name here is a v1.0 device class, capability node, or property id. Nothing
in this module is shared with the flat schema: v1.0 moved each property from a
node on one device to a capability node on its own device, so even names that
look unchanged are addressed differently.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

# -- Device classes ---------------------------------------------------------

DEVICE_TYPE_PREFIX = "energy.ebus.device."
"""The common stem every eBus device type in this vocabulary carries.

Stripped when a type has to be *named* rather than matched — the discovery
namespace's ``{device type}/{node}/{property}`` rows, which a maintainer reads
beside a capability catalog and a gap inventory that both spell the type short.
Matching still uses the full strings below, because a subtype check has to see
the whole type.
"""

TYPE_PANEL = "energy.ebus.device.distribution-enclosure"
TYPE_CIRCUIT = "energy.ebus.device.circuit"
TYPE_BESS = "energy.ebus.device.bess"
TYPE_PV = "energy.ebus.device.pv"
TYPE_EVSE = "energy.ebus.device.evse"
TYPE_MID = "energy.ebus.device.mid"
# BESS model 0.14 decomposes a BESS into child roles; grid-forming belongs to the
# inverter, so "can this panel island" becomes "can any inverter here form a grid".
TYPE_INVERTER = "energy.ebus.device.inverter"
TYPE_LUGS = "energy.ebus.device.lugs"

# -- Capability nodes -------------------------------------------------------

NODE_BREAKER = "breaker"
NODE_CONNECTION = "connection"

# The `connection` node's four property names. Here rather than in `devices`,
# which is where they started, because `panel` reads one of them and `devices`
# imports `panel` -- so the constant has to live below both of them.
PROP_FEEDS_DEVICE_ID = "feeds-device-id"
PROP_FEEDS_DEVICE_STATUS = "feeds-device-status"
PROP_FEEDS_ROLE = "feeds-role"
PROP_SHARED_WITH_DEVICE_IDS = "shared-with-device-ids"
PROP_OVERCURRENT_PROTECTION = "overcurrent-protection"
PROP_SERVICE_RATING = "service-rating"
PROP_BUSBAR_CURRENT = "busbar-current"
PROP_FREQUENCY = "frequency"
PROP_NOMINAL_VOLTAGE = "nominal-voltage"
PROP_PROTECTION_FUNCTIONS = "protection-functions"

SITE_PROPERTIES: Final[frozenset[str]] = frozenset(
    {
        "address-lines",
        "locality",
        "region",
        "country-code",
        "latitude",
        "longitude",
        "utility-meter-serial-number",
    }
)
"""Property ids that say where a panel is installed, which never become a reading.

Skipped by `extension` and `adoption` on whatever node a device declares them.
Where the panel declares them, under `info` beside the site's `info/name`, the
identity node is skipped as a whole already; this holds if a device declares
them anywhere else. They stay discovery rows, which carry no values.
"""
PROP_FED_BY_DEVICE_ID = "fed-by-device-id"
PROP_FED_BY_DEVICE_STATUS = "fed-by-device-status"
PROP_FED_BY_DEVICE_TYPE = "fed-by-device-type"
# How many physical units stand behind the device a connection names, on a
# circuit's or lugs device's `connection` node.
PROP_COUNT = "count"
NODE_DOOR = "door"
NODE_GRID = "grid"
NODE_INFO = "info"
NODE_LOAD_SHED = "load-shed"
NODE_METER = "meter"
NODE_PCS = "pcs"
NODE_POWER_FLOWS = "power-flows"
NODE_SHED = "shed"
# `energy.ebus.capability.shed-forecast` 0.1 -- the enclosure's backup-planning
# estimates. A separate node from `shed`, which carries the policy and the
# asserted islanding state: `shed` says what the panel will do, `shed-forecast`
# says when. Present only where the enclosure publishes it, so every consumer of
# these fields gates on the node rather than defaulting.
NODE_SHED_FORECAST = "shed-forecast"
NODE_GRID_FORMING = "grid-forming"
NODE_SOC = "soc"
NODE_STATUS = "status"
NODE_SWITCH = "switch"

# -- Properties -------------------------------------------------------------

PROP_ACTIVE_POWER = "active-power"
PROP_CURRENT = "current"
PROP_EXPORTED_ENERGY = "exported-energy"
PROP_IMPORTED_ENERGY = "imported-energy"
PROP_NAME = "name"
PROP_POLES = "poles"
PROP_PRIORITY = "priority"
PROP_RATING = "rating"
PROP_RELAY = "relay"
PROP_RELAY_CONTROLLABLE = "relay-controllable"
PROP_RELAY_REQUESTER = "relay-requester"
PROP_SPACES = "spaces"
# A circuit's labels, from its `info` node: comma-separated lists of what it
# serves and where, and whether it was commissioned for a single load.
PROP_TAGS = "tags"
PROP_LOCATIONS = "locations"
PROP_DEDICATED = "dedicated"
# Whether the enclosure hosts a circuit in a breaker space or only measures it.
PROP_CONNECTION_POINT = "connection-point"

# shed node
PROP_ASSERTED_ISLANDING_STATE = "asserted-islanding-state"
# The shed algorithm and its parameters, as a `json` property whose Homie
# `$format` is the JSON Schema the document conforms to. The schema is versioned
# in its own `$id` (`soc-priority.v1`), which is what lets a publisher ship a
# different algorithm without breaking a reader that pins this one: the document
# names the algorithm it used, so an unrecognised one degrades to the raw string
# rather than to a misread threshold.
PROP_POLICY = "policy"
SHED_POLICY_SOC_PRIORITY_V1 = "soc-priority.v1"

# pcs node. `energy.ebus.capability.pcs` 0.3 publishes two disjoint property
# sets under one node type: the enclosure runs the arbitration and publishes the
# *system* surface, while a circuit publishes only its *participation*. Same
# capability, different publishers — the same split `meter` makes between the
# panel, a circuit and a lugs device.
PROP_ENABLED = "enabled"
PROP_ACTIVE = "active"
PROP_IMPORT_LIMIT = "import-limit"
PROP_BINDING_CONSTRAINT = "binding-constraint"
PROP_MANAGED = "managed"

# The amps-native constraint classes the enclosure reconciles, in the catalog's
# order. Each publishes the same `{<source>-import-limit, -enablement, -active}`
# triplet, and the catalog is explicit that "the number and naming of sources is
# not fixed by this spec": a vendor may publish further sources using the same
# shape. A tuple of prefixes rather than twelve constants is what lets the
# reader below be written once per triplet member instead of once per source.
PCS_LIMIT_SOURCES: tuple[str, ...] = ("feed", "operator", "off-grid", "requested")
PCS_LIMIT_SUFFIX = "-import-limit"
PCS_ENABLEMENT_SUFFIX = "-enablement"
PCS_ACTIVE_SUFFIX = "-active"

# shed-forecast node. All four times are `integer` minutes; `confidence` is the
# enum LOW/MEDIUM/HIGH qualifying them. The `full-charge-*` pair answers the
# hypothetical "if the BESS were full", so it is a capability figure rather than
# a live countdown and moves only when the installation does.
PROP_TIME_TO_PRIORITY_SHED = "time-to-priority-shed"
PROP_TOTAL_TIME_REMAINING = "total-time-remaining"
PROP_FULL_CHARGE_TIME_TO_PRIORITY_SHED = "full-charge-time-to-priority-shed"
PROP_FULL_CHARGE_TOTAL_TIME_REMAINING = "full-charge-total-time-remaining"
PROP_CONFIDENCE = "confidence"
# `energy.ebus.capability.grid-forming` 0.1: "Static hardware capability: does this
# inverter support grid-forming operation at all?" -- the same *kind* of statement
# flat's `grid-islandable` made, and a MUST on the capability.
PROP_CAPABLE = "capable"
PROP_GRID_FORMING_ENTITY = "grid-forming-entity"

# Panel-level
PROP_DATA_MODEL_VERSION = "data-model-version"
PROP_FIRMWARE_VERSION = "firmware-version"
PROP_SERIAL_NUMBER = "serial-number"
PROP_STATE = "state"
PROP_VOLTAGE_A = "voltage-a"
PROP_VOLTAGE_B = "voltage-b"

# status node
PROP_CLOUD_CONNECTION = "cloud-connection"
PROP_ETHERNET = "ethernet"
PROP_WIFI = "wifi"
# The network the panel is joined to, not whether the radio is up -- `wifi` is
# that. Flat published the pair as `core/wifi` and `core/wifi-ssid` and the
# integration surfaces the SSID as an attribute today, so a v1.0 panel that did
# not read this one lost an attribute on upgrade.
PROP_WIFI_SSID = "wifi-ssid"
# `energy.ebus.capability.status` 0.1: the publisher's view of its own link to
# the device it represents (proxy) or to its backhaul (native). Enum
# OK/DEGRADED/LOST/UNKNOWN. Orthogonal to whether the eBus publisher is reporting
# to *its* consumers, and orthogonal to the enclosure's `connection/*` view of
# the same device -- see `devices.py`'s module docstring.
PROP_COMMUNICATION_STATE = "communication-state"

# -- Values -----------------------------------------------------------------

PRIORITY_NEVER = "NEVER"
PRIORITY_OFF_GRID = "OFF_GRID"
PRIORITY_SOC_THRESHOLD = "SOC_THRESHOLD"
UNKNOWN = "UNKNOWN"
CLOUD_CONNECTED = "CONNECTED"

PROP_MODEL = "model"
PROP_HARDWARE_VERSION = "hardware-version"
PROP_VENDOR_NAME = "vendor-name"

# Topic root. Children are peers of the panel in the topic tree rather than
# nodes beneath it, so a subscription covering the tree spans the domain.
HOMIE_DOMAIN = "ebus"
HOMIE_VERSION = "5"

STATE_READY = "ready"

# Breaker spaces per panel model.
#
# This is the only source of the panel's total size in v1.0. The flat schema
# carried it in the Homie schema's `space` format (`"1:32:1"`, max = 32); its
# successor `info/spaces` is a plain string with no format, and the panel device
# publishes no size property. What v1.0 does publish is `info/model`, a **closed
# enum** — the topic reference, the migration guide, and the panel's own Homie
# `$format` all list exactly these five values — so this is a lookup over a
# defined value set, not an inference from a vendor string.
#
# The *sizes* are ours: neither the SDK nor the published schema states how many
# spaces a model has, only which model names are valid. `panel_model_drift`
# exists because of that split — the panel can tell us a model we have no size
# for, and we would rather say so than guess.
#
# Total size matters beyond a display field: the tree lists only occupied
# positions, so the total is the only way a consumer knows how many positions
# to lay out, empty ones included.
PANEL_SIZE_BY_MODEL: dict[str, int] = {
    "MAIN_16": 16,
    "MLO_24": 24,
    "MAIN_32": 32,
    "MAIN_40": 40,
    "MLO_48": 48,
}

# The first and last breaker position for each model. Keyed like
# `PANEL_SIZE_BY_MODEL`, and like it the numbers are ours: the panel publishes
# only which positions are occupied.
PANEL_POSITIONS_BY_MODEL: Final[Mapping[str, tuple[int, int]]] = {
    "MAIN_16": (9, 24),
    "MLO_24": (1, 24),
    "MAIN_32": (1, 32),
    "MAIN_40": (9, 48),
    "MLO_48": (1, 48),
}

# The Homie attribute that carries what the flat schema published as the
# `never-backup` boolean. v1.0 retires the property and expresses it as
# mutability: a circuit commissioned never-backup has its priority locked, and
# the panel says so by *omitting* `$settable` from `load-shed/priority` —
# Homie 5 defaults it to false, so a conforming publisher emits the attribute
# only where a write is accepted. Read through `description.declared_settable`,
# which is the only thing that interprets it.
ATTR_SETTABLE = "settable"

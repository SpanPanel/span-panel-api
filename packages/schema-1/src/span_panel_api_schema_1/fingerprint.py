"""The structure fingerprint: a digest of which devices a tree holds and what each declares.

Read by a consumer that rebuilds itself when the panel's declared structure
changes, so it has to move with every structural change and never with a value.
Two parts of a `$description` change without the structure changing, and are
left out:

- **`version`** is a millisecond timestamp the panel stamps when it generates
  its descriptions, so every description takes a new one at a restart while
  nothing it declares has changed.
- **`name`**, the device's own, changes when a circuit is renamed. Which devices
  and properties exist stays the same, and the rename reaches a consumer through
  the name itself.

Everything else in a description is declaration and is digested: the type, the
nodes and every property they declare (their own names included), the children,
the parent, the extensions.

The top-level `children` is digested as a set. Homie lists a device's child
device ids in an order that carries no meaning, so a panel may republish them
in another order while declaring the same tree; a list of ids is sorted before
it is digested. A `children` that is not a list of ids is digested as
published, since it cannot be read as a set of them. No other array is
reordered: the order of everything else is the panel's declaration.

Built from content rather than kept as a counter, so the same descriptions give
the same digest in any order, after a reconnect and in a rebuilt adapter.
"""

from __future__ import annotations

from hashlib import blake2b
import json
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ebus_sdk.homie import DiscoveredDevice

_NOT_STRUCTURE: Final = frozenset({"version", "name"})
"""The top-level description members that change without the structure changing."""


def structure_fingerprint(devices: Iterable[DiscoveredDevice]) -> str:
    """The hex digest of the devices' declarations, independent of their order.

    Per device, BLAKE2b over its `$description` as canonical JSON with the
    top-level `version` and `name` removed and a top-level `children` list of
    ids sorted, so that it is digested as a set; then BLAKE2b over the
    `(device_id, device_digest)` pairs, sorted, as canonical JSON.
    """
    pairs = sorted((device.device_id, _device_digest(device)) for device in devices)
    return _digest(pairs)


def _device_digest(device: DiscoveredDevice) -> str:
    """BLAKE2b over one device's declaration: its description without `version` and `name`, `children` as a set.

    `children` is sorted only when it is a list of device ids, every member a
    string; any other `children` is digested as published.
    """
    # The SDK types `description` as None; `or {}` is the narrowing every
    # reader here uses. The adapter digests only a whole tree, where every
    # device has described itself.
    description: dict[str, object] = device.description or {}
    structure = {key: value for key, value in description.items() if key not in _NOT_STRUCTURE}
    children = structure.get("children")
    if isinstance(children, list):
        ids = [child for child in children if isinstance(child, str)]
        if len(ids) == len(children):
            structure["children"] = sorted(ids)
    return _digest(structure)


def _digest(document: object) -> str:
    """BLAKE2b over `document` as canonical JSON: sorted keys, no whitespace."""
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return blake2b(canonical.encode("utf-8")).hexdigest()

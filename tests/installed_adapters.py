"""A second schema adapter, installed the way a real one is, for the tests that need two.

Only one adapter ships (`span-panel-api-schema-1`), and the loader exists so that
another can be added later as its own distribution: discovered by its entry point,
vetted for the members and contract this bootstrap drives, and chosen by the
data-model version the panel reports. Exercising that with one adapter proves
nothing about the second, so these tests install one.

`install_distribution` writes a distribution's metadata (a `.dist-info` holding
`entry_points.txt`) and a module beside it, into a directory the caller puts on
`sys.path`. `importlib.metadata.entry_points` then finds it next to schema-1's own
registration, and the loader is driven unpatched: enumeration, the lazy import of
one key, the member and contract checks, and selection.

The module is a one-line re-export of a class defined here, so the adapter is
typed and checked like the rest of the suite while its import still happens only
when the loader asks for it, which is what lets a test see that resolving one key
leaves the other unimported.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from span_panel_api.protocol import ADAPTER_CONTRACT_VERSION
from span_panel_api_schema_1 import SchemaOneAdapter

ENTRY_POINT_GROUP = "span_panel_api.schema_adapters"
"""The group the loader enumerates, spelled out rather than imported so a rename there fails here."""

NEXT_GENERATION_KEY = "schema_2"
"""The key a data-model version 2.x selects."""

DISTRIBUTION_MODULE = "span_panel_api_test_adapters"
"""The module the installed distribution's entry points name; imported only by the loader."""


class NextGenerationAdapter(SchemaOneAdapter):
    """A parser for a data-model generation after 1.x.

    Reuses schema-1's parsing, since what is under test is how the bootstrap finds,
    vets and picks a parser, not what the parser reads.
    """

    schema_major = NEXT_GENERATION_KEY
    SUPPORTS_DATA_MODEL_VERSIONS: tuple[str, str] = (">=2.0", "<3.0")


class FutureContractAdapter(NextGenerationAdapter):
    """The same parser built for a contract this bootstrap does not speak."""

    ADAPTER_CONTRACT = ADAPTER_CONTRACT_VERSION + 1


MISSING_MEMBER = "circuit_nodes_missing_names"
"""The required member `IncompleteAdapter` lacks."""


def _without_missing_member() -> type:
    """The same parser without one member the bootstrap requires.

    What a mismatched pair looks like: an adapter released before the bootstrap grew
    a member, or after it renamed one. Built by copying every other public member,
    since a subclass cannot remove what it inherits; discovery reads members and
    never constructs a rejected class, so a copy is enough.
    """
    members = {
        name: getattr(NextGenerationAdapter, name)
        for name in dir(NextGenerationAdapter)
        if not name.startswith("__") and name != MISSING_MEMBER
    }
    return type("IncompleteAdapter", (), members)


IncompleteAdapter = _without_missing_member()


def install_distribution(directory: Path, adapters: Mapping[str, str]) -> None:
    """Write a distribution into `directory` that registers `adapters` (entry-point name to class name in this module).

    The caller puts `directory` on `sys.path` and removes it afterwards, and resets
    the loader's cache on both sides, since discovery scans once per process.
    """
    dist_info = directory / "span_panel_api_test_adapters-0.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: span-panel-api-test-adapters\nVersion: 0.0.0\n", encoding="utf-8"
    )
    registrations = "".join(f"{name} = {DISTRIBUTION_MODULE}:{class_name}\n" for name, class_name in adapters.items())
    (dist_info / "entry_points.txt").write_text(f"[{ENTRY_POINT_GROUP}]\n{registrations}", encoding="utf-8")
    exports = ", ".join(f"{class_name} as {class_name}" for class_name in sorted(set(adapters.values())))
    (directory / f"{DISTRIBUTION_MODULE}.py").write_text(f"from installed_adapters import {exports}\n", encoding="utf-8")

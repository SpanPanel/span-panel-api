"""The bootstrap's reference payload: a flat panel's homie schema document.

`tests/fixtures/v2/homie_schema.json` is the response of
`span_panel_api.auth.get_homie_schema()` from a panel on flat firmware, modelled
by `V2HomieSchema`. Dispatch reads its `data_model_version`, absent here, to
decide which adapter parses the panel, and refuses this one: no release of this
library parses the flat schema any more. The bootstrap still reads the document,
because reading it is how a flat panel is recognised. The parent/child device
tree lives in `schema_one`, beside the replay that can interpret it.

Test data, never read on a runtime path: `V2HomieSchema` is constructed from a
live panel response in production.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path

from span_panel_api.models import HomieSchemaTypes

_HOMIE_SCHEMA = Path(__file__).resolve().parent.parent / "fixtures" / "v2" / "homie_schema.json"


def homie_schema() -> Mapping[str, object]:
    """The captured `GET /api/v2/homie/schema` response, parsed.

    Taken from a live 32-space panel on `spanos2/r202603/05`; serial numbers are
    masked. `typesSchemaHash` is `sha256:d347556a07d98f40`.
    """
    document: object = json.loads(_HOMIE_SCHEMA.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise TypeError(f"{_HOMIE_SCHEMA.name} is not a JSON object")
    return document


def homie_schema_types() -> HomieSchemaTypes:
    """The captured schema's `types` map.

    Separate from `homie_schema()` because this is the shape `V2HomieSchema.types`
    takes, so a caller never has to reach into an untyped document to get it.
    """
    types = homie_schema()["types"]
    if not isinstance(types, dict):
        raise TypeError(f"{_HOMIE_SCHEMA.name} has no `types` object")
    return types

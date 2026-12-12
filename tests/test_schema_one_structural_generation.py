"""The schema-1 adapter's `structural_generation`: how often the tree changed shape.

It moves on the events that can change the tree's shape or readiness -- a
device's first `$state`, a change of state, a `$description`, a removal -- and
never on a value. The transport's readiness gate waits for it to hold still.

Driven by PanelBench's recorded start-up stream (`reference_payloads.startup_stream`).
"""

from __future__ import annotations

from reference_payloads.startup_stream import PANEL, retained_replay, startup_stream
from span_panel_api.models import V2HomieSchema
from span_panel_api_schema_1 import SchemaOneAdapter


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _adapter(clock: _Clock) -> SchemaOneAdapter:
    return SchemaOneAdapter(
        PANEL,
        V2HomieSchema(firmware_version="", types_schema_hash="sha256:test", types={}, data_model_version="1.0"),
        clock=clock,
    )


_REPLAY = retained_replay(startup_stream())
_MID = f"{PANEL}-SIM-BESS-32T-TANDEMS-001-mid"


def _replayed() -> SchemaOneAdapter:
    adapter = _adapter(_Clock())
    for message in _REPLAY:
        adapter.handle_message(message.topic, message.payload)
    return adapter


def test_the_generation_moves_on_every_structural_message_of_the_replay_and_on_no_value() -> None:
    """In the broker's order every device is declared before it speaks, so each of its messages reaches the tree."""
    adapter = _adapter(_Clock())
    structural: list[bool] = []
    values: list[bool] = []
    for message in _REPLAY:
        before = adapter.structural_generation()
        adapter.handle_message(message.topic, message.payload)
        moved = adapter.structural_generation() != before
        (structural if message.topic.endswith(("/$state", "/$description")) else values).append(moved)

    assert structural and all(structural)
    assert values and not any(values)


def test_no_value_of_the_live_announcement_moves_the_generation() -> None:
    """Live, a child speaks before its parent declares it; the tree takes those messages when it is declared.

    So the generation moves when the parent's description does, and never on a value.
    """
    adapter = _adapter(_Clock())
    for message in startup_stream():
        before = adapter.structural_generation()
        adapter.handle_message(message.topic, message.payload)
        if not message.topic.endswith(("/$state", "/$description")):
            assert adapter.structural_generation() == before, message.topic
    assert adapter.structural_generation() > 0


def test_a_repeated_state_does_not_move_the_generation() -> None:
    adapter = _replayed()
    before = adapter.structural_generation()
    adapter.handle_message(f"ebus/5/{PANEL}/$state", "ready")
    assert adapter.structural_generation() == before


def test_a_state_change_a_description_and_a_removal_each_move_the_generation() -> None:
    adapter = _replayed()
    mid = _MID
    description = next(m.payload for m in _REPLAY if m.topic == f"ebus/5/{mid}/$description")

    seen = [adapter.structural_generation()]
    adapter.handle_message(f"ebus/5/{mid}/$state", "init")
    seen.append(adapter.structural_generation())
    adapter.handle_message(f"ebus/5/{mid}/$description", description)
    seen.append(adapter.structural_generation())
    adapter.handle_message(f"ebus/5/{mid}/$state", "")
    seen.append(adapter.structural_generation())

    assert len(set(seen)) == len(seen), seen

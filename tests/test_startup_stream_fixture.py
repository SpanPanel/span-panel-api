"""PanelBench's recorded start-up stream is the recording its README describes.

`tests/fixtures/panelbench_startup_stream.json` is replaced whole when it is
re-recorded, never edited. These tests pin it, and hold the facts its README
states and the tests driven by it rely on.
"""

from __future__ import annotations

import json

from reference_payloads.startup_stream import (
    PANEL,
    STREAM_SHA256,
    is_structural,
    retained_replay,
    startup_stream,
    stream_sha256,
)

_STREAM = startup_stream()


def test_the_recording_is_the_one_its_readme_describes() -> None:
    assert stream_sha256() == STREAM_SHA256
    assert len(_STREAM) == 760


def test_the_announcement_comes_first_and_is_structural_only() -> None:
    """Messages 0 to 284 announce the tree; every value comes after them."""
    flags = [is_structural(message) for message in _STREAM]
    assert all(flags[:285])
    assert not any(flags[285:])


def test_the_root_is_ready_at_message_two_declaring_nothing() -> None:
    """The first instant the tree is complete is one with no node and no child."""
    assert [(message.topic, message.payload) for message in _STREAM[:3]] == [
        (f"ebus/5/{PANEL}/$state", "init"),
        (f"ebus/5/{PANEL}/$description", _STREAM[1].payload),
        (f"ebus/5/{PANEL}/$state", "ready"),
    ]
    description: object = json.loads(_STREAM[1].payload)
    assert isinstance(description, dict)
    assert description.get("nodes") == {} and description.get("children") == []


def test_the_retained_replay_ends_with_the_mid_described_before_its_identity() -> None:
    """A broker's replay walks the topic tree, so the MID, created last, comes last."""
    replay = retained_replay(_STREAM)
    topics = [message.topic for message in replay]
    assert len(replay) == 507
    mid = topics[-1].split("/")[2]
    assert mid.endswith("-mid")
    assert all(topic.split("/")[2] == mid for topic in topics[topics.index(f"ebus/5/{mid}/$state") :])
    assert topics.index(f"ebus/5/{mid}/$description") < topics.index(f"ebus/5/{mid}/info/model")

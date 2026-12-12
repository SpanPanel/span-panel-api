"""PanelBench's recorded start-up stream, and the retained replay a broker makes of it.

`tests/fixtures/panelbench_startup_stream.json` holds every publish PanelBench
made while starting one panel, in order (see its README). Two consumers read it:
a client connected while the panel announces its tree live sees the stream as
recorded, and a client connecting later sees the broker's replay of what the
stream left retained, which `retained_replay` derives.
"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import json
from pathlib import Path
from typing import Final, NamedTuple

STREAM_PATH: Final = Path(__file__).resolve().parent.parent / "fixtures" / "panelbench_startup_stream.json"
STREAM_SHA256: Final = "4567f5b3fe8d7d0f1adbbf9e118b6aa5b59b071f4c8c2d7fd9d3205455662627"
"""The recording, pinned: a test built on it is evidence only for the bytes it was written against."""

PANEL: Final = "sim-32t-tandems-001"
"""The recorded panel's serial, synthetic."""


class Message(NamedTuple):
    """One publish: its topic and its payload, as the wire carries them."""

    topic: str
    payload: str


def startup_stream() -> tuple[Message, ...]:
    """Every publish of the recording, in the order PanelBench made them."""
    document: object = json.loads(STREAM_PATH.read_text(encoding="utf-8"))
    if not isinstance(document, list):
        raise TypeError(f"{STREAM_PATH.name} is not a list of messages")
    stream: list[Message] = []
    for entry in document:
        if not isinstance(entry, dict):
            raise TypeError(f"{STREAM_PATH.name} holds an entry that is not a message: {entry!r}")
        topic: object = entry.get("topic")
        payload: object = entry.get("payload")
        if not isinstance(topic, str) or not isinstance(payload, str):
            raise TypeError(f"{STREAM_PATH.name} holds a message without a string topic and payload: {entry!r}")
        stream.append(Message(topic, payload))
    return tuple(stream)


def stream_sha256() -> str:
    return hashlib.sha256(STREAM_PATH.read_bytes()).hexdigest()


def is_structural(message: Message) -> bool:
    """Whether a message announces structure rather than carrying a value."""
    return message.topic.endswith(("/$state", "/$description"))


def retained_replay(stream: Sequence[Message]) -> tuple[Message, ...]:
    """What a broker holding `stream` retained replays to a new subscriber, in its order.

    A pre-order walk of the topic tree, each level's children in the order they
    were first created, each topic carrying the last payload published to it.
    That is mosquitto's order: publishing the recording retained to mosquitto
    2.1.4 and recording a fresh `ebus/5/#` subscriber gave exactly this sequence.
    It replays one device subtree at a time, devices in the order they were first
    announced, so a device announced last is described and valued last.
    """
    last: dict[str, str] = {}
    tree: _Level = {}
    for message in stream:
        level = tree
        for part in message.topic.split("/"):
            level = level.setdefault(part, {})
        last[message.topic] = message.payload
    replay: list[Message] = []
    _walk(tree, "", last, replay)
    return tuple(replay)


type _Level = dict[str, _Level]


def _walk(level: _Level, prefix: str, last: dict[str, str], into: list[Message]) -> None:
    for part, below in level.items():
        topic = f"{prefix}/{part}" if prefix else part
        if topic in last:
            into.append(Message(topic, last[topic]))
        _walk(below, topic, last, into)

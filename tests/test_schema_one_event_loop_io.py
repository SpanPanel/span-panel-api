"""Nothing a connected client asks of the schema-1 adapter does blocking I/O.

`SpanMqttClient` hands every MQTT message to the adapter on the consumer's event
loop, and a consumer reads the masked export, field metadata and snapshots there
as well: Home Assistant's diagnostics call `masked_tree()` from the loop. Home
Assistant wraps a list of blocking calls on its loop and reports each one an
integration makes (`homeassistant.block_async_io`). These tests refuse the same
calls and run that work over every vendored capture.

A read the adapter needs, such as the version an export names as its producer,
belongs where the adapter is imported, which the library does in a thread.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import glob
from http.client import HTTPConnection
import importlib
import os
from pathlib import Path
from ssl import SSLContext
import time
from types import ModuleType
from typing import NoReturn

import pytest

from span_panel_api.mqtt.client import SpanMqttClient

from reference_payloads.captures import CAPTURES, capture_tree
from reference_payloads.schema_one import replay

_BLOCKING_CALLS: tuple[tuple[ModuleType | type, str], ...] = (
    (HTTPConnection, "putrequest"),
    (time, "sleep"),
    (glob, "glob"),
    (glob, "iglob"),
    (os, "walk"),
    (os, "listdir"),
    (os, "scandir"),
    (builtins, "open"),
    (importlib, "import_module"),
    (SSLContext, "load_default_certs"),
    (SSLContext, "load_verify_locations"),
    (SSLContext, "load_cert_chain"),
    (SSLContext, "set_default_verify_paths"),
    (Path, "open"),
    (Path, "read_text"),
    (Path, "read_bytes"),
    (Path, "write_text"),
    (Path, "write_bytes"),
)
"""The calls Home Assistant reports when made on its event loop, as `block_async_io` lists them.

Refused here without the exceptions Home Assistant allows (a `/proc` path, a
`cadata`-only `load_verify_locations`, an import already loaded), since none of
them has a place in reading a tree the adapter already holds.
"""


def _refusal(label: str, made: list[str]) -> Callable[..., NoReturn]:
    """A stand-in for one blocking call, which records that it was made and fails."""

    def refuse(*_args: object, **_kwargs: object) -> NoReturn:
        made.append(label)
        raise AssertionError(f"blocking call on the event loop: {label}")

    return refuse


@contextmanager
def _blocking_calls_refused() -> Iterator[list[str]]:
    """Refuse every call on Home Assistant's list for the block, and yield the record of those made.

    The record is checked as well as the failure, so a call made inside code that
    catches the failure is still reported.
    """
    made: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        for owner, name in _BLOCKING_CALLS:
            patch.setattr(owner, name, _refusal(f"{owner.__name__}.{name}", made))
        yield made


@pytest.mark.parametrize("stem", CAPTURES)
def test_a_connected_panel_is_served_without_blocking_io(stem: str) -> None:
    """The tree's messages, the masked export, field metadata and a snapshot, with every blocking call refused."""
    capture = capture_tree(stem)
    retained = capture.retained()

    with _blocking_calls_refused() as made:
        adapter = replay(retained, capture.root_id)
        client = SpanMqttClient.__new__(SpanMqttClient)
        client._adapter = adapter
        export = client.masked_tree()
        metadata = client.field_metadata
        adapter.build_snapshot()

    assert made == []
    assert export is not None
    assert metadata is not None

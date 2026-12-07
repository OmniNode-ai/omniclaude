# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-27000: every journalled hook event is also kept in the cloud spool while a sender accepts.

The cloud sender (omnimarket node_hook_cloud_send_effect) drains its own spool directory to the
cloud dev batch ingest door. The journal append links each ``hook.event`` record into that spool
when the sender's ``.accepting`` marker is there, so the cloud copy is on disk before the hook
returns and outlives the lab drainer's ack of the journal record.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_LIB_DIR = Path(__file__).resolve().parents[3] / "plugins" / "onex" / "hooks" / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

journal = importlib.import_module("hook_emit_journal")


def _accepting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    spool = tmp_path / "cloud_spool"
    spool.mkdir()
    (spool / journal.CLOUD_SPOOL_ACCEPTING).write_text("direct\n")
    monkeypatch.setenv(journal.CLOUD_SPOOL_ENV, str(spool))
    return spool


def _records(directory: Path) -> list[Path]:
    return sorted(
        p
        for p in directory.iterdir()
        if p.name.endswith(".json") and not p.name.startswith(".")
    )


def test_hook_event_is_kept_in_the_cloud_spool_byte_for_byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = _accepting(tmp_path, monkeypatch)
    jdir = tmp_path / "journal"
    out = journal.append(
        jdir,
        event_type="hook.event",
        payload={"event_id": "e-1", "payload": {"tool_input": "x" * 5000}},
        correlation_id="s-1",
    )
    copies = _records(spool)
    assert [p.name for p in copies] == [out.path.name]
    assert copies[0].read_bytes() == out.path.read_bytes()


def test_the_spool_copy_outlives_the_drainer_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = _accepting(tmp_path, monkeypatch)
    jdir = tmp_path / "journal"
    out = journal.append(
        jdir, event_type="hook.event", payload={"event_id": "e-2"}, correlation_id=None
    )
    body = out.path.read_bytes()
    for entry in journal.list_pending(jdir):
        journal.ack(entry)
    assert not out.path.exists()
    assert [p.read_bytes() for p in _records(spool)] == [body]


def test_no_marker_no_spool_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = tmp_path / "cloud_spool"
    spool.mkdir()
    monkeypatch.setenv(journal.CLOUD_SPOOL_ENV, str(spool))
    journal.append(
        tmp_path / "journal", event_type="hook.event", payload={}, correlation_id=None
    )
    assert _records(spool) == []


def test_only_hook_events_are_spooled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = _accepting(tmp_path, monkeypatch)
    journal.append(
        tmp_path / "journal",
        event_type="tool.executed",
        payload={},
        correlation_id=None,
    )
    journal.append(
        tmp_path / "journal",
        event_type="work.ledger.claim",
        payload={},
        correlation_id=None,
    )
    assert _records(spool) == []


def test_default_spool_sits_beside_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(journal.CLOUD_SPOOL_ENV, raising=False)
    jdir = tmp_path / "state" / "hook_emit_journal"
    assert (
        journal.cloud_spool_dir(jdir)
        == tmp_path / "state" / journal.CLOUD_SPOOL_DIRNAME
    )


def test_a_spool_failure_never_fails_the_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accepting(tmp_path, monkeypatch)

    def refuse(*_a: object, **_k: object) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(journal.os, "link", refuse)
    monkeypatch.setattr(journal, "_copy_into", refuse)
    out = journal.append(
        tmp_path / "journal", event_type="hook.event", payload={}, correlation_id=None
    )
    assert out.path.exists()


def test_a_cross_device_spool_gets_a_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spool = _accepting(tmp_path, monkeypatch)

    def cross_device(*_a: object, **_k: object) -> None:
        raise OSError(18, "Cross-device link")

    monkeypatch.setattr(journal.os, "link", cross_device)
    out = journal.append(
        tmp_path / "journal",
        event_type="hook.event",
        payload={"a": 1},
        correlation_id=None,
    )
    copies = _records(spool)
    assert [p.read_bytes() for p in copies] == [out.path.read_bytes()]
    assert not any(
        p.name.startswith(".") and p.name.endswith(".tmp") for p in spool.iterdir()
    )
    assert os.stat(copies[0]).st_ino != os.stat(out.path).st_ino

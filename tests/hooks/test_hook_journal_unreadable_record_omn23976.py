# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""An unreadable journal record is one loss, moved aside and alarmed (OMN-23976 AC6).

A lab host held zero-byte ``.json`` records after an abrupt stop: the writer
renamed without fsync, and the drainer skipped an unreadable file with no loss
line. These tests drive the pass the drainer's ``run`` makes each cycle.
"""

from __future__ import annotations

import errno
import importlib
import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("hook_lane_overlay")]

_LIB_DIR = Path(__file__).resolve().parents[2] / "plugins" / "onex" / "hooks" / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

drainer = importlib.import_module("hook_emit_drainer")
journal = importlib.import_module("hook_emit_journal")


@pytest.fixture
def alarms(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each alarm that opens an episode, without reaching any channel."""
    raised: list[str] = []

    def _raise(category: str, text: str, marker: Path) -> bool:
        if marker.exists():
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(text, encoding="utf-8")
        raised.append(category)
        return True

    monkeypatch.setattr(drainer.bounded, "raise_alarm_once", _raise)
    return raised


@pytest.fixture
def jdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ONEX_HOOK_EMIT_LOSS_LOG", raising=False)
    monkeypatch.delenv("ONEX_HOOK_CLOUD_SPOOL_DIR", raising=False)
    directory = tmp_path / "journal"
    directory.mkdir()
    return directory


def _bad(jdir: Path, name: str, content: bytes) -> None:
    (jdir / name).write_bytes(content)


def _losses(jdir: Path) -> list[dict[str, object]]:
    path = journal.loss_log_path(jdir)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def _cycle(jdir: Path) -> None:
    drainer.migrate_legacy_journal(jdir, limit=drainer.DEFAULT_BATCH_LIMIT)


@pytest.mark.parametrize(
    "content",
    [b"", b'{"event_id": "trunc', b"[]", b'{"event_id": "x"}', b"\xff\xfe"],
    ids=["empty", "truncated", "not-an-object", "missing-field", "not-utf8"],
)
def test_unreadable_record_is_one_loss_moved_aside(
    jdir: Path, alarms: list[str], content: bytes
) -> None:
    _bad(jdir, "00000000000000000001_bad.json", content)

    _cycle(jdir)
    _cycle(jdir)

    assert not (jdir / "00000000000000000001_bad.json").exists()
    kept = jdir / "quarantine" / "00000000000000000001_bad.json"
    assert kept.read_bytes() == content
    losses = _losses(jdir)
    assert [(x["disposition"], x["journal_file"]) for x in losses] == [
        ("dead-lettered", "00000000000000000001_bad.json")
    ]
    assert str(losses[0]["detail"]).startswith("unreadable journal record")
    assert alarms == ["hook_emit_record_unreadable"]


def test_a_run_of_unreadable_records_alarms_once_and_the_good_one_stays(
    jdir: Path, alarms: list[str]
) -> None:
    for index in range(5):
        _bad(jdir, f"0000000000000000000{index}_bad.json", b"")
    journal.append(jdir, event_type="hook.event", payload={}, correlation_id=None)

    drainer.migrate_legacy_journal(jdir, limit=2)

    assert len(_losses(jdir)) == 5
    assert alarms == ["hook_emit_record_unreadable"]
    assert [e.record.event_type for e in journal.list_pending(jdir)] == ["hook.event"]


def test_a_later_loss_after_a_clean_cycle_alarms_again(
    jdir: Path, alarms: list[str]
) -> None:
    _bad(jdir, "00000000000000000001_bad.json", b"")
    _cycle(jdir)
    _cycle(jdir)
    _bad(jdir, "00000000000000000002_bad.json", b"")
    _cycle(jdir)

    assert alarms == ["hook_emit_record_unreadable"] * 2


def test_the_drainer_run_cycle_moves_an_empty_record(
    jdir: Path, tmp_path: Path, alarms: list[str]
) -> None:
    _bad(jdir, "00000000000000000001_bad.json", b"")

    code = drainer.run(
        jdir,
        tmp_path / "drainer.lock",
        poll_seconds=0,
        idle_poll_seconds=0,
        once=True,
    )

    assert code == 0
    assert (jdir / "quarantine" / "00000000000000000001_bad.json").exists()
    assert len(_losses(jdir)) == 1
    assert alarms == ["hook_emit_record_unreadable"]


def test_a_transient_read_error_moves_nothing(
    jdir: Path, alarms: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Too many open files says nothing about the record."""
    journal.append(jdir, event_type="hook.event", payload={}, correlation_id=None)
    real = Path.read_text

    def _read(self: Path, *args: object, **kwargs: object) -> str:
        if self.parent == jdir and self.suffix == ".json":
            raise OSError(errno.EMFILE, "too many open files")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _read)
    _cycle(jdir)

    assert len(list(jdir.glob("*.json"))) == 1
    assert _losses(jdir) == []
    assert alarms == []


def test_the_writer_fsyncs_the_record_before_the_rename(
    jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[tuple[str, int]] = []
    real_fsync, real_replace = os.fsync, Path.replace

    def _fsync(fd: int) -> None:
        steps.append(("fsync", os.fstat(fd).st_size))
        real_fsync(fd)

    def _replace(self: Path, target: Path) -> Path:
        steps.append(("rename", self.stat().st_size))
        return real_replace(self, target)

    monkeypatch.setattr(os, "fsync", _fsync)
    monkeypatch.setattr(Path, "replace", _replace)

    outcome = journal.append(
        jdir, event_type="hook.event", payload={"a": 1}, correlation_id=None
    )

    size = outcome.path.stat().st_size
    assert steps == [("fsync", size), ("rename", size)]

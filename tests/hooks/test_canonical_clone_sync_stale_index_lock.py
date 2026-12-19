# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A stale zero-byte ``index.lock`` no process holds is cleared by the sync (OMN-20861).

The registry ``omnibase_infra`` clone held a zero-byte ``index.lock`` with no holder and did not
advance for nine hours, because the engine read any ``index.lock`` as a live git operation. The
sync now removes a lock that is empty, older than ``STALE_INDEX_LOCK_SECONDS`` and held by no
process, under the commit lock, and writes a ledger STATUS row naming clone, age and remover. A
younger, non-empty or held lock still refuses.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hooks import test_canonical_clone_sync as base
from tests.hooks.test_canonical_clone_sync import Registry, _head, ccs

reg = base.reg


@pytest.fixture
def rows(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the ledger rows the engine appends instead of reaching a ledger."""
    captured: list[str] = []
    monkeypatch.setattr(
        ccs._lock_handler(),
        "append_ledger_status",
        lambda env, row, _probe: captured.append(row),
    )
    for key, value in reg.env().items():
        monkeypatch.setenv(key, value)
    return captured


def _age(lock: Path, seconds: float) -> None:
    stamp = lock.stat().st_mtime - seconds
    os.utime(lock, (stamp, stamp))


def test_stale_index_lock_is_removed_and_the_clone_advances(
    reg: Registry,
    rows: list[str],
) -> None:
    clone = reg.make("svc")
    target = reg.advance("svc")
    lock = clone / ".git" / "index.lock"
    lock.touch()
    _age(lock, ccs._lock_handler().STALE_INDEX_LOCK_SECONDS + 60)

    res = ccs.sync_clone(clone)

    assert res.result == ccs.ADVANCED, res
    assert _head(clone) == target
    assert not lock.exists()
    assert len(rows) == 1
    assert " | STATUS | " in rows[0]
    assert str(clone) in rows[0]
    assert "age=" in rows[0] and "remover=" in rows[0]


def test_young_index_lock_still_refuses(reg: Registry, rows: list[str]) -> None:
    clone = reg.make("svc")
    before = _head(clone)
    reg.advance("svc")
    lock = clone / ".git" / "index.lock"
    lock.touch()
    _age(lock, ccs._lock_handler().STALE_INDEX_LOCK_SECONDS - 60)

    res = ccs.sync_clone(clone)

    assert res.result == ccs.REFUSED, res
    assert "index.lock" in (res.reason or "")
    assert lock.exists()
    assert _head(clone) == before
    assert rows == []


def test_held_index_lock_still_refuses(reg: Registry, rows: list[str]) -> None:
    clone = reg.make("svc")
    before = _head(clone)
    reg.advance("svc")
    lock = clone / ".git" / "index.lock"
    lock.touch()
    _age(lock, ccs._lock_handler().STALE_INDEX_LOCK_SECONDS + 60)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys,time; f=open(sys.argv[1]); print('up',flush=True); time.sleep(60)",
            str(lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "up"
        res = ccs.sync_clone(clone)
    finally:
        holder.kill()
        holder.wait()

    assert res.result == ccs.REFUSED, res
    assert "index.lock" in (res.reason or "")
    assert lock.exists()
    assert _head(clone) == before
    assert rows == []


def test_non_empty_index_lock_still_refuses(reg: Registry, rows: list[str]) -> None:
    clone = reg.make("svc")
    before = _head(clone)
    reg.advance("svc")
    lock = clone / ".git" / "index.lock"
    lock.write_text("DIRC")
    _age(lock, ccs._lock_handler().STALE_INDEX_LOCK_SECONDS + 60)

    res = ccs.sync_clone(clone)

    assert res.result == ccs.REFUSED, res
    assert "index.lock" in (res.reason or "")
    assert lock.exists()
    assert _head(clone) == before
    assert rows == []


def test_refused_too_long_raises_the_alarm_with_the_clone_as_subject(
    reg: Registry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    alarms = tmp_path / "alarms.log"
    alarm = tmp_path / "alarm.sh"
    alarm.write_text(f'#!/bin/sh\nprintf "%s|%s\\n" "$1" "$2" >> "{alarms}"\n')
    alarm.chmod(0o755)
    monkeypatch.setattr(
        ccs._lock_handler(),
        "alarm_cmd",
        lambda _sh, category, text, title="": [str(alarm), category, text],
    )
    clone = reg.make("svc")
    (clone / "b.txt").write_text("uncommitted\n")
    reg.advance("svc")
    clock = [1_000_000.0]
    monkeypatch.setattr(ccs, "_wall_clock", lambda: clock[0])
    for key, value in reg.env(**{ccs.REFUSAL_BOUND_ENV: "600"}).items():
        monkeypatch.setenv(key, value)

    assert ccs.main(["sync", "--trigger", "timer"]) == 0
    clock[0] += 601
    assert ccs.main(["sync", "--trigger", "timer"]) == ccs.EXIT_REFUSAL_BOUND
    clock[0] += 60
    assert ccs.main(["sync", "--trigger", "timer"]) == ccs.EXIT_REFUSAL_BOUND

    lines = alarms.read_text().splitlines()
    assert len(lines) == 1, lines
    assert lines[0].startswith(
        f"{ccs._lock_handler().REFUSED_TOO_LONG_ALARM_CONDITION}|"
    )
    assert str(clone) in lines[0]

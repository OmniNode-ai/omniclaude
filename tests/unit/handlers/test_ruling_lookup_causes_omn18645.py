# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish guard's ruling lookup names why it could not answer (OMN-18645).

On 2026-12-05 lane pushes were refused 61 times with "the reader node exited 69", which did not say
whether the read timed out, found no state or crashed. The guard now asks one direct lookup
(``--query ruling-since``) and its refusal names the cause: ``timeout``, ``missing-state`` or
``crash``. An unverifiable re-read stays a refusal: none of these is ever a pass.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

import pytest

from omniclaude.handlers.work_ledger_ruling_lookup import (
    LedgerLookupUnavailable,
    lookup_failure,
    read_rulings_answer,
    read_rulings_since,
)
from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

LANE = "worker"
CLAIM = f"2026-12-05T20:00:00Z | CLAIM | lane={LANE} | ticket=OMN-1 | c"


def _reader(tmp_path: Path, body: str) -> str:
    path = tmp_path / "reader"
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("ONEX_LANE_ID", raising=False)
    monkeypatch.setenv("ONEX_LANE", LANE)
    monkeypatch.setenv("ONEX_STATE_DIR", str(tmp_path / "state"))
    return tmp_path


def test_the_lookup_asks_ruling_since_and_drops_the_summary_line(
    tmp_path: Path,
) -> None:
    log = tmp_path / "argv"
    reader = _reader(
        tmp_path,
        f'echo "$*" > {log}\necho "RULINGS-SINCE lane={LANE} claim=x rulings=0 acks=0"\n'
        f"echo '{CLAIM}'",
    )
    rows = read_rulings_since(
        "r", LANE, "2026-12-01T00:00:00Z", interpreter=reader, environ={}
    )
    assert rows == [CLAIM]
    argv = log.read_text(encoding="utf-8")
    assert f"--query ruling-since --lane {LANE} --since 2026-12-01T00:00:00Z" in argv


def test_a_timeout_is_named_timeout(tmp_path: Path) -> None:
    reader = _reader(tmp_path, "sleep 5")
    with pytest.raises(LedgerLookupUnavailable) as raised:
        read_rulings_since("r", LANE, interpreter=reader, environ={}, timeout_s=0.2)
    assert raised.value.cause == "timeout"
    assert "cause=timeout" in str(raised.value)


def test_a_node_timeout_behind_the_reader_is_named_timeout() -> None:
    stderr = (
        "READER reader=r query=ruling-since status=unreadable source=none "
        "reason=node-read-failed-timeout-bus-session-failed-timeouterror matched=0\n"
    )
    assert lookup_failure(69, stderr).cause == "timeout"


@pytest.mark.parametrize(
    "stderr",
    [
        "READER reader=r query=ruling-since status=unreadable source=none "
        "reason=node-read-failed-refused-missing-state-omninode-internal-work-ledger-latest\n",
        "READER reader=r query=ruling-since status=stale source=node reason=watermark-older-than-bound\n",
        "READER reader=r query=ruling-since status=not-moved source=none reason=reader-not-in-moved-readers\n",
    ],
)
def test_missing_state_is_named_missing_state(stderr: str) -> None:
    failure = lookup_failure(69, stderr)
    assert failure.cause == "missing-state"
    assert "reason=" in str(failure)


def test_a_traceback_with_no_reader_line_is_named_crash(tmp_path: Path) -> None:
    reader = _reader(
        tmp_path,
        "echo 'Traceback (most recent call last):' >&2\necho 'KeyError: x' >&2\nexit 1",
    )
    with pytest.raises(LedgerLookupUnavailable) as raised:
        read_rulings_since("r", LANE, interpreter=reader, environ={})
    assert raised.value.cause == "crash"
    assert "KeyError: x" in str(raised.value)


def test_an_old_reader_that_does_not_know_the_lookup_is_a_crash_not_a_pass(
    tmp_path: Path,
) -> None:
    # argparse refuses an unknown --query choice with exit 2 and no READER line.
    reader = _reader(
        tmp_path, "echo 'error: argument --query: invalid choice' >&2\nexit 2"
    )
    with pytest.raises(LedgerLookupUnavailable) as raised:
        read_rulings_since("r", LANE, interpreter=reader, environ={})
    assert raised.value.cause == "crash"


@pytest.mark.parametrize(
    ("body", "cause"),
    [
        ("sleep 200", "timeout"),
        (
            "echo 'READER reader=r query=ruling-since status=unreadable source=none "
            "reason=node-read-failed-refused-missing-state-x' >&2\nexit 69",
            "missing-state",
        ),
        ("exit 1", "crash"),
    ],
)
def test_the_guard_refuses_and_names_the_cause(
    guard_env: Path, monkeypatch: pytest.MonkeyPatch, body: str, cause: str
) -> None:
    monkeypatch.setenv("ONEX_LEDGER_READER_PYTHON", _reader(guard_env, body))
    if cause == "timeout":
        monkeypatch.setattr(
            "omniclaude.handlers.ruling_reread_rows.read_rulings_answer",
            functools.partial(read_rulings_answer, timeout_s=0.2),
        )
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason is not None
    assert reason.startswith(
        "BLOCKED (OMN-18645): ledger ruling re-read could not be verified"
    )
    assert f"cause={cause}" in reason

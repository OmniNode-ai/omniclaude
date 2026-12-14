# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish guard waits for a CLAIM the reader's projection has not caught up to (OMN-18645).

The reader accepts a projection up to 900 s behind the ledger, so a lookup can answer ok with no CLAIM
of a lane that claimed minutes ago, and the guard refused the push (two lab lanes, 2026-12-14). When
the lane's own ledger copy holds a CLAIM younger than the reader's ``max_age_s``, the guard now repeats
the lookup every 15 s for up to 180 s. The copy only decides whether to wait; the answer is the
reader's. A lane with no CLAIM anywhere is refused at once.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omniclaude.handlers import ruling_reread_rows as rr
from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

LANE = "lab-worker"

#: A reader whose projection lacks the CLAIM for the first ``FAKE_MISSES`` lookups (counted in a file).
FAKE = """\
import os, sys
argv = sys.argv[1:]
counter = os.environ["FAKE_COUNTER"]
seen = int(open(counter).read()) if os.path.exists(counter) else 0
open(counter, "w").write(str(seen + 1))
lane = argv[argv.index("--lane") + 1]
print("RULINGS-SINCE lane=" + lane)
if seen >= int(os.environ["FAKE_MISSES"]):
    print(os.environ["FAKE_CLAIM_ROW"])
print("READER reader=r query=ruling-since status=ok source=latest reason=node-answered-fresh "
      "watermark_age_s=" + os.environ["FAKE_WATERMARK"] + " max_age_s=900 parity=ok", file=sys.stderr)
"""


def stamp(age_s: int) -> str:
    return (datetime.now(UTC) - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    """A clock the retry sleeps advance, so no test waits."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(rr, "_sleep", fake.sleep)
    monkeypatch.setattr(rr, "_monotonic", fake.monotonic)
    return fake


def setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    misses: int,
    copy_claim_age_s: int | None,
) -> Path:
    script = tmp_path / "fake_reader.py"
    script.write_text(FAKE, encoding="utf-8")
    wrapper = tmp_path / "reader"
    wrapper.write_text(
        f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    claim = f"{stamp(40)} | CLAIM | lane={LANE} | ticket=OMN-1 | c"
    ledger = tmp_path / "ledger.md"
    rows = (
        []
        if copy_claim_age_s is None
        else [f"{stamp(copy_claim_age_s)} | CLAIM | lane={LANE} | ticket=OMN-1 | c"]
    )
    ledger.write_text("\n".join(rows) + "\n", encoding="utf-8")
    env = {
        "ONEX_LANE": LANE,
        "ONEX_LEDGER_READER_PYTHON": str(wrapper),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        rr.LEDGER_COPY_ENV: str(ledger),
        "FAKE_COUNTER": str(tmp_path / "count"),
        "FAKE_MISSES": str(misses),
        "FAKE_CLAIM_ROW": claim,
        "FAKE_WATERMARK": "178",
    }
    monkeypatch.delenv("ONEX_LANE_ID", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return tmp_path / "count"


def lookups(counter: Path) -> int:
    return int(counter.read_text(encoding="utf-8"))


def test_a_claim_the_projection_lags_is_waited_for_and_the_push_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    counter = setup(tmp_path, monkeypatch, misses=2, copy_claim_age_s=40)
    assert guard.ruling_reread_refusal(os.environ) is None
    assert lookups(counter) == 3
    assert clock.sleeps == [15.0, 15.0]


def test_a_claim_that_never_appears_refuses_with_the_watermark_after_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    counter = setup(tmp_path, monkeypatch, misses=10_000, copy_claim_age_s=40)
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "no ledger CLAIM found" in reason
    assert "watermark_age_s=178" in reason and "own CLAIM" in reason
    assert sum(clock.sleeps) == 180.0 and set(clock.sleeps) == {15.0}
    assert lookups(counter) == 13


def test_a_lane_with_no_claim_anywhere_is_refused_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    counter = setup(tmp_path, monkeypatch, misses=10_000, copy_claim_age_s=None)
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "no ledger CLAIM found" in reason
    assert clock.sleeps == [] and lookups(counter) == 1


def test_a_copy_claim_older_than_the_reader_bound_is_not_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    counter = setup(tmp_path, monkeypatch, misses=10_000, copy_claim_age_s=2000)
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "no ledger CLAIM found" in reason
    assert clock.sleeps == [] and lookups(counter) == 1


def test_a_lane_that_pushes_within_a_minute_of_its_claim_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    setup(tmp_path, monkeypatch, misses=0, copy_claim_age_s=30)
    assert guard.ruling_reread_refusal(os.environ) is None
    assert clock.sleeps == []

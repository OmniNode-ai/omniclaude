# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish guard's ruling re-read takes the lane's CLAIM from the reader node alone (OMN-18645)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from omniclaude.handlers import ruling_reread_rows as rr

pytestmark = pytest.mark.unit

LANE = "lab-worker"
CLAIM = f"2026-01-02T03:04:05Z | CLAIM | lane={LANE} | ticket=OMN-1 | c"

#: A reader whose projection holds the lane's CLAIM only from lookup ``FAKE_MISSES`` + 1 on.
FAKE = """\
import os, sys
counter = os.environ["FAKE_COUNTER"]
seen = int(open(counter).read()) if os.path.exists(counter) else 0
open(counter, "w").write(str(seen + 1))
if seen >= int(os.environ["FAKE_MISSES"]):
    print(os.environ["FAKE_CLAIM_ROW"])
print("READER reader=r query=ruling-since status=ok watermark_age_s=178 max_age_s=900", file=sys.stderr)
"""


class TrapEnvironment(dict[str, str]):
    """An environment in which every unset ``*_PATH`` variable names a file holding the lane's CLAIM."""

    def __init__(self, values: dict[str, str], trap: Path) -> None:
        super().__init__(values)
        self.trap = trap

    def get(self, key: str, default: str = "") -> str:
        if key not in self and key.endswith("_PATH"):
            return str(self.trap)
        return super().get(key, default)


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(rr, "_sleep", sleeps.append)
    monkeypatch.setattr(rr, "_monotonic", lambda: float(sum(sleeps)))
    return sleeps


def environment(tmp_path: Path, *, misses: int) -> TrapEnvironment:
    script = tmp_path / "fake_reader.py"
    script.write_text(FAKE, encoding="utf-8")
    wrapper = tmp_path / "reader"
    wrapper.write_text(
        f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    trap = tmp_path / "trap"
    trap.write_text(CLAIM + "\n", encoding="utf-8")
    return TrapEnvironment(
        {
            "ONEX_LEDGER_READER_PYTHON": str(wrapper),
            "ONEX_STATE_DIR": str(tmp_path / "state"),
            "FAKE_COUNTER": str(tmp_path / "count"),
            "FAKE_MISSES": str(misses),
            "FAKE_CLAIM_ROW": CLAIM,
        },
        trap,
    )


def test_ruling_reread_no_ledger_file_is_opened_while_the_claim_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slept: list[float]
) -> None:
    env = environment(tmp_path, misses=2)
    opened: list[Path] = []
    read_text = Path.read_text

    def spy(self: Path, *args: str, **kwargs: str) -> str:
        opened.append(self)
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy)
    answer = rr.ruling_reread_answer("r", LANE, environ=env)
    assert answer.rows == [CLAIM] and not answer.claim_missing_detail
    assert slept == [15.0, 15.0]
    assert env.trap not in opened


def test_ruling_reread_no_ledger_file_and_no_claim_refuses_after_the_bound(
    tmp_path: Path, slept: list[float]
) -> None:
    env = environment(tmp_path, misses=10_000)
    answer = rr.ruling_reread_answer("r", LANE, environ=env)
    assert answer.rows == []
    assert "watermark_age_s=178" in answer.claim_missing_detail
    assert "after retrying for 180 s" in answer.claim_missing_detail
    assert sum(slept) == 180.0

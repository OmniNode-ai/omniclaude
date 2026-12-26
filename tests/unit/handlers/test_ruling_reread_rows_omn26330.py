# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish-time ruling re-read is one direct lookup, so it answers inside the bound (OMN-26330, OMN-18645).

The window reads of the CLAIM, RULING and ACK rows took 263.3 s on a lab host on 2026-11-24 and 168.9 s
from the operator's Mac on 2026-12-05, past the 150 s bound. The stand-in reader below models that cost:
any ``--query rows`` read exits 69, the node's unreadable code, and only the ``ruling-since`` lookup
answers: the lane's newest CLAIM, then the RULING rows and the lane's ACK rows from the CLAIM (or from
an earlier ``--since``). The guard must still judge the same rows.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from omniclaude.handlers import ruling_reread_rows as rr
from omniclaude.handlers.ruling_reread_rows import (
    JOURNAL,
    JOURNAL_SOURCE,
    newest_claim_stamp,
    ruling_reread_rows,
)
from omniclaude.handlers.work_ledger_rows import LedgerRowsUnavailable
from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

LANE = "worker"
CLAIM = f"2026-11-24T10:00:00Z | CLAIM | lane={LANE} | ticket=OMN-1 | actor=x | worktree=none | c"
OTHER_CLAIM = "2026-11-24T10:01:00Z | CLAIM | lane=peer | ticket=OMN-2 | actor=x | c"
RULING = (
    '2026-11-24T10:30:00Z | RULING | lane=operator | ticket=OMN-1 | "Use the model."'
)
OLD_RULING = '2026-11-20T09:00:00Z | RULING | lane=operator | ticket=OMN-1 | "Earlier."'
NOW = datetime(2026, 11, 24, 11, 30, tzinfo=UTC)

FAKE = """\
import os, sys
argv = sys.argv[1:]
open(os.environ["FAKE_READER_LOG"], "a").write(" ".join(argv) + chr(10))
def values(flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]
if values("--query") != ["ruling-since"]:
    sys.exit(69)  # a window of rows: past the bound on the real ledger
lane = values("--lane")[0]
since = (values("--since") or [""])[0]
rows = open(os.environ["FAKE_LEDGER_ROWS"]).read().splitlines()
def cell(raw, key):
    cells = [c.strip() for c in raw.split(" | ")]
    return dict(c.split("=", 1) for c in cells[2:] if "=" in c).get(key)
claims = [r for r in rows if r.split(" | ")[1] == "CLAIM" and cell(r, "lane") == lane]
claim = max(claims, default="")
starts = [s for s in (since, claim[:20]) if s]
print("RULINGS-SINCE lane=" + lane)
if claim:
    print(claim)
for raw in rows:
    kind, stamp = raw.split(" | ")[1], raw[:20]
    if not starts or stamp < min(starts):
        continue
    if kind == "RULING" or (kind == "ACK" and cell(raw, "lane") == lane):
        print(raw)
print("READER reader=r query=ruling-since status=ok reason=node-answered-fresh", file=sys.stderr)
"""


@pytest.fixture
def reader_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    script = tmp_path / "fake_reader.py"
    script.write_text(FAKE, encoding="utf-8")
    wrapper = tmp_path / "reader"
    wrapper.write_text(
        f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    rows = tmp_path / "rows.txt"
    rows.write_text("\n".join([CLAIM, OTHER_CLAIM, RULING]) + "\n", encoding="utf-8")
    env = {
        "ONEX_LANE": LANE,
        "FAKE_LEDGER_ROWS": str(rows),
        "FAKE_READER_LOG": str(tmp_path / "reader.log"),
        "ONEX_LEDGER_READER_PYTHON": str(wrapper),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
    }
    monkeypatch.delenv("ONEX_LANE_ID", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env


def calls(env: dict[str, str]) -> list[str]:
    return Path(env["FAKE_READER_LOG"]).read_text(encoding="utf-8").splitlines()


def test_one_lookup_answers_the_lanes_claim_and_the_rulings_since_it(
    reader_env: dict[str, str],
) -> None:
    rows = ruling_reread_rows("r", LANE, environ=os.environ, now=NOW)
    assert rows == [CLAIM, RULING]  # the peer's CLAIM is never read
    [call] = calls(reader_env)
    assert f"--query ruling-since --lane {LANE}" in call
    assert "--since" not in call
    assert "--window-hours" not in call


def _journal(env: dict[str, str], stamp: str) -> None:
    path = Path(env["ONEX_STATE_DIR"]) / JOURNAL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps([JOURNAL_SOURCE, LANE, "d", stamp, stamp, stamp, "raw"]) + "\n",
        encoding="utf-8",
    )


def test_a_ruling_the_journal_still_holds_reaches_back_past_the_claim(
    reader_env: dict[str, str],
) -> None:
    Path(reader_env["FAKE_LEDGER_ROWS"]).write_text(
        "\n".join([OLD_RULING, CLAIM, RULING]) + "\n", encoding="utf-8"
    )
    _journal(reader_env, "2026-11-20T09:00:00Z")
    rows = ruling_reread_rows("r", LANE, environ=os.environ, now=NOW)
    assert "--since 2026-11-20T09:00:00Z" in calls(reader_env)[0]
    assert rows == [CLAIM, OLD_RULING, RULING]


def test_the_journal_floor_stops_at_the_thirty_day_ceiling(
    reader_env: dict[str, str],
) -> None:
    _journal(reader_env, "2026-01-01T00:00:00Z")
    ruling_reread_rows("r", LANE, environ=os.environ, now=NOW)
    assert "--since 2026-10-25T11:30:00Z" in calls(reader_env)[0]


def test_a_lane_with_no_claim_repeats_the_lookup_and_gets_no_rows(
    reader_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(rr, "_sleep", slept.append)
    monkeypatch.setattr(rr, "_monotonic", lambda: float(sum(slept)))
    Path(reader_env["FAKE_LEDGER_ROWS"]).write_text(
        OTHER_CLAIM + "\n", encoding="utf-8"
    )
    assert ruling_reread_rows("r", LANE, environ=os.environ, now=NOW) == []
    made = calls(reader_env)
    assert len(made) == 13 and all("--query ruling-since" in call for call in made)


def test_a_lookup_that_does_not_answer_is_unavailable(
    reader_env: dict[str, str],
) -> None:
    Path(reader_env["ONEX_LEDGER_READER_PYTHON"]).write_text(
        "#!/bin/sh\nexit 69\n", encoding="utf-8"
    )
    with pytest.raises(LedgerRowsUnavailable):
        ruling_reread_rows("r", LANE, environ=os.environ, now=NOW)


def test_the_newest_claim_of_the_lane_is_the_one_kept() -> None:
    newer = CLAIM.replace("10:00:00Z", "11:00:00Z")
    assert (
        newest_claim_stamp([CLAIM, newer, OTHER_CLAIM], LANE) == "2026-11-24T11:00:00Z"
    )
    assert newest_claim_stamp([OTHER_CLAIM], LANE) == ""


def _ack(ruling: str) -> str:
    import hashlib

    digest = hashlib.sha256(ruling.encode()).hexdigest()
    return (
        f"2026-11-24T10:40:00Z | ACK | lane={LANE} | from={LANE} | to=operator | "
        f"id=2026-11-24T10:40:00Z-{LANE} | re=2026-11-24T10:30:00Z | "
        f"ruling=2026-11-24T10:30:00Z | ruling-sha256={digest} | read and applied"
    )


def test_the_guard_answers_when_only_the_lookup_answers(
    reader_env: dict[str, str],
) -> None:
    # Every rows read exits 69 here: only the direct lookup lets the lane publish.
    rows = Path(reader_env["FAKE_LEDGER_ROWS"])
    assert guard.ruling_reread_refusal(os.environ)  # the RULING is not acknowledged
    with rows.open("a", encoding="utf-8") as file:
        file.write(_ack(RULING) + "\n")
    assert guard.ruling_reread_refusal(os.environ) is None


def test_the_guard_still_names_a_pending_ruling_when_the_reads_answer(
    reader_env: dict[str, str],
) -> None:
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "ACK requires" in reason and "could not be verified" not in reason


def test_the_stand_in_refuses_a_rows_read(reader_env: dict[str, str]) -> None:
    # Positive control: the stand-in fails the old window read, so the passes above are the lookup.
    done = subprocess.run(
        [
            reader_env["ONEX_LEDGER_READER_PYTHON"],
            "-m",
            "m",
            "--reader",
            "r",
            "--query",
            "rows",
            "--window-hours",
            "720",
            "--kind",
            "CLAIM",
            "--row-lane",
            LANE,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 69

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish guard falls back to the ruling scan when the reader has no ``ruling-since`` (OMN-18645).

omniclaude#3366 made the guard ask the reader node ``--query ruling-since``, a query that exists only
in an omnimarket newer than the one installed on the lab hosts. Their reader rejects it with an
argparse usage error (exit 2, ``invalid choice: 'ruling-since'``), the lookup named that a crash, and
every lane push was refused. A reader without the query now makes the guard read the rows the way it
did before #3366 (the lane's CLAIM and ACK rows, then the RULING rows since its newest CLAIM) and
judge them by the same rule: an unacknowledged ruling still refuses, an acknowledged one passes, and a
scan that does not answer still refuses. A reader that has the query still takes the one lookup.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

from omniclaude.handlers.ruling_reread_rows import ruling_reread_rows
from omniclaude.handlers.work_ledger_rows import LedgerRowsUnavailable
from omniclaude.handlers.work_ledger_ruling_lookup import (
    LedgerLookupUnavailable,
    read_rulings_since,
)
from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

LANE = "worker"
CLAIM = f"2026-12-05T20:00:00Z | CLAIM | lane={LANE} | ticket=OMN-1 | c"
OTHER_CLAIM = "2026-12-05T20:01:00Z | CLAIM | lane=peer | ticket=OMN-2 | c"
RULING = (
    '2026-12-05T20:30:00Z | RULING | lane=operator | ticket=OMN-1 | "Use the model."'
)

#: The usage error of an installed reader whose query enum predates ``ruling-since`` (read on the
#: operator's Mac on 2026-12-06 from the dispatch venv's omnimarket).
USAGE_ERROR = (
    "usage: node_work_ledger_reader_effect [-h] --reader READER\n"
    "                                      --query {inbox,holds,open-claims,open-rulings,rows,row-at}\n"
    "node_work_ledger_reader_effect: error: argument --query: invalid choice: "
    "'ruling-since' (choose from inbox, holds, open-claims, open-rulings, rows, row-at)"
)

#: A stand-in reader node. ``FAKE_READER_KNOWS_LOOKUP=1`` makes it a reader with the lookup; without
#: it, ``--query ruling-since`` gets the installed reader's usage error. ``--query rows`` answers the
#: pre-#3366 window reads from the rows file (``--kind`` and ``--row-lane`` filters).
FAKE = """\
import os, sys
argv = sys.argv[1:]
open(os.environ["FAKE_READER_LOG"], "a").write(" ".join(argv) + chr(10))
def values(flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]
rows = open(os.environ["FAKE_LEDGER_ROWS"]).read().splitlines()
def cell(raw, key):
    cells = [c.strip() for c in raw.split(" | ")]
    return dict(c.split("=", 1) for c in cells[2:] if "=" in c).get(key)
query = values("--query")[0]
if query == "ruling-since":
    if os.environ.get("FAKE_READER_KNOWS_LOOKUP") != "1":
        sys.stderr.write(os.environ["FAKE_USAGE_ERROR"] + chr(10))
        sys.exit(2)
    lane = values("--lane")[0]
    claims = [r for r in rows if r.split(" | ")[1] == "CLAIM" and cell(r, "lane") == lane]
    claim = max(claims, default="")
    print("RULINGS-SINCE lane=" + lane)
    if claim:
        print(claim)
        for raw in rows:
            kind = raw.split(" | ")[1]
            if raw[:20] < claim[:20]:
                continue
            if kind == "RULING" or (kind == "ACK" and cell(raw, "lane") == lane):
                print(raw)
    print("READER reader=r query=ruling-since status=ok reason=node-answered-fresh", file=sys.stderr)
    sys.exit(0)
if os.environ.get("FAKE_SCAN_FAILS") == "1":
    sys.exit(69)
kinds = values("--kind")
lanes = values("--row-lane")
for raw in rows:
    if kinds and raw.split(" | ")[1] not in kinds:
        continue
    if lanes and cell(raw, "lane") not in lanes:
        continue
    print(raw)
print("READER reader=r query=rows status=ok reason=node-answered-fresh", file=sys.stderr)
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
        "FAKE_USAGE_ERROR": USAGE_ERROR,
        "ONEX_LEDGER_READER_PYTHON": str(wrapper),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
    }
    monkeypatch.delenv("ONEX_LANE_ID", raising=False)
    monkeypatch.delenv("FAKE_READER_KNOWS_LOOKUP", raising=False)
    monkeypatch.delenv("FAKE_SCAN_FAILS", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env


def calls(env: dict[str, str]) -> list[str]:
    return Path(env["FAKE_READER_LOG"]).read_text(encoding="utf-8").splitlines()


def acknowledge(env: dict[str, str]) -> None:
    digest = hashlib.sha256(RULING.encode()).hexdigest()
    ack = (
        f"2026-12-05T20:40:00Z | ACK | lane={LANE} | from={LANE} | to=operator | "
        f"id=2026-12-05T20:40:00Z-{LANE} | re=2026-12-05T20:30:00Z | "
        f"ruling=2026-12-05T20:30:00Z | ruling-sha256={digest} | read and applied"
    )
    with Path(env["FAKE_LEDGER_ROWS"]).open("a", encoding="utf-8") as file:
        file.write(ack + "\n")


def verdicts(env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The guard's verdict before and after the lane ACKs the ruling (fresh journal each time)."""
    before = guard.ruling_reread_refusal(os.environ)
    acknowledge(env)
    after = guard.ruling_reread_refusal(os.environ)
    return [before, after]


def test_a_reader_without_the_lookup_falls_back_to_the_scan(
    reader_env: dict[str, str],
) -> None:
    rows = ruling_reread_rows("r", LANE, environ=os.environ)
    assert sorted(rows) == sorted([CLAIM, RULING])
    lookup, own, rulings = calls(reader_env)
    assert "--query ruling-since" in lookup
    assert "--query rows" in own and "--kind CLAIM --kind ACK" in own
    assert f"--row-lane {LANE}" in own
    assert "--query rows" in rulings and "--kind RULING" in rulings


def test_the_guard_reaches_the_same_verdict_by_the_scan_as_by_the_lookup(
    reader_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = Path(reader_env["FAKE_LEDGER_ROWS"])
    original = rows.read_text(encoding="utf-8")

    scan = verdicts(reader_env, monkeypatch)
    assert any("--query rows" in call for call in calls(reader_env))

    rows.write_text(original, encoding="utf-8")
    monkeypatch.setenv("ONEX_STATE_DIR", str(tmp_path / "state-lookup"))
    monkeypatch.setenv("FAKE_READER_KNOWS_LOOKUP", "1")
    Path(reader_env["FAKE_READER_LOG"]).unlink()
    lookup = verdicts(reader_env, monkeypatch)
    assert not any("--query rows" in call for call in calls(reader_env))

    assert scan[0] and "ACK requires" in scan[0]  # never fail open
    assert "could not be verified" not in scan[0]
    assert scan[1] is None
    assert scan == lookup


def test_a_scan_that_does_not_answer_still_refuses(
    reader_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SCAN_FAILS", "1")
    with pytest.raises(LedgerRowsUnavailable):
        ruling_reread_rows("r", LANE, environ=os.environ)
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "could not be verified" in reason


def test_a_reader_with_the_lookup_still_takes_the_fast_path(
    reader_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_READER_KNOWS_LOOKUP", "1")
    assert ruling_reread_rows("r", LANE, environ=os.environ) == [CLAIM, RULING]
    [call] = calls(reader_env)
    assert f"--query ruling-since --lane {LANE}" in call


def test_an_other_usage_error_is_not_read_as_a_missing_query(tmp_path: Path) -> None:
    # Only the reader naming ruling-since as an invalid --query choice falls back; another exit 2
    # stays a refusal of the lookup.
    reader = tmp_path / "reader"
    reader.write_text(
        "#!/bin/sh\necho 'error: argument --lane: expected one argument' >&2\nexit 2\n",
        encoding="utf-8",
    )
    reader.chmod(0o755)
    with pytest.raises(LedgerLookupUnavailable) as raised:
        read_rulings_since("r", LANE, interpreter=str(reader), environ={})
    assert raised.value.cause == "crash"

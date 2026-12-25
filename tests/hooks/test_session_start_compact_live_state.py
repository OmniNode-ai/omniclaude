# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The SessionStart hook prints the live state on a compact start [OMN-27699].

After a compaction the goal-surface hook printed only a goal file days old. On
``source=compact`` it now runs omnimarket's ``node_compact_live_state_effect``
(the active-work Goal 0 block and newest open rows, the lane's open inbox, the
rulings of the day) under the work-ledger reader's interpreter, then prints the
goal file's age as "stale, not the source" and none of its rows. Every other
source keeps the goal dump and never runs the node. Each case runs the real
script against a hermetic tree with a stand-in interpreter that records its
arguments; the node's own output is pinned in omnimarket's node tests.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.hooks.test_session_start_goal_surface import _run as _run_goal_hook
from tests.hooks.test_session_start_goal_surface import _write_goal

pytestmark = pytest.mark.unit

_LANE = "orchestrator-test-swarm"
_NODE = "omnimarket.nodes.node_compact_live_state_effect"


@pytest.fixture(autouse=True)
def _no_inherited_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """No case inherits the developer's own inputs or reader interpreter."""
    for name in (
        "ONEX_ACTIVE_WORK_PATH",
        "ONEX_LEDGER_READER_PYTHON",
        "ORCHESTRATOR_LANE",
    ):
        monkeypatch.delenv(name, raising=False)


def _interpreter(path: Path, record: Path) -> Path:
    """A stand-in for the reader's python: records its arguments, prints a live-state block."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/bash\n"
        f'printf \'%s\\n\' "$@" > "{record}"\n'
        'echo "$5 --- live state (compact start) ---"\n'
        'echo "  LIVE-STATE-ITEM"\n'
    )
    path.chmod(0o755)
    return path


def _run(
    tmp_path: Path, source: str, **env_set: str
) -> subprocess.CompletedProcess[str]:
    """The goal-surface test's own runner, with the payload's source and the inputs set."""
    kb = tmp_path / "kb"
    stale = (datetime.now(UTC) - timedelta(hours=460)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_goal(kb, stale)
    return _run_goal_hook(
        str(kb),
        stdin=f'{{"session_id":"sess-compact-01","source":"{source}"}}',
        omni_root=env_set.pop("OMNI_HOME", None),
        extra_env=env_set,
    )


def test_compact_runs_the_node_then_names_the_goal_file_stale(tmp_path: Path) -> None:
    record = tmp_path / "args.txt"
    python = _interpreter(tmp_path / "py", record)
    result = _run(
        tmp_path,
        "compact",
        ONEX_LEDGER_READER_PYTHON=str(python),
        ONEX_ACTIVE_WORK_PATH="/aw/active-work.md",
        ORCHESTRATOR_LANE=_LANE,
    )
    assert result.returncode == 0, result.stderr
    assert record.read_text().splitlines() == [
        "-P",
        "-m",
        _NODE,
        "--prefix",
        "[session-goal]",
        "--active-work-path",
        "/aw/active-work.md",
        "--lane",
        _LANE,
    ]
    out = result.stdout
    order = [
        "[session-goal] --- live state (compact start) ---",
        "  LIVE-STATE-ITEM",
        "[session-goal] GOAL.md age 460h",
        "stale, not the source; the live state above is.",
    ]
    positions = [out.find(item) for item in order]
    assert all(p >= 0 for p in positions), out
    assert positions == sorted(positions), out
    assert "staging repin" not in out


def test_compact_passes_unset_inputs_as_empty_for_the_node_to_name(
    tmp_path: Path,
) -> None:
    record = tmp_path / "args.txt"
    python = _interpreter(tmp_path / "py", record)
    _run(tmp_path, "compact", ONEX_LEDGER_READER_PYTHON=str(python))
    args = record.read_text().split("\n")
    assert args[args.index("--active-work-path") + 1] == ""
    assert args[args.index("--lane") + 1] == ""


def test_compact_leaves_out_the_lines_that_only_name_an_unset_input(
    tmp_path: Path,
) -> None:
    """OMN-28152: the node names each undeclared input; the hook does not print it."""
    python = tmp_path / "py"
    python.write_text(
        "#!/bin/bash\n"
        'echo "$5 active-work: UNSET: env var ONEX_ACTIVE_WORK_PATH names the list"\n'
        'echo "$5 inbox: UNSET: env var ORCHESTRATOR_LANE names the lane"\n'
        'echo "$5 rulings: last 24h"\n'
    )
    python.chmod(0o755)
    out = _run(tmp_path, "compact", ONEX_LEDGER_READER_PYTHON=str(python)).stdout
    assert "[session-goal] rulings: last 24h" in out
    assert "UNSET" not in out


def test_compact_falls_back_to_the_dispatch_venv_under_omni_home(
    tmp_path: Path,
) -> None:
    record = tmp_path / "args.txt"
    home = tmp_path / "home"
    _interpreter(home / ".onex-dispatch-venv" / "bin" / "python", record)
    out = _run(tmp_path, "compact", OMNI_HOME=str(home)).stdout
    assert "LIVE-STATE-ITEM" in out
    assert _NODE in record.read_text()


def test_compact_names_a_node_that_did_not_run_and_still_names_the_goal_age(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path, "compact", ONEX_LEDGER_READER_PYTHON=str(tmp_path / "absent")
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "live state: UNREADABLE (exit 127): node_compact_live_state_effect" in out
    assert "GOAL.md age 460h" in out
    assert "staging repin" not in out


@pytest.mark.parametrize("source", ["startup", "resume", "clear"])
def test_other_sources_keep_the_goal_dump_and_never_run_the_node(
    tmp_path: Path, source: str
) -> None:
    record = tmp_path / "args.txt"
    python = _interpreter(tmp_path / "py", record)
    out = _run(tmp_path, source, ONEX_LEDGER_READER_PYTHON=str(python)).stdout
    assert "staging repin" in out
    assert "live state (compact start)" not in out
    assert "stale, not the source" not in out
    assert not record.exists()

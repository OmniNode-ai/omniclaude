# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The capture finds a Workflow agent's sidecar without listing every run (OMN-20110).

Before this change every hook event of a subagent listed every Workflow run
directory of its session (``subagents/workflows/*/``), one ``opendir`` each,
inside the 30 s emit budget: 492 directories per call on the operator session
of 2026-10-01, growing for as long as the session lives. The run id is now
remembered the first time the sidecar is found.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_LIB_DIR = _REPO_ROOT / "plugins" / "onex" / "hooks" / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import hook_claude_capture as capture_mod  # noqa: E402
import hook_emit_health as health  # noqa: E402
import hook_emit_journal as journal  # noqa: E402

pytestmark = pytest.mark.unit

_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "hooks" / "claude_hook_capture"
_SESSION = "11111111-2222-3333-4444-555555555555"


@pytest.fixture(autouse=True)
def _capture_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(capture_mod.OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(capture_mod, "lane_grant_pending", lambda: False)


@pytest.fixture
def jdir(tmp_path: Path) -> Path:
    directory = tmp_path / "state" / "hook_emit_journal"
    directory.mkdir(parents=True)
    health.write_status(
        directory.parent / health.STATUS_FILENAME,
        health.ModelDrainerStatus(
            last_cycle_at=1.0,
            last_publish_at=None,
            published_total=0,
            pid=1,
            publishable_event_types=("hook.event",),
        ),
    )
    return directory


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "projects" / "-fixture"
    (path / _SESSION / "subagents" / "workflows").mkdir(parents=True)
    return path


def _sidecar_body(phase: str | None = "implementation") -> dict[str, Any]:
    body: dict[str, Any] = {
        "agentType": "workflow-subagent",
        "description": "fixture lane",
        "model": "opus",
        "requestNonInteractive": False,
        "requestShape": "foreground",
        "spawnDepth": 1,
    }
    if phase is not None:
        body["workflowPhase"] = phase
    return body


def _write_sidecar(project: Path, agent_id: str, run_id: str | None) -> Path:
    subagents = project / _SESSION / "subagents"
    target = subagents / "workflows" / run_id if run_id else subagents
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"agent-{agent_id}.meta.json"
    path.write_text(json.dumps(_sidecar_body(None if run_id is None else "build")))
    return path


def _stdin(project: Path, agent_id: str) -> dict[str, Any]:
    stdin: dict[str, Any] = json.loads(
        (_FIXTURES / "stdin" / "PostToolUse.json").read_text(encoding="utf-8")
    )
    stdin["session_id"] = _SESSION
    stdin["transcript_path"] = str(project / f"{_SESSION}.jsonl")
    stdin["agent_id"] = agent_id
    stdin["agent_type"] = "workflow-subagent"
    return stdin


def _lineages(journal_dir: Path) -> list[dict[str, Any]]:
    lineages: list[dict[str, Any]] = []
    for entry in journal.list_pending(journal_dir):
        if entry.record.event_type != capture_mod.HOOK_EVENT_TYPE:
            continue
        lineage = dict(entry.record.payload)["lineage"]
        assert isinstance(lineage, dict)
        lineages.append(lineage)
    return lineages


class _GlobCounter:
    """Counts searches (``os.scandir``) of a ``workflows`` directory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        original = os.scandir

        def counting(path: Any = ".") -> Any:
            if Path(path).name == "workflows":
                self.calls += 1
            return original(path)

        monkeypatch.setattr(os, "scandir", counting)


def _many_runs(project: Path, count: int) -> None:
    workflows = project / _SESSION / "subagents" / "workflows"
    for index in range(count):
        (workflows / f"wf_other-{index:03d}").mkdir()


def test_the_run_is_searched_once_then_read_from_the_index(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _many_runs(project, 40)
    _write_sidecar(project, "aworkflow01", "wf_target-001")
    globs = _GlobCounter(monkeypatch)

    for _ in range(5):
        assert (
            capture_mod.capture(_stdin(project, "aworkflow01"), journal_dir=jdir) == 1
        )

    assert globs.calls == 1, "only the first hook call of the agent may search"
    lineages = _lineages(jdir)
    assert len(lineages) == 5
    assert {lin["workflow_run_id"] for lin in lineages} == {"wf_target-001"}
    entry = capture_mod.sidecar_index_dir_for(jdir) / _SESSION / "aworkflow01"
    assert entry.read_text(encoding="utf-8") == "wf_target-001"


def test_a_task_agent_never_reaches_the_workflow_runs(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _many_runs(project, 10)
    _write_sidecar(project, "ataskagent1", None)
    globs = _GlobCounter(monkeypatch)

    assert capture_mod.capture(_stdin(project, "ataskagent1"), journal_dir=jdir) == 1

    assert globs.calls == 0
    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] is None
    assert lineage["agent_type"] == "workflow-subagent"


def test_an_index_entry_naming_no_sidecar_falls_back_to_the_search(
    project: Path, jdir: Path
) -> None:
    _write_sidecar(project, "aworkflow02", "wf_real-002")
    entry = capture_mod.sidecar_index_dir_for(jdir) / _SESSION / "aworkflow02"
    entry.parent.mkdir(parents=True)
    entry.write_text("wf_gone-999")

    assert capture_mod.capture(_stdin(project, "aworkflow02"), journal_dir=jdir) == 1

    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_real-002"
    assert entry.read_text(encoding="utf-8") == "wf_real-002"


def test_an_index_entry_cannot_point_outside_the_session(
    project: Path, jdir: Path
) -> None:
    _write_sidecar(project, "aworkflow03", "wf_real-003")
    entry = capture_mod.sidecar_index_dir_for(jdir) / _SESSION / "aworkflow03"
    entry.parent.mkdir(parents=True)
    entry.write_text("../../../elsewhere")

    assert capture_mod.capture(_stdin(project, "aworkflow03"), journal_dir=jdir) == 1

    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_real-003"


def test_a_miss_prunes_session_indexes_untouched_for_a_week(
    project: Path, jdir: Path
) -> None:
    index = capture_mod.sidecar_index_dir_for(jdir)
    stale = index / "stale-session"
    fresh = index / "fresh-session"
    for directory in (stale, fresh):
        directory.mkdir(parents=True)
        (directory / "aagent").write_text("wf_x")
    old = time.time() - capture_mod.SIDECAR_INDEX_STALE_AFTER_S - 60
    os.utime(stale, (old, old))
    _write_sidecar(project, "aworkflow04", "wf_real-004")

    assert capture_mod.capture(_stdin(project, "aworkflow04"), journal_dir=jdir) == 1

    assert not stale.exists()
    assert (fresh / "aagent").is_file()
    assert (index / _SESSION / "aworkflow04").is_file()


# ---------------------------------------------------------------------------
# a miss is O(1) on a slow filesystem (OMN-20118)
# ---------------------------------------------------------------------------


class _SlowScandir:
    """``os.scandir`` whose every entry costs ``delay`` seconds, and a call count."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, delay: float, only: str | None = None
    ) -> None:
        self.calls = 0
        original = os.scandir

        def slow(path: Any = ".") -> Any:
            if only is not None and Path(path).name != only:
                return original(path)
            self.calls += 1
            inner = original(path)

            class _Iter:
                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *exc: Any) -> None:
                    inner.close()

                def __iter__(self) -> Iterator[Any]:
                    for item in inner:
                        time.sleep(delay)
                        yield item

            return _Iter()

        monkeypatch.setattr(os, "scandir", slow)


def test_a_miss_on_a_slow_filesystem_is_searched_once_and_bounded(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _many_runs(project, 400)  # 400 x 20 ms = 8 s unbounded
    monkeypatch.setattr(capture_mod, "SIDECAR_SCAN_BUDGET_S", 0.3)
    slow = _SlowScandir(monkeypatch, 0.02, only="workflows")

    started = time.monotonic()
    assert capture_mod.capture(_stdin(project, "anosidecar1"), journal_dir=jdir) == 1
    first = time.monotonic() - started
    searches = slow.calls

    started = time.monotonic()
    for _ in range(5):
        assert (
            capture_mod.capture(_stdin(project, "anosidecar1"), journal_dir=jdir) == 1
        )
    later = time.monotonic() - started

    assert first < 5, f"one capture took {first:.1f}s against the 30 s budget"
    assert slow.calls == searches, "a recorded miss must not search again"
    assert later < 1, f"five more captures took {later:.1f}s"
    entry = capture_mod.sidecar_index_dir_for(jdir) / _SESSION / "anosidecar1"
    assert entry.read_text(encoding="utf-8").startswith("!miss ")


def test_an_expired_miss_is_searched_again(project: Path, jdir: Path) -> None:
    entry = capture_mod.sidecar_index_dir_for(jdir) / _SESSION / "aworkflow05"
    entry.parent.mkdir(parents=True)
    old = time.time() - capture_mod.SIDECAR_MISS_TTL_S - 60
    entry.write_text(f"!miss {old}")
    _write_sidecar(project, "aworkflow05", "wf_late-005")

    assert capture_mod.capture(_stdin(project, "aworkflow05"), journal_dir=jdir) == 1

    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_late-005"


def test_the_session_directory_is_not_globbed_project_wide_twice(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(50):
        (project.parent / f"-other-{index:02d}").mkdir()
    _write_sidecar(project, "ataskagent2", None)
    monkeypatch.setenv(
        capture_mod.lane_attribution.CLAUDE_PROJECTS_ENV, str(project.parent)
    )
    stdin = _stdin(project, "ataskagent2")
    del stdin["transcript_path"]
    slow = _SlowScandir(monkeypatch, 0.0, only=project.parent.name)

    for _ in range(4):
        assert capture_mod.capture(stdin, journal_dir=jdir) == 1

    assert slow.calls == 1, "the project directory is found once, then indexed"
    assert {lin["agent_type"] for lin in _lineages(jdir)} == {"workflow-subagent"}


# ---------------------------------------------------------------------------
# the hook input names the sidecar: read it before any directory walk
# ---------------------------------------------------------------------------


def _own_transcript(project: Path, agent_id: str, run_id: str) -> str:
    return str(
        project
        / _SESSION
        / "subagents"
        / "workflows"
        / run_id
        / f"agent-{agent_id}.jsonl"
    )


def test_the_agent_transcript_path_names_the_sidecar_without_a_search(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _many_runs(project, 40)
    _write_sidecar(project, "aworkflow06", "wf_direct-006")
    stdin = _stdin(project, "aworkflow06")
    stdin["agent_transcript_path"] = _own_transcript(
        project, "aworkflow06", "wf_direct-006"
    )
    globs = _GlobCounter(monkeypatch)

    assert capture_mod.capture(stdin, journal_dir=jdir) == 1

    assert globs.calls == 0, "the input named the sidecar; nothing may be listed"
    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_direct-006"


def test_a_transcript_that_is_the_agents_own_names_its_sidecar(
    project: Path, jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _many_runs(project, 40)
    _write_sidecar(project, "aworkflow07", "wf_direct-007")
    stdin = _stdin(project, "aworkflow07")
    stdin["transcript_path"] = _own_transcript(project, "aworkflow07", "wf_direct-007")
    globs = _GlobCounter(monkeypatch)

    assert capture_mod.capture(stdin, journal_dir=jdir) == 1

    assert globs.calls == 0, "the input named the sidecar; nothing may be listed"
    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_direct-007"


def test_an_input_path_naming_another_agent_is_not_read(
    project: Path, jdir: Path
) -> None:
    _write_sidecar(project, "aworkflow08", "wf_mine-008")
    _write_sidecar(project, "aworkflow09", "wf_theirs-009")
    stdin = _stdin(project, "aworkflow08")
    stdin["agent_transcript_path"] = _own_transcript(
        project, "aworkflow09", "wf_theirs-009"
    )

    assert capture_mod.capture(stdin, journal_dir=jdir) == 1

    (lineage,) = _lineages(jdir)
    assert lineage["workflow_run_id"] == "wf_mine-008"

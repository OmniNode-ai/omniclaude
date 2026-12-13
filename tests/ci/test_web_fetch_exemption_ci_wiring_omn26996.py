# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-26996: a named CI step runs the web-fetch exemption tests.

The 2026-12-06T18:03:23Z ruling (hooks must not block a background web fetch)
is mechanized by the model guard exemption and its tests. The ruling audit
reads a mechanism as wired only when a workflow job references its path, and
the hooks shards deal ``tests/hooks`` files by duration without naming any.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
EXEMPTION_TEST = "tests/hooks/test_web_fetch_agent_exemption.py"
GUARD_TEST = "tests/hooks/test_workflow_model_guard.py"


def _steps_running(path: str) -> list[dict[str, object]]:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return [
        step
        for job in jobs.values()
        for step in job.get("steps", [])
        if path in str(step.get("run", ""))
    ]


def test_exemption_tests_run_in_a_named_ci_step() -> None:
    steps = _steps_running(EXEMPTION_TEST)
    assert steps, f"no ci.yml step runs {EXEMPTION_TEST}"
    assert all("OMN-26996" in str(s.get("name", "")) for s in steps)


def test_model_guard_web_fetch_cases_run_in_the_same_step() -> None:
    steps = _steps_running(EXEMPTION_TEST)
    assert any(
        GUARD_TEST in str(s["run"]) and "web_fetch" in str(s["run"]) for s in steps
    )

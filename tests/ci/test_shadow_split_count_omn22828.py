# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The shadow unit suite runs in enough parts to fit its 20 minute cap (OMN-22828).

With two parts, part 2 of ``tests+coverage (shadow)`` was cancelled at the cap
on three pull requests, with pytest at 97 to 99 percent after about 1190 s.
Part 1 of the same runs took 916 to 1029 s of pytest, and 1104 s on a fourth.
The figures below come from those job logs. The cap stays where it is; the
number of parts is what has to hold.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SHADOW_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "product-readiness-shadow.yml"

CAP_MINUTES = 20
#: Slowest measured part 1 (1104 s) plus the longest cut-off part 2 (1190 s).
SUITE_PYTEST_SECONDS = 1104 + 1190
#: Checkout, sync, node generation and collection, before the first test.
SETUP_SECONDS = 90
#: Parts are cut by test count, so one part can be slower than the mean.
SLOWEST_OVER_MEAN = 1.3
#: A part may use this share of the cap; the rest is room for the suite to grow.
CAP_SHARE = 0.8


def slowest_part_seconds(parts: int) -> float:
    return SETUP_SECONDS + SUITE_PYTEST_SECONDS / parts * SLOWEST_OVER_MEAN


def _job() -> dict[str, Any]:
    workflow = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    job: dict[str, Any] = workflow["jobs"]["tests-shadow"]
    return job


def _parts() -> list[int]:
    parts: list[int] = _job()["strategy"]["matrix"]["split"]
    return parts


def _pytest_command() -> str:
    commands = [
        step["run"]
        for step in _job()["steps"]
        if "uv run pytest" in step.get("run", "")
    ]
    assert len(commands) == 1
    command: str = commands[0]
    return command


def test_two_parts_do_not_fit_the_measured_suite() -> None:
    """Control: the count that was cancelled is refused by the same arithmetic."""
    assert slowest_part_seconds(2) > CAP_MINUTES * 60


def test_each_part_fits_under_the_cap() -> None:
    assert slowest_part_seconds(len(_parts())) <= CAP_MINUTES * 60 * CAP_SHARE


def test_the_cap_is_unchanged() -> None:
    assert _job()["timeout-minutes"] == CAP_MINUTES


def test_every_test_still_runs() -> None:
    """The matrix is exactly the groups of ``--splits``, over the same selection."""
    parts = _parts()
    assert parts == list(range(1, len(parts) + 1))
    assert _pytest_command().split() == [
        *("uv", "run", "pytest", "tests/"),
        *("-m", '"unit', "and", "not", 'integration"', "-q", "--no-header"),
        *("--splits", str(len(parts))),
        *("--group", "${{", "matrix.split", "}}"),
    ]
    assert "exclude" not in _job()["strategy"]["matrix"]


def test_the_job_name_states_the_part_count() -> None:
    assert _job()["name"].endswith(f"(split ${{{{ matrix.split }}}}/{len(_parts())})")


def test_no_part_is_skipped_or_narrowed() -> None:
    """A condition on the pytest step, or a variable beside it, can drop tests."""
    job = _job()
    (step,) = [s for s in job["steps"] if "uv run pytest" in s.get("run", "")]
    assert "if" not in step
    assert "env" not in step
    assert "env" not in job


def test_no_workflow_variable_narrows_a_part() -> None:
    """A workflow-level ``PYTEST_ADDOPTS`` reaches every part the same way."""
    workflow = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    assert "PYTEST_ADDOPTS" not in workflow.get("env", {})


def test_nothing_around_a_part_cuts_it_or_masks_its_result() -> None:
    """A step timeout, an exported variable or a forced conclusion is refused."""
    job = _job()
    (step,) = [s for s in job["steps"] if "uv run pytest" in s.get("run", "")]
    assert set(step) == {"name", "run"}
    assert all("GITHUB_ENV" not in s.get("run", "") for s in job["steps"])
    assert "continue-on-error" not in job
    workflow = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    (emit,) = [
        s
        for s in workflow["jobs"]["reason-graph"]["steps"]
        if "TESTS_CONCLUSION" in s.get("env", {})
    ]
    assert emit["env"]["TESTS_CONCLUSION"] == "${{ needs.tests-shadow.result }}"


def test_every_part_starts_and_nothing_before_pytest_removes_tests() -> None:
    """A narrower ``if``, a ``needs`` that can skip the job, a shell that only
    parses, or one more step before pytest leaves tests out while the job is green.
    """
    workflow = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    assert "defaults" not in workflow
    job = _job()
    assert set(job) == {
        *("if", "name", "runs-on", "timeout-minutes", "strategy", "steps"),
    }
    assert job["if"] == "${{ !github.event.pull_request.draft }}"
    assert job["strategy"] == {"fail-fast": False, "matrix": {"split": _parts()}}
    assert [step.get("uses", step.get("run")) for step in job["steps"][:-1]] == [
        "actions/checkout@v7",
        "astral-sh/setup-uv@v7",
        "actions/setup-python@v7",
        'uv sync --frozen --group dev --python "${PYTHON_VERSION}"',
        "uv run python scripts/generate_skill_node.py --all",
    ]
    assert [step.get("with") for step in job["steps"]] == [
        None,
        {"version": "0.6.1"},
        {"python-version": "3.12"},
        None,
        None,
        None,
    ]
    assert not [s for s in job["steps"] if set(s) - {"name", "uses", "with", "run"}]
    assert job["steps"][-1]["run"] == _pytest_command()


@pytest.mark.parametrize(("conclusion", "red"), [("success", False), ("failure", True)])
def test_a_failed_part_turns_the_reason_graph_red(
    tmp_path: Path, conclusion: str, red: bool
) -> None:
    """The step's own script, run as the runner runs it, with only the suite's
    conclusion changed."""
    workflow = yaml.safe_load(SHADOW_WORKFLOW.read_text(encoding="utf-8"))
    graph = workflow["jobs"]["reason-graph"]
    assert "tests-shadow" in graph["needs"]
    (emit,) = [s for s in graph["steps"] if "TESTS_CONCLUSION" in s.get("env", {})]
    assert "continue-on-error" not in emit
    (tmp_path / "scripts").symlink_to(REPO_ROOT / "scripts")
    (tmp_path / "bin").mkdir()
    python = tmp_path / "bin" / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{python.parent}:{os.environ['PATH']}",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "step-summary.md"),
        "HEAD_SHA": "a" * 40,
        "LINT_CONCLUSION": "success",
        "TYPECHECK_CONCLUSION": "success",
        "SECURITY_CONCLUSION": "success",
        "TESTS_CONCLUSION": conclusion,
    }
    done = subprocess.run(
        ["bash", "-e", "-c", emit["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode != 0) is red, done.stdout + done.stderr
    assert ("::error" in done.stdout) is red, done.stdout
    assert ("READY" in done.stdout) is not red, done.stdout

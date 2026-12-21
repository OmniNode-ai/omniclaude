# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""No scheduled job in this public repository asks for an internal runner (OMN-28141).

RULING 2026-11-05: public repositories stay off internal runners. The ten-minute job
"Record red dev heads" (job id ``dev-head-red-alert``) in ``auto-merge-stale-poller.yml``
read ``OMNI_LAB_BUS_RUNS_ON_JSON`` with the internal runner label set as its fallback.
A public repository has no internal runner, so 126 of its runs queued from 2026-12-20
and none started. Its one input, the latest push run of the infrastructure repository's
CI on ``dev``, has not changed since 2026-12-15, when the push trigger on ``dev`` was
replaced by a daily schedule (OMN-26826); and a private tick already answers a red dev
head: the webhook ingress verdict becomes a dev-head-red event that the pull request
lifecycle orchestrator turns into one cause lane per red.

The job and its node are retired, not moved. This test keeps them gone and refuses the
same shape anywhere else: a workflow that runs on a schedule and whose job selects an
internal runner, whether by label or by the lab variables.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
POLLER = WORKFLOWS_DIR / "auto-merge-stale-poller.yml"

# What marks a runner selection that a public repository can never start.
INTERNAL_RUNNER_MARKERS = (
    "self-hosted",
    "omnibase-ci",
    "OMNI_LAB_BUS_RUNS_ON_JSON",
    "OMNI_HOSTILE_REVIEW_RUNS_ON_JSON",
)


def _load(path: Path) -> dict[Any, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), path.name
    return loaded


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key `on` as the boolean True.
    on = workflow.get(True, workflow.get("on"))
    return on if isinstance(on, dict) else {}


def scheduled_internal_runner_jobs(workflow: dict[Any, Any]) -> list[str]:
    """Job ids of a scheduled workflow whose ``runs-on`` selects an internal runner."""
    if "schedule" not in _triggers(workflow):
        return []
    jobs = workflow.get("jobs")
    if not isinstance(jobs, dict):
        return []
    found: list[str] = []
    for job_id, job in jobs.items():
        runs_on = re.sub(r"\s+", " ", str(job.get("runs-on", ""))) if job else ""
        if any(marker in runs_on for marker in INTERNAL_RUNNER_MARKERS):
            found.append(str(job_id))
    return found


def _workflow_paths() -> list[Path]:
    return sorted(
        [*WORKFLOWS_DIR.glob("*.yml"), *WORKFLOWS_DIR.glob("*.yaml")],
        key=lambda path: path.name,
    )


@pytest.mark.parametrize("path", _workflow_paths(), ids=lambda path: path.name)
def test_no_scheduled_job_selects_an_internal_runner(path: Path) -> None:
    offenders = scheduled_internal_runner_jobs(_load(path))
    assert offenders == [], (
        f"{path.name}: scheduled job(s) {offenders} select an internal runner in a "
        "public repository, so every scheduled run queues and none starts "
        "(RULING 2026-11-05)"
    )


def test_detector_sees_the_job_this_ticket_retired() -> None:
    """Positive control: the exact runs-on the retired job carried is found."""
    retired = {
        "on": {"schedule": [{"cron": "*/10 * * * *"}]},
        "jobs": {
            "dev-head-red-alert": {
                "runs-on": (
                    "${{ fromJSON(vars.OMNI_LAB_BUS_RUNS_ON_JSON || "
                    """'["self-hosted","omnibase-ci"]') }}"""
                )
            }
        },
    }
    assert scheduled_internal_runner_jobs(retired) == ["dev-head-red-alert"]
    literal = {
        "on": {"schedule": [{"cron": "0 * * * *"}]},
        "jobs": {"audit": {"runs-on": ["self-hosted", "linux"]}},
    }
    assert scheduled_internal_runner_jobs(literal) == ["audit"]


def test_detector_leaves_hosted_and_unscheduled_workflows() -> None:
    """Negative controls: a hosted scheduled job and an unscheduled lab job pass."""
    hosted = {
        "on": {"schedule": [{"cron": "0 * * * *"}]},
        "jobs": {"audit": {"runs-on": "ubuntu-latest"}},
    }
    assert scheduled_internal_runner_jobs(hosted) == []
    unscheduled = {
        "on": {"pull_request": {}},
        "jobs": {"review": {"runs-on": ["self-hosted"]}},
    }
    assert scheduled_internal_runner_jobs(unscheduled) == []


def test_poller_keeps_its_own_fifteen_minute_schedule_and_nothing_else() -> None:
    workflow = _load(POLLER)
    triggers = _triggers(workflow)
    assert triggers["schedule"] == [{"cron": "*/15 * * * *"}]
    assert list(workflow["jobs"]) == ["poll-and-enqueue"]
    dispatch = triggers["workflow_dispatch"]
    assert not dispatch or "inputs" not in dispatch, (
        "the dry-run input belonged to the retired monitor job"
    )


def test_the_retired_monitor_node_and_its_job_are_gone() -> None:
    node = REPO_ROOT / "src" / "omniclaude" / "nodes" / "node_dev_head_monitor_effect"
    assert not node.exists()
    assert "dev-head-red-alert" not in POLLER.read_text(encoding="utf-8")

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A scheduled or dispatched run here never reads a runner variable (OMN-22949 AC4).

This repository is public and the self-hosted runners take private repositories
only. A ``runs-on`` that reads an organisation or repository variable hands the
choice to whoever writes that variable, and a self-hosted value leaves every
scheduled run queued with no runner to take it. So for the ``schedule`` and
``workflow_dispatch`` events each job must pick a GitHub-hosted label written in
the file. Pull request and merge queue routing is not judged here.

Scope: this repository's workflow files only.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOWS_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"

HOSTED_LABEL = re.compile(r"(ubuntu|macos|windows)-[a-z0-9.-]+")

# The leading arm that settles a schedule or dispatch run before any variable is
# read: GitHub evaluates ``&&`` before ``||`` and stops at the first truthy value.
UNATTENDED_ARM = re.compile(
    r"\$\{\{ \(github\.event_name == 'schedule' \|\| "
    r"github\.event_name == 'workflow_dispatch'\) && "
    r"'(?:ubuntu|macos|windows)-[a-z0-9.-]+' \|\| .+ \}\}"
)


def _load(path: Path) -> dict[Any, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), path.name
    return loaded


def _is_scheduled(workflow: dict[Any, Any]) -> bool:
    # PyYAML reads the bare key `on` as the boolean True.
    on = workflow.get(True, workflow.get("on"))
    return isinstance(on, dict) and "schedule" in on


def _hosted_when_unattended(runs_on: object) -> bool:
    if not isinstance(runs_on, str):
        return False
    text = " ".join(runs_on.split())
    return bool(HOSTED_LABEL.fullmatch(text) or UNATTENDED_ARM.fullmatch(text))


def unhosted_scheduled_jobs(
    workflow: dict[Any, Any], directory: Path = WORKFLOWS_DIR
) -> list[str]:
    """Jobs of a scheduled workflow that are not pinned hosted for those events."""
    if not _is_scheduled(workflow):
        return []
    found: list[str] = []
    for job_id, job in workflow["jobs"].items():
        uses = job.get("uses")
        if uses is None:
            if not _hosted_when_unattended(job.get("runs-on")):
                found.append(str(job_id))
        elif not str(uses).startswith("./"):
            found.append(str(job_id))  # a callee this test cannot read
        else:
            callee = _load(directory / Path(str(uses)).name)
            found.extend(
                f"{job_id}/{inner}"
                for inner, body in callee["jobs"].items()
                if not _hosted_when_unattended(body.get("runs-on"))
            )
    return found


def test_scheduled_public_self_hosted_real_tree_reads_zero() -> None:
    scheduled = {
        path.name: workflow
        for path in sorted(WORKFLOWS_DIR.glob("*.y*ml"))
        if _is_scheduled(workflow := _load(path))
    }
    assert "auto-merge-stale-poller.yml" in scheduled
    offenders = {
        name: jobs
        for name, workflow in scheduled.items()
        if (jobs := unhosted_scheduled_jobs(workflow))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "runs_on",
    [
        ["self-hosted", "omnibase-ci"],
        """${{ fromJSON(vars.OMNI_TRUSTED_CI_RUNS_ON_JSON || '["ubuntu-latest"]') }}""",
        "${{ (github.event_name == 'schedule' || github.event_name == "
        "'workflow_dispatch') && 'self-hosted' || 'ubuntu-latest' }}",
    ],
)
def test_scheduled_public_self_hosted_planted_job_is_reported(runs_on: object) -> None:
    workflow = {
        "on": {"schedule": [{"cron": "0 * * * *"}]},
        "jobs": {"planted": {"runs-on": runs_on}},
    }
    assert unhosted_scheduled_jobs(workflow) == ["planted"]


def test_scheduled_public_self_hosted_hosted_and_unscheduled_pass() -> None:
    guarded = (
        "${{ (github.event_name == 'schedule' || github.event_name == "
        "'workflow_dispatch') && 'ubuntu-latest' || fromJSON(vars.X) }}"
    )
    for runs_on in ("ubuntu-latest", "macos-15", guarded):
        scheduled = {"on": {"schedule": []}, "jobs": {"a": {"runs-on": runs_on}}}
        assert unhosted_scheduled_jobs(scheduled) == []
    unscheduled = {"on": {"push": {}}, "jobs": {"a": {"runs-on": ["self-hosted"]}}}
    assert unhosted_scheduled_jobs(unscheduled) == []

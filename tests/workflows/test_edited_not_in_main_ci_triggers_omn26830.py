# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A description edit must not restart main CI (OMN-26830).

``edited`` fires on every title or body change, so listing it among the
``pull_request`` types of a workflow that never reads the title or body
restarts the whole run for nothing. Only the job that reads the body runs on
``edited``, from its own file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
BODY_JOB_NAME = "PR Failure Citations (OMN-18782)"
# Workflows that run on a description edit because they read the title or body.
READS_TITLE_OR_BODY = frozenset(
    {
        "call-repo-evidence-gate.yml",
        "call-reject-skip.yml",
        "closes-ref-gate.yml",
        "main-target-guard.yml",
        "non-dev-base-guard.yml",
        "pr-failure-citations.yml",
        "pr-title-check.yml",
        "reject-deploy-gate-skip.yml",
        "validate-pr-contracts.yml",
    }
)


def _load(name: str) -> dict[str, Any]:
    loaded = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return cast("dict[str, Any]", loaded)


def _pr_types(name: str) -> list[str]:
    """The ``pull_request`` types of a workflow; empty when it has none."""
    workflow = _load(name)
    # PyYAML reads the bare key ``on`` as boolean True.
    triggers = workflow.get("on", workflow.get(True))
    if not isinstance(triggers, dict):
        return []
    pull_request = triggers.get("pull_request")
    if not isinstance(pull_request, dict):
        return []
    return list(pull_request.get("types", []))


def test_main_ci_does_not_list_edited() -> None:
    types = _pr_types("ci.yml")
    assert "edited" not in types
    assert {"opened", "synchronize", "reopened"} <= set(types)


def test_only_body_reading_workflows_list_edited() -> None:
    offenders = sorted(
        p.name
        for p in WORKFLOWS.glob("*.yml")
        if "edited" in _pr_types(p.name) and p.name not in READS_TITLE_OR_BODY
    )
    assert offenders == []


def test_body_job_runs_from_its_own_file_on_edited() -> None:
    wf = _load("pr-failure-citations.yml")
    assert "edited" in _pr_types("pr-failure-citations.yml")
    assert "github.workflow" in wf["concurrency"]["group"]
    names = {
        str(j["name"]).rsplit("|| '", 1)[-1].removesuffix("' }}")
        for j in wf["jobs"].values()
    }
    assert BODY_JOB_NAME in names
    assert BODY_JOB_NAME not in {
        str(j.get("name")).rsplit("|| '", 1)[-1].removesuffix("' }}")
        for j in _load("ci.yml")["jobs"].values()
    }

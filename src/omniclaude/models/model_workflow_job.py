# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One workflow job, as the advisory job gate reads it (OMN-18777).

Standard-library models keep the exported gate usable with only PyYAML installed.
"""

from dataclasses import dataclass

from omniclaude.models.model_workflow_step import ModelWorkflowStep


@dataclass(frozen=True)
class ModelWorkflowJob:
    """A job, located, with what it needs, runs and can be required as."""

    path: str
    line: int
    key: str
    job_id: str
    name: str | None
    contexts: tuple[str, ...]
    needs: tuple[str, ...]
    verification: bool
    pr_reachable: bool
    run_text: tuple[str, ...]
    steps: tuple[ModelWorkflowStep, ...]
    may_fail_quietly: bool

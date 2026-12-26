# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The question whether an enforced job fails on another workflow's result (OMN-28420)."""

from dataclasses import dataclass

from omniclaude.models.model_workflow_job import ModelWorkflowJob


@dataclass(frozen=True)
class ModelAdvisoryEnforcementRequest:
    """A job no required context names, and the enforced jobs that might read it.

    ``siblings`` counts the other jobs in the outside job's workflow, and
    ``test_commands`` is the pattern of a command that runs a verification.
    """

    outside: ModelWorkflowJob
    siblings: int
    readers: tuple[ModelWorkflowJob, ...]
    test_commands: str

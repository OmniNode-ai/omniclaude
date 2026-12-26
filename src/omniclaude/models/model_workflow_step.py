# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One step of a workflow job, as the advisory job gate reads it (OMN-28420)."""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class ModelWorkflowStep:
    """The parts of a step that decide what its result can fail."""

    step_id: str | None
    condition: str | None
    run: str
    env: Mapping[str, str]
    may_fail_quietly: bool

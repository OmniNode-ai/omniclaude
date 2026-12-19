# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One canonical clone whose in-progress state the sync reads (OMN-20861).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelCloneSyncLockRequest(BaseModel):
    """The clone, its git dir and the wall-clock reading its lock age is judged against."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    clone: str = Field(description="The canonical clone's working tree.")
    git_dir: str = Field(description="The clone's absolute git dir.")
    now: float = Field(
        description="Wall clock, seconds since the epoch, read by the caller."
    )
    probe_seconds: float = Field(description="Bound on each probe the read starts.")

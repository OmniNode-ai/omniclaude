# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""What the sync reads from a clone's in-progress state (OMN-20861).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelCloneSyncLockResult(BaseModel):
    """None reason: nothing in progress, or a stranded index.lock was removed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: str | None = Field(
        default=None, description="Why the clone is mid-operation; None when it is not."
    )

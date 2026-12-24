# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The overlay block of the code graph search guard; no field has a default (OMN-26202)."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_mode import (
    EnumSearchGuardMode,
)


class ModelSearchGuardSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: EnumSearchGuardMode
    switch_date: date
    lookup_timeout_seconds: float = Field(gt=0, le=10)
    #: The repository asked when a search covers a whole root and names none.
    default_repo: str = Field(min_length=1)

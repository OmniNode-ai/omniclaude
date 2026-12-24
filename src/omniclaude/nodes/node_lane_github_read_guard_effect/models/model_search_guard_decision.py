# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The verdict on one search call (OMN-26202)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_reason import (
    EnumSearchGuardReason,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_verdict import (
    EnumSearchGuardVerdict,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_candidate import (
    ModelSearchCandidate,
)


class ModelSearchGuardDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: EnumSearchGuardVerdict
    reason: EnumSearchGuardReason
    graph_command: str = ""
    message: str = ""
    #: Set when the graph has to be asked before there is a verdict.
    candidate: ModelSearchCandidate | None = None

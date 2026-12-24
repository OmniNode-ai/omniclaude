# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One PreToolUse search call and where it runs (OMN-26202)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_graph_answer import (
    ModelGraphAnswer,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_settings import (
    ModelSearchGuardSettings,
)


class ModelSearchGuardRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    #: Grep and Glob operands; ``command`` is the Bash command.
    pattern: str = ""
    path: str = ""
    glob: str = ""
    command: str = ""
    cwd: str
    registry_root: str
    settings: ModelSearchGuardSettings
    #: The graph's reply to the candidate; absent on the first pass.
    answer: ModelGraphAnswer | None = None

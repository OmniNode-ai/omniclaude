# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One PreToolUse Linear tool call, as the lane write guard judges it (OMN-27989)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from omniclaude.nodes.node_lane_github_read_guard_effect.enums import EnumSessionMode


class ModelLaneLinearWriteRequest(BaseModel):
    """The tool name and the facts that say whether its caller is a lane.

    No environment VALUE and no tool input is carried: lane_markers holds only the
    names of the lane marker variables that are set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str = Field(description="The PreToolUse tool_name.")
    agent_id: str = Field(
        default="",
        description="The payload's agent_id: set only when a subagent made the call.",
    )
    entrypoint: str = Field(
        default="", description="CLAUDE_CODE_ENTRYPOINT of the session."
    )
    mode: EnumSessionMode = Field(
        default=EnumSessionMode.FULL,
        description="omniclaude_mode of the session: lite has no lanes.",
    )
    lane_markers: tuple[str, ...] = Field(
        default=(),
        description="Names of the lane marker environment variables that are set.",
    )

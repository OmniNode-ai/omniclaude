# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Who is a lane, for the PreToolUse guards (OMN-20916, OMN-27989)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from omniclaude.nodes.node_lane_github_read_guard_effect.enums import EnumSessionMode

#: The gh shim's lane-specific environment markers (scripts/user-bin/gh, _lane_context),
#: without CLAUDECODE, CLAUDE_CODE_SESSION_ID and CLAUDE_CODE_ENTRYPOINT, which every
#: Claude Code session sets, the operator's included.
LANE_ENV_MARKERS: tuple[str, ...] = (
    "ONEX_LANE",
    "ONEX_LANE_ID",
    "ONEX_AGENT_NAME",
    "CLAUDE_AGENT_NAME",
    "CLAUDE_SUBAGENT_NAME",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_MANAGED_BY_NPM",
)

#: Entrypoints of a headless session: claude -p and the Agent SDKs.
HEADLESS_ENTRYPOINT_PREFIX = "sdk-"


class ModelLaneCaller(BaseModel):
    """The facts that say whether a tool call's caller is a lane.

    No environment VALUE is carried: lane_markers holds only the names of the
    lane marker variables that are set.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: EnumSessionMode
    lane_markers: tuple[str, ...] = ()
    agent_id: str = ""
    entrypoint: str = ""

    def lane_reason(self) -> str:
        """Why the caller is a lane, or empty when it is the operator's own session."""
        if self.mode is EnumSessionMode.LITE:
            return ""
        for marker in LANE_ENV_MARKERS:
            if marker in self.lane_markers:
                return f"environment {marker}"
        if self.agent_id:
            return f"subagent {self.agent_id}"
        if self.entrypoint.startswith(HEADLESS_ENTRYPOINT_PREFIX):
            return f"headless entrypoint {self.entrypoint}"
        return ""

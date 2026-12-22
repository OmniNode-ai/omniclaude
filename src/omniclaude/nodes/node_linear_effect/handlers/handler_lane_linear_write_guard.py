# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Refuse a lane's direct Linear tool write, naming the ticketing node verb (OMN-27989).

RULING 2026-12-15T13:23:27Z: all Linear access goes through the runtime's ticketing
node, never a worker calling the Linear tools or API. A lane is what
node_lane_github_read_guard_effect calls a lane (an env marker, a subagent call or
a headless entrypoint, never in lite mode). The operator's interactive session and
every read pass.
"""

from __future__ import annotations

from omniclaude.models.model_lane_caller import ModelLaneCaller
from omniclaude.nodes.node_linear_effect.models.model_lane_linear_write_decision import (
    ModelLaneLinearWriteDecision,
)
from omniclaude.nodes.node_linear_effect.models.model_lane_linear_write_request import (
    ModelLaneLinearWriteRequest,
)

_TOOL_PREFIX = "mcp__linear-server__"

#: A tool of the Linear server whose name starts with one of these writes.
_WRITE_PREFIXES: tuple[str, ...] = (
    "archive_",
    "create_",
    "delete_",
    "remove_",
    "save_",
    "unarchive_",
    "update_",
)

_ISSUE_VERBS = (
    "`onex ticket create` for a new ticket, `onex ticket transition <ticket> "
    "--state <state>` for a state change, `onex ticket append-criteria`, "
    "`replace-criterion` or `remove-criterion` for acceptance criteria; a change to "
    "any other field has no ticketing node verb, so report it to the orchestrator"
)
_COMMENT_VERB = "`onex ticket comment <ticket> --body-file <file>`"
_NO_VERB = "no ticketing node verb serves this write, so report it to the orchestrator"

_VERBS: dict[str, str] = {
    "create_issue": _ISSUE_VERBS,
    "save_issue": _ISSUE_VERBS,
    "update_issue": _ISSUE_VERBS,
    "create_comment": _COMMENT_VERB,
    "save_comment": _COMMENT_VERB,
}


class HandlerLaneLinearWriteGuard:
    """Judge one Linear tool call. Pure: no I/O."""

    def handle(
        self, request: ModelLaneLinearWriteRequest
    ) -> ModelLaneLinearWriteDecision:
        tool = request.tool_name.removeprefix(_TOOL_PREFIX)
        if tool == request.tool_name or not tool.startswith(_WRITE_PREFIXES):
            return ModelLaneLinearWriteDecision(refused=False)
        lane = ModelLaneCaller(
            mode=request.mode,
            lane_markers=request.lane_markers,
            agent_id=request.agent_id,
            entrypoint=request.entrypoint,
        ).lane_reason()
        if not lane:
            return ModelLaneLinearWriteDecision(refused=False)
        return ModelLaneLinearWriteDecision(
            refused=True,
            lane_reason=lane,
            reason=(
                f"REFUSED (OMN-27989): {request.tool_name} writes to Linear from a "
                f"background worker ({lane}). Workers reach Linear through the "
                f"ticketing node only. Use: {_VERBS.get(tool, _NO_VERB)}."
            ),
        )

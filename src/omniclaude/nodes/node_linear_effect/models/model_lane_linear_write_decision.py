# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The lane Linear write guard's verdict for one tool call (OMN-27989)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelLaneLinearWriteDecision(BaseModel):
    """Refused or not, why the caller is a lane, and the refusal naming the node verb."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    refused: bool
    lane_reason: str = Field(
        default="", description="Why the caller is a lane; empty for the operator."
    )
    reason: str = Field(default="", description="The refusal text; empty on allow.")

    def hook_payload(self) -> dict[str, object]:
        """The JSON the hook prints on a refusal: its keys are the wire contract."""
        return {
            "decision": "block",
            "reason": self.reason,
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": self.reason,
            },
        }

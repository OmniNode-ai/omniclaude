#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Process entry of the lane Linear write guard: ``python -m`` this module (OMN-27989).

``pre_tool_use_bash_guards.sh`` pipes the hook payload of a Linear write tool here.
Exit 0 allows (nothing printed), 2 refuses (the block JSON on stdout), 1 is a
payload it cannot judge, which the entrypoint refuses too (fail-closed).
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from omnibase_core.models.container.model_onex_container import ModelONEXContainer
from omnibase_core.utils.util_run_coro_sync import run_coro_sync

from omniclaude.models.model_lane_caller import LANE_ENV_MARKERS
from omniclaude.nodes.node_lane_github_read_guard_effect.enums import EnumSessionMode
from omniclaude.nodes.node_linear_effect.handlers.handler_lane_linear_write_guard import (
    HandlerLaneLinearWriteGuard,
)
from omniclaude.nodes.node_linear_effect.models.model_lane_linear_write_decision import (
    ModelLaneLinearWriteDecision,
)
from omniclaude.nodes.node_linear_effect.models.model_lane_linear_write_request import (
    ModelLaneLinearWriteRequest,
)


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""


def _decide(request: ModelLaneLinearWriteRequest) -> ModelLaneLinearWriteDecision:
    """Resolve the handler from a container and call it."""
    container = ModelONEXContainer()
    try:
        run_coro_sync(
            container.service_registry.register_instance(
                interface=HandlerLaneLinearWriteGuard,
                instance=HandlerLaneLinearWriteGuard(),
            )
        )
        handler = container.get_service(HandlerLaneLinearWriteGuard)
        return handler.handle(request)
    finally:
        container.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lane Linear write guard (OMN-27989)")
    parser.add_argument("--cwd", default="", help="accepted from the entrypoint")
    parser.add_argument(
        "--mode",
        default=EnumSessionMode.FULL.value,
        choices=[mode.value for mode in EnumSessionMode],
        help="omniclaude_mode of the session",
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    try:
        payload = json.loads(sys.stdin.read())
    except ValueError as exc:
        sys.stderr.write(f"lane Linear write guard: unreadable hook payload ({exc})\n")
        return 1
    if not isinstance(payload, dict) or not _string(payload.get("tool_name")):
        sys.stderr.write("lane Linear write guard: hook payload names no tool\n")
        return 1
    decision = _decide(
        ModelLaneLinearWriteRequest(
            tool_name=_string(payload.get("tool_name")),
            agent_id=_string(payload.get("agent_id")),
            entrypoint=os.environ.get("CLAUDE_CODE_ENTRYPOINT", ""),
            mode=EnumSessionMode(args.mode),
            lane_markers=tuple(m for m in LANE_ENV_MARKERS if os.environ.get(m)),
        )
    )
    if decision.refused:
        sys.stdout.write(json.dumps(decision.hook_payload()) + "\n")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

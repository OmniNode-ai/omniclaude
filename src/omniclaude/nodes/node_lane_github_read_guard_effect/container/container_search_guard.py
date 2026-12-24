# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The one place that builds the code graph search guard handler (OMN-26202)."""

from omniclaude.nodes.node_lane_github_read_guard_effect.handlers.handler_code_graph_search_guard import (
    HandlerCodeGraphSearchGuard,
)


def build_search_guard() -> HandlerCodeGraphSearchGuard:
    return HandlerCodeGraphSearchGuard()

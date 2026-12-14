# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A lane's gh read inside sh -c, eval, xargs value options or a variable (OMN-20916)."""

from __future__ import annotations

import pytest

from omniclaude.nodes.node_lane_github_read_guard_effect.enums import (
    EnumLaneGithubReadShape,
    EnumLaneGithubReadVerdict,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.handlers.handler_lane_github_read_guard import (
    HandlerLaneGithubReadGuard,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models import (
    ModelLaneGithubReadRequest,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.runtime_lane_github_read import (
    build_request,
)

pytestmark = pytest.mark.unit

REAL = "/fixture/homebrew/gh"
_ROUTES = build_request({}, {}, "/work")


class _Probe:
    def is_gh_shim(self, path: str) -> bool:
        return False


def _decide(command: str, *, agent_id: str = "a1"):
    request = ModelLaneGithubReadRequest.model_validate(
        {
            "tool_name": "Bash",
            "command": command,
            "entrypoint": "cli",
            "gh_on_path": REAL,
            "gh_routes": _ROUTES.gh_routes,
            "api_routes": _ROUTES.api_routes,
            "agent_id": agent_id,
            "cwd": "/work",
        }
    )
    return HandlerLaneGithubReadGuard(_Probe()).handle(request)


_PLAIN = _decide("gh pr view 1")


def test_plain_gh_pr_view_still_refuses() -> None:
    assert _PLAIN.verdict is EnumLaneGithubReadVerdict.REFUSE
    assert _PLAIN.shape is EnumLaneGithubReadShape.BARE_GH


@pytest.mark.parametrize(
    "command",
    [
        "xargs -I% sh -c 'gh pr view %'",
        "echo 1 | xargs -I% sh -c 'gh pr view %'",
        "bash -c 'gh pr view 1'",
        'zsh -c "gh pr view 1"',
        "dash -c 'echo hi; gh pr view 1'",
        "bash -lc 'gh pr view 1'",
        "sh -c \"bash -c 'gh pr view 1'\"",
        "eval 'gh pr view 1'",
        "eval gh pr view 1",
        "xargs -a ids.txt -I{} gh pr view {}",
        "xargs -d '\\n' -E EOF gh pr view 1",
        "xargs -l 1 gh pr view 1",
        "G=gh; $G pr view 1",
        "G=gh\n${G} pr view 1",
        "G=gh; $(echo $G) pr view 1",
    ],
)
def test_former_allow_shapes_refuse_with_the_plain_text(command: str) -> None:
    decision = _decide(command)
    assert decision.verdict is EnumLaneGithubReadVerdict.REFUSE, command
    assert decision.shape is EnumLaneGithubReadShape.BARE_GH
    assert decision.reason == _PLAIN.reason


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'echo hi'",
        "sh -c 'git status'",
        "bash -c 'onex scm pr-view OmniNode-ai/omniclaude#1'",
        "echo 'gh pr view 1'",
        "git commit -m 'run bash -c \"gh pr view 1\"'",
        "sh -c 'echo gh pr view 1'",
        "grep -n 'sh -c gh pr view' notes.md",
        "G=ls; $G -l",
        "xargs -a ids.txt -I{} echo {}",
        "bash script.sh",
    ],
)
def test_non_gh_commands_and_prose_still_allow(command: str) -> None:
    assert _decide(command).verdict is EnumLaneGithubReadVerdict.ALLOW


def test_nested_real_gh_path_refuses_as_real_gh() -> None:
    decision = _decide("bash -c '/usr/bin/gh pr view 1'")
    assert decision.verdict is EnumLaneGithubReadVerdict.REFUSE
    assert decision.shape is EnumLaneGithubReadShape.REAL_GH


def test_operator_session_is_untouched() -> None:
    assert _decide("bash -c 'gh pr view 1'", agent_id="").verdict is (
        EnumLaneGithubReadVerdict.ALLOW
    )

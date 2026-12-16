# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Worker Linear guard tests [OMN-27663 part 2].

A background worker reaches Linear only through the ticketing node
(``node_linear_ticket_write_effect``), never a Linear tool or the API. The
guard rides the actor-line guard's PreToolUse seam, so these tests drive
``actor_line_guard.decide`` and its hook wrapper the same way
``test_actor_line_guard.py`` does.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).parent.parent.parent
_LIB_DIR = _ROOT / "plugins" / "onex" / "hooks" / "lib"
_HOOK = (
    _ROOT
    / "plugins"
    / "onex"
    / "hooks"
    / "scripts"
    / "pre_tool_use_actor_line_guard.sh"
)
_HOOKS_JSON = _ROOT / "plugins" / "onex" / "hooks" / "hooks.json"

_WORKER = {"ONEX_LANE": "q-some-lane-0000c"}
_NODE = "node_linear_ticket_write_effect"


def _load_guard() -> Any:
    sys.path.insert(0, str(_LIB_DIR))
    spec = importlib.util.spec_from_file_location(
        "actor_line_guard_worker", _LIB_DIR / "actor_line_guard.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["actor_line_guard_worker"] = module
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


def _call(tool_name: str, tool_input: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"tool_name": tool_name, "tool_input": tool_input, **extra}


def test_worker_linear_read_tool_refused_and_names_the_node() -> None:
    decision = guard.decide(
        _call("mcp__linear-server__get_issue", {"id": "OMN-1"}), env=_WORKER
    )
    assert not decision.allowed
    assert _NODE in decision.reason


def test_worker_linear_write_tool_refused_even_with_actor_line() -> None:
    decision = guard.decide(
        _call(
            "mcp__linear-server__save_comment",
            {"issueId": "OMN-1", "body": "actor: lane (claude-sonnet-5-5)\nhi"},
        ),
        env=_WORKER,
    )
    assert not decision.allowed
    assert _NODE in decision.reason


def test_worker_marked_by_agent_id_in_payload_refused() -> None:
    decision = guard.decide(
        _call("mcp__linear-server__save_issue", {"id": "OMN-1"}, agent_id="a1"),
        env={},
    )
    assert not decision.allowed


def test_worker_linear_api_call_from_bash_refused() -> None:
    cmd = 'curl -s https://api.linear.app/graphql -d \'{"query":"{viewer{id}}"}\''
    decision = guard.decide(_call("Bash", {"command": cmd}), env=_WORKER)
    assert not decision.allowed
    assert _NODE in decision.reason


def test_worker_ticketing_node_call_passes() -> None:
    cmd = f"onex run-node {_NODE} --input /tmp/req.json"
    decision = guard.decide(_call("Bash", {"command": cmd}), env=_WORKER)
    assert decision.allowed


def test_worker_unrelated_tool_passes() -> None:
    assert guard.decide(_call("Bash", {"command": "ls"}), env=_WORKER).allowed


def test_interactive_session_linear_tool_untouched() -> None:
    assert guard.decide(
        _call("mcp__linear-server__get_issue", {"id": "OMN-1"}), env={}
    ).allowed
    assert guard.decide(
        _call("Bash", {"command": "curl https://api.linear.app/graphql"}), env={}
    ).allowed


def test_interactive_comment_still_needs_actor_line() -> None:
    decision = guard.decide(
        _call("mcp__linear-server__save_comment", {"issueId": "OMN-1", "body": "hi"}),
        env={},
    )
    assert not decision.allowed
    assert "missing_actor_line" in decision.reason


def _run_hook(payload: dict[str, Any], env_extra: dict[str, str]) -> int:
    env = {k: v for k, v in os.environ.items() if k not in ("ONEX_LANE",)}
    env.update(env_extra)
    env["CLAUDE_PLUGIN_ROOT"] = str(_ROOT / "plugins" / "onex")
    proc = subprocess.run(
        ["bash", str(_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    return proc.returncode


def test_hook_refuses_worker_linear_tool_and_leaves_interactive_alone() -> None:
    payload = _call("mcp__linear-server__get_issue", {"id": "OMN-1"})
    assert _run_hook(payload, {"ONEX_LANE": "q-some-lane-0000c"}) == 2
    assert _run_hook(payload, {}) == 0


def test_hook_registration_matches_linear_tools_and_bash() -> None:
    hooks = json.loads(_HOOKS_JSON.read_text())["hooks"]["PreToolUse"]
    matchers = [
        g["matcher"]
        for g in hooks
        if any("pre_tool_use_actor_line_guard.sh" in h["command"] for h in g["hooks"])
    ]
    assert len(matchers) == 1
    for name in (
        "mcp__linear-server__get_issue",
        "mcp__linear-server__save_comment",
        "Bash",
    ):
        assert re.search(matchers[0], name), name
    assert not re.search(matchers[0], "Read")

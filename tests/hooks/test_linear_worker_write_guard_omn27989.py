# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A lane's direct Linear tool write is refused, naming the ticketing node verb (OMN-27989).

Each test runs ``pre_tool_use_bash_guards.sh`` exactly as Claude Code does, the hook
payload on stdin, and first checks that hooks.json would have sent the call to it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hooks.test_refusal_row_lane_github_read_omn21020 import Scratch

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / "plugins/onex/hooks/scripts/pre_tool_use_bash_guards.sh"
HOOKS_JSON = ROOT / "plugins/onex/hooks/hooks.json"

PREFIX = "mcp__linear-server__"


def _env(tmp_path: Path, *, entrypoint: str = "cli", **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ONEX_", "CLAUDE_", "CODEX_", "GIT_", "GH_", "GITHUB_"))
    }
    registry = tmp_path / "registry"
    registry.mkdir(exist_ok=True)
    env.update(
        OMNI_HOME=str(registry),
        ONEX_STATE_DIR=str(tmp_path / "state"),
        ONEX_HOOK_LOG=str(tmp_path / "hooks.log"),
        CLAUDE_PLUGIN_ROOT=str(ROOT / "plugins/onex"),
        CLAUDE_PROJECT_DIR=str(ROOT),
        CLAUDE_CODE_ENTRYPOINT=entrypoint,
        CLAUDECODE="1",
        PLUGIN_PYTHON_BIN=sys.executable,
        OMNICLAUDE_MODE="full",
        HOME=str(tmp_path),
        **extra,
    )
    return env


def _registered(tool: str) -> bool:
    """Whether hooks.json sends ``tool`` to the guards entrypoint."""
    groups = json.loads(HOOKS_JSON.read_text())["hooks"]["PreToolUse"]
    return any(
        re.fullmatch(group["matcher"], tool)
        for group in groups
        if any(h["command"].endswith(f"/{HOOK.name}") for h in group["hooks"])
    )


def _run(
    tool: str, env: dict[str, str], **payload: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps(
            {
                "session_id": "fixture-session",
                "hook_event_name": "PreToolUse",
                "tool_name": tool,
                "tool_input": {"id": "OMN-99999", "body": "actor: x (y)"},
                "cwd": str(ROOT),
                **payload,
            }
        ),
        env=env,
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    ("tool", "verbs"),
    [
        ("save_issue", ("onex ticket create", "onex ticket transition")),
        ("update_issue", ("onex ticket transition", "onex ticket append-criteria")),
        ("save_comment", ("onex ticket comment",)),
        ("delete_comment", ("no ticketing node verb",)),
    ],
)
@pytest.mark.parametrize(
    "lane",
    ["env-marker", "subagent", "headless"],
)
def test_linear_worker_write_refused(
    tmp_path: Path, tool: str, verbs: tuple[str, ...], lane: str
) -> None:
    env = _env(tmp_path)
    payload: dict[str, str] = {}
    if lane == "env-marker":
        env["ONEX_LANE"] = "fixture-lane-omn27989"
    elif lane == "subagent":
        payload["agent_id"] = "a1b2c3"
    else:
        env["CLAUDE_CODE_ENTRYPOINT"] = "sdk-cli"
    assert _registered(PREFIX + tool), f"{tool} never reaches the guard"
    result = _run(PREFIX + tool, env, **payload)
    assert result.returncode == 2, (result.stdout, result.stderr)
    decision = json.loads(result.stdout)
    assert decision["decision"] == "block"
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = decision["reason"]
    assert reason.startswith("REFUSED (OMN-27989)"), reason
    for verb in verbs:
        assert verb in reason, reason
    assert "REFUSED (OMN-27989)" in result.stderr


def test_linear_worker_write_refused_writes_its_refusal_row(tmp_path: Path) -> None:
    scratch = Scratch(tmp_path)
    payload = json.dumps(
        {"tool_name": PREFIX + "save_issue", "tool_input": {}, "cwd": str(ROOT)}
    )
    result = scratch.run(payload, lane=True)
    assert result.returncode == 2, (result.stdout, result.stderr)
    row = scratch.wait_for_rows(1)[0]
    assert "| guard=pre_tool_use_lane_linear_write_guard |" in row
    assert "| reason=linear-worker-write |" in row


@pytest.mark.parametrize("tool", ["save_issue", "update_issue", "save_comment"])
def test_linear_foreground_write_admitted(tmp_path: Path, tool: str) -> None:
    assert _registered(PREFIX + tool), f"{tool} never reaches the guard"
    result = _run(PREFIX + tool, _env(tmp_path))
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout == ""


def test_linear_foreground_write_admitted_in_lite_mode_lane(tmp_path: Path) -> None:
    env = _env(tmp_path, entrypoint="sdk-cli")
    env["OMNICLAUDE_MODE"] = "lite"
    result = _run(PREFIX + "save_issue", env)
    assert result.returncode == 0, (result.stdout, result.stderr)


@pytest.mark.parametrize("tool", ["get_issue", "list_issues", "list_comments"])
def test_linear_worker_read_admitted(tmp_path: Path, tool: str) -> None:
    env = _env(tmp_path, entrypoint="sdk-cli", ONEX_LANE="fixture-lane-omn27989")
    assert not _registered(PREFIX + tool)
    result = _run(PREFIX + tool, env, agent_id="a1b2c3")
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "OMN-27989" not in result.stdout + result.stderr

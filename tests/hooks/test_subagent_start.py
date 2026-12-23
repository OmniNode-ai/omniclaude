# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Tests for SubagentStart hook — ONEX conventions injection."""

import json
import os
import subprocess
from pathlib import Path

import pytest

# Resolve repo root from test file location (tests/hooks/test_*.py -> repo root)
_REPO_ROOT = str(Path(__file__).resolve().parents[2])


@pytest.mark.unit
def test_subagent_start_injects_onex_conventions() -> None:
    """SubagentStart hook injects compact ONEX conventions bundle."""
    stdin_data = json.dumps(
        {
            "sessionId": "test-session",
            "agentName": "worker-1",
            "teamName": "test-team",
            "parentSessionId": "parent-session",
        }
    )
    result = subprocess.run(
        ["bash", "plugins/onex/hooks/scripts/subagent-start.sh"],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        cwd=_REPO_ROOT,
    )
    assert result.returncode == 0, f"Hook failed: {result.stderr}"
    output = json.loads(result.stdout)
    additional_context = output.get("hookSpecificOutput", {}).get(
        "additionalContext", ""
    )

    # Structural checks
    assert additional_context, "additionalContext must be non-empty"
    assert additional_context.startswith("## ONEX Conventions"), (
        "Must begin with section header"
    )

    # Count bullet lines (convention items)
    lines = [
        line
        for line in additional_context.strip().split("\n")
        if line.strip().startswith("-")
    ]
    assert len(lines) >= 8, f"Expected at least 8 convention bullets, got {len(lines)}"

    # Critical invariant checks
    assert "Node types: Effect/Compute/Reducer/Orchestrator" in additional_context
    assert "Model prefix" in additional_context
    assert "contract" in additional_context.lower()
    assert "omni_worktrees" in additional_context  # worktree root enforcement
    assert "--no-verify" in additional_context  # no-verify prohibition


@pytest.mark.unit
def test_subagent_start_returns_valid_json() -> None:
    """SubagentStart hook returns well-formed JSON with hookSpecificOutput."""
    stdin_data = json.dumps(
        {
            "sessionId": "test-session-2",
            "agentName": "worker-2",
        }
    )
    result = subprocess.run(
        ["bash", "plugins/onex/hooks/scripts/subagent-start.sh"],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        cwd=_REPO_ROOT,
    )
    assert result.returncode == 0, f"Hook failed: {result.stderr}"
    output = json.loads(result.stdout)
    assert "hookSpecificOutput" in output
    assert "additionalContext" in output["hookSpecificOutput"]


@pytest.mark.unit
def test_subagent_start_safety_conventions() -> None:
    """SubagentStart hook includes safety-critical conventions."""
    stdin_data = json.dumps({"sessionId": "test-safety"})
    result = subprocess.run(
        ["bash", "plugins/onex/hooks/scripts/subagent-start.sh"],
        input=stdin_data,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        cwd=_REPO_ROOT,
    )
    assert result.returncode == 0
    output = json.loads(result.stdout)
    ctx = output["hookSpecificOutput"]["additionalContext"]

    # Safety invariants that must be present
    assert "never use --no-verify" in ctx.lower()
    assert "never disable safety" in ctx.lower() or "Never disable safety" in ctx
    assert "~/.claude/" in ctx  # prohibition on writing to ~/.claude/
    assert "two-strike" in ctx.lower() or "Two-strike" in ctx


_HOOKS_JSON = Path(_REPO_ROOT) / "plugins" / "onex" / "hooks" / "hooks.json"
_SUBAGENT_START_COMMAND = "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/subagent-start.sh"


def _run_hook(state_dir: Path) -> str:
    env = {**os.environ, "ONEX_STATE_DIR": str(state_dir)}
    result = subprocess.run(
        ["bash", "plugins/onex/hooks/scripts/subagent-start.sh"],
        input=json.dumps({"sessionId": "lane-reads"}),
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
        cwd=_REPO_ROOT,
        env=env,
    )
    assert result.returncode == 0, f"Hook failed: {result.stderr}"
    return str(json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])


@pytest.mark.unit
def test_hooks_json_registers_subagent_start_script() -> None:
    """OMN-22880: hooks.json runs subagent-start.sh for every spawned subagent."""
    hooks = json.loads(_HOOKS_JSON.read_text())["hooks"]["SubagentStart"]
    commands = [h["command"] for group in hooks for h in group["hooks"]]
    assert _SUBAGENT_START_COMMAND in commands


@pytest.mark.unit
def test_subagent_start_lane_reads_block(tmp_path: Path) -> None:
    """OMN-22880: the injected block names the replacement for each refused read."""
    ctx = _run_hook(tmp_path)
    for needle in (
        "onex scm pr-view",
        "pr-checks",
        "job-log",
        "canonical_clone_sync.py refresh",
        "pr_state_local.py --pr",
        "git fetch",
        "ls-remote",
        "origin/<branch>",
        "omni_worktrees/<ticket>/<repo>",
    ):
        assert needle in ctx, needle


@pytest.mark.unit
def test_subagent_start_drops_stale_conventions(tmp_path: Path) -> None:
    """OMN-22880: the old conventions that contradicted the lane rules are gone."""
    ctx = _run_hook(tmp_path)
    assert "Always create Linear tickets before starting work" not in ctx
    assert "Always push and create PRs" not in ctx


@pytest.mark.unit
def test_subagent_start_heavy_run_route_names_lab_route(tmp_path: Path) -> None:
    """OMN-22880: the injected block names the lab route for a heavy run and its load bar."""
    ctx = _run_hook(tmp_path)
    for needle in ("onex_lab_run.py", "--lane <lane>", "0.75"):
        assert needle in ctx, needle


@pytest.mark.unit
def test_subagent_start_heavy_run_route_literal_paths(tmp_path: Path) -> None:
    """OMN-22880: one sentence says a path argument is a literal, never a shell variable."""
    ctx = _run_hook(tmp_path)
    lines = [ln for ln in ctx.splitlines() if "literal path" in ln]
    assert len(lines) == 1, lines
    for needle in (
        "git checkout",
        "git restore",
        "git worktree add",
        "pytest",
        "mypy",
        "never a shell variable",
    ):
        assert needle in lines[0], needle

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-27328: the worktree guard reads a declared list of extra allowed roots.

Runs the registered shell hook end to end. ``ONEX_WORKTREES_EXTRA_ROOTS`` is a
colon-separated list of absolute roots that are sanctioned beside the canonical
root. Unset, behaviour is unchanged. Each allow has a refusal beside it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_HOOK = _REPO_ROOT / "plugins/onex/hooks/scripts/pre_tool_use_worktree_guard.sh"
_PLUGIN = _REPO_ROOT / "plugins/onex"


def _run(
    tmp_path: Path, command: str, registry: Path, extra: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(registry),
    }
    env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(_PLUGIN),
        "CLAUDE_PROJECT_DIR": str(_REPO_ROOT),
        "PLUGIN_PYTHON_BIN": sys.executable,
        "ONEX_HOOK_LOG": str(tmp_path / "hook.log"),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "OMNICLAUDE_MODE": "full",
        "OMNI_HOME": str(registry),
        **extra,
    }
    return subprocess.run(
        ["bash", str(_HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    root = tmp_path / "registry"
    (root / "omni_worktrees").mkdir(parents=True)
    return root


@pytest.fixture
def extra_root(tmp_path: Path) -> Path:
    root = tmp_path / "OmniData" / "omni_worktrees"
    root.mkdir(parents=True)
    return root


def _add(path: Path) -> str:
    return f"git worktree add {path} -b b HEAD"


def test_worktree_guard_extra_roots_allows_declared_root(
    tmp_path: Path, registry: Path, extra_root: Path
) -> None:
    result = _run(
        tmp_path,
        _add(extra_root / "OMN-1" / "repo"),
        registry,
        {"ONEX_WORKTREES_EXTRA_ROOTS": str(extra_root)},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_worktree_guard_extra_roots_refuses_undeclared_root(
    tmp_path: Path, registry: Path, extra_root: Path
) -> None:
    stray = tmp_path / "elsewhere" / "OMN-1" / "repo"
    result = _run(
        tmp_path,
        _add(stray),
        registry,
        {"ONEX_WORKTREES_EXTRA_ROOTS": str(extra_root)},
    )
    assert result.returncode == 2, result.stdout + result.stderr


def test_worktree_guard_extra_roots_accepts_second_entry(
    tmp_path: Path, registry: Path, extra_root: Path
) -> None:
    other = tmp_path / "Other" / "omni_worktrees"
    other.mkdir(parents=True)
    result = _run(
        tmp_path,
        _add(other / "OMN-1" / "repo"),
        registry,
        {"ONEX_WORKTREES_EXTRA_ROOTS": f"{extra_root}:{other}"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_worktree_guard_extra_roots_unset_keeps_existing_behaviour(
    tmp_path: Path, registry: Path, extra_root: Path
) -> None:
    # Unset: the extra root is not sanctioned, the canonical root still is.
    refused = _run(tmp_path, _add(extra_root / "OMN-1" / "repo"), registry, {})
    assert refused.returncode == 2, refused.stdout + refused.stderr
    allowed = _run(
        tmp_path,
        _add(registry / "omni_worktrees" / "OMN-1" / "repo"),
        registry,
        {},
    )
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr
    # ONEX_WORKTREES_ROOT still replaces the single root.
    replaced = _run(
        tmp_path,
        _add(extra_root / "OMN-1" / "repo"),
        registry,
        {"ONEX_WORKTREES_ROOT": str(extra_root)},
    )
    assert replaced.returncode == 0, replaced.stdout + replaced.stderr


def test_worktree_guard_extra_roots_relative_entry_is_ignored(
    tmp_path: Path, registry: Path
) -> None:
    result = _run(
        tmp_path,
        _add(tmp_path / "rel" / "OMN-1" / "repo"),
        registry,
        {"ONEX_WORKTREES_EXTRA_ROOTS": "rel"},
    )
    assert result.returncode == 2, result.stdout + result.stderr

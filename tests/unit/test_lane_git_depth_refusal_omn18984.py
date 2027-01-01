# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A lane's history-cutting fetch, pull or clone in a shared clone is refused (OMN-18984).

One depth fetch in a single worktree writes ``.git/shallow`` into the clone every
worktree shares. The lane command check refuses ``--depth``, ``--deepen`` and the
``--shallow-*`` options of ``git fetch``, ``pull`` and ``clone`` inside a registry
clone, its worktrees or a bare clone under ``lab-run/repos``, and allows the same
command elsewhere.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from omnibase_core.validators.no_unguarded_git_subprocess import (
    scrub_git_location_env,
)

from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "plugins" / "onex" / "hooks" / "scripts"
POLICY_PATH = (
    REPO_ROOT / "src/omniclaude/nodes/node_git_effect/git_admission_policy.json"
)

_LANE_ENV = (
    "ONEX_LANE",
    "ONEX_LANE_ID",
    "ONEX_WORKTREES_ROOT",
    "OMNI_WORKTREES_DIR",
    "ONEX_PR_WATCHER",
    "ONEX_CANONICAL_CLONE_SYNC",
    "GIT_DIR",
)


@pytest.fixture(autouse=True)
def _no_ambient_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _LANE_ENV:
        monkeypatch.delenv(key, raising=False)


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            **scrub_git_location_env(os.environ),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    )


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", "dev", cwd=path)
    _git("commit", "-q", "--allow-empty", "-m", "init", cwd=path)
    return path


class Layout:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.registry = root / "registry"
        self.canonical = _repo(self.registry / "omniclaude")
        self.sibling = _repo(root / "beside-clone")
        self.worktree = self.registry / "omni_worktrees" / "OMN-1" / "omniclaude"
        _git(
            "worktree", "add", "-q", "--detach", str(self.worktree), cwd=self.canonical
        )
        self.labrun = root / "lab-run" / "runs" / "rlane-x"
        self.labrun.parent.mkdir(parents=True)
        _git("worktree", "add", "-q", "--detach", str(self.labrun), cwd=self.canonical)
        self.bare = root / "lab-run" / "repos" / "omnimarket.git"
        _git("clone", "-q", "--bare", str(self.canonical), str(self.bare), cwd=root)
        self.bare_worktree = root / "work" / "from-bare"
        _git(
            "worktree",
            "add",
            "-q",
            "--detach",
            str(self.bare_worktree),
            cwd=self.bare,
        )
        self.other = _repo(root / "scratch" / "own-repo")


@pytest.fixture
def lay(tmp_path: Path) -> Layout:
    return Layout(tmp_path)


def _decide(lay: Layout, command: str, cwd: Path) -> guard.Decision:
    return guard.evaluate_bash_command(
        command, guard.load_policy(POLICY_PATH), cwd, lay.registry
    )


def _lane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONEX_LANE", "lane-a")


@pytest.mark.parametrize(
    "command",
    [
        "git fetch --no-tags --depth=1 origin ad5b1c8f81a6",
        "git fetch --depth 1 origin dev",
        "git fetch --deepen=5",
        "git fetch --shallow-since=2026-01-01 origin",
        "git fetch --shallow-exclude=v1 origin",
        "git fetch --dep=1 /srv/mirror.git",
        "git pull --depth=1",
        "git clone --depth=1 --branch dev https://example.invalid/x.git ../x",
        "git clone --shallow-since=2026-01-01 https://example.invalid/x.git",
        "timeout 60 git fetch --depth=1",
        "bash -c 'git fetch --depth=1 origin dev'",
        "bash -x binproof/git fetch --depth=1 origin",
        "bash binproof/git fetch --depth=1 origin",
        "bash --norc -o pipefail -x binproof/git clone --depth=1 /srv/mirror.git",
        "/bin/sh -ex -- './tools/git' pull --depth 1 /srv/mirror.git",
    ],
)
@pytest.mark.parametrize("where", ["canonical", "worktree", "labrun", "bare_worktree"])
def test_refuses_a_history_cut_in_a_shared_clone(
    lay: Layout, monkeypatch: pytest.MonkeyPatch, command: str, where: str
) -> None:
    _lane(monkeypatch)
    decision = _decide(lay, command, getattr(lay, where))
    assert decision.blocked
    assert "OMN-18984" in decision.reason
    assert "cuts history in a shared clone" in decision.reason


@pytest.mark.parametrize(
    "template",
    [
        "git -C {canonical} fetch --depth=1",
        'bash -x binproof/git -C "{canonical}" fetch --depth=1 /srv/mirror.git',
        "cd {worktree} && git fetch --depth=1",
        "git --git-dir={bare} fetch --depth=1",
        "git clone --depth=1 https://example.invalid/x.git {worktree}/vendor",
        "git -C {sibling} fetch --depth=1",
        'git -C "$UNSET_DIR_OMN18984" fetch --depth=1',
    ],
)
def test_refuses_a_history_cut_reached_from_outside(
    lay: Layout, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    _lane(monkeypatch)
    command = template.format(
        canonical=lay.canonical,
        worktree=lay.worktree,
        bare=lay.bare,
        sibling=lay.sibling,
    )
    assert _decide(lay, command, lay.other).blocked


@pytest.mark.parametrize(
    "command",
    [
        "git fetch --depth=1 /srv/mirror.git",
        "git pull --depth=1 /srv/mirror.git",
        "git clone --depth=1 https://example.invalid/x.git fresh",
        "git fetch --deepen=5 /srv/mirror.git",
        "bash -x binproof/git fetch --depth=1 origin",
    ],
)
def test_allows_a_history_cut_elsewhere(
    lay: Layout, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    _lane(monkeypatch)
    decision = _decide(lay, command, lay.other)
    assert not decision.blocked, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "git fetch --unshallow /srv/mirror.git",
        "git fetch /srv/mirror.git dev",
        "git clone https://example.invalid/x.git ../x",
        "git log --oneline --grep=--depth",
        "echo 'git fetch --depth=1'",
        "bash -x binproof/git fetch /srv/mirror.git dev",
        "bash -x other-script binproof/git fetch --depth=1 origin",
        "bash -xc binproof/git fetch --depth=1 origin",
        "bash -nx binproof/git fetch --depth=1 origin",
        "bash --rcfile binproof/git fetch --depth=1 origin",
        "bash -s binproof/git fetch --depth=1 origin",
    ],
)
def test_allows_what_does_not_cut_history(
    lay: Layout, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    _lane(monkeypatch)
    decision = _decide(lay, command, lay.worktree)
    assert not decision.blocked, decision.reason


def test_allows_the_operator_outside_a_lane(lay: Layout) -> None:
    # A test temp directory on a lab host is itself under a lane path marker.
    policy = replace(guard.load_policy(POLICY_PATH), fetch_lane_path_markers=())
    decision = guard.evaluate_bash_command(
        "git fetch --depth=1 /srv/mirror.git", policy, lay.canonical, lay.registry
    )
    assert not decision.blocked, decision.reason


@pytest.mark.parametrize(
    "script",
    [
        "pre_tool_use_shared_tree_git_guard.sh",
        "pre_tool_use_bash_guards.sh",
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        "git fetch --depth=1 /srv/mirror.git",
        "git clone --depth=1 https://example.invalid/x.git ../x",
        "bash -x binproof/git fetch --depth=1 origin",
    ],
)
def test_hook_refuses_with_exit_two(lay: Layout, script: str, command: str) -> None:
    env = {
        **scrub_git_location_env(os.environ),
        "OMNI_HOME": str(lay.registry),
        "ONEX_STATE_DIR": str(lay.root / "state"),
        "CLAUDE_PLUGIN_ROOT": str(REPO_ROOT / "plugins" / "onex"),
        "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
        "OMNICLAUDE_MODE": "full",
        "PLUGIN_PYTHON_BIN": sys.executable,
        "ONEX_HOOKS_MASK": "",
        "HOME": str(lay.root / "home"),
        "ONEX_LANE": "lane-a",
    }
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "sess-depth-refusal",
        "cwd": str(lay.worktree),
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    proc = subprocess.run(
        [str(SCRIPTS / script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=lay.worktree,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    assert "OMN-18984" in json.loads(proc.stdout)["reason"]

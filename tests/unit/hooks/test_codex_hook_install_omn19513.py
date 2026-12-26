# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The hook install step registers the shipped Codex capture hooks (OMN-19513 AC97).

Drives the real installer on its systemd branch with a stub ``systemctl``, a
temporary home and the real omnimarket registration node.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_INSTALLER = "scripts/install-hook-emit-drainer.sh"
_SHIPPED = "plugins/onex/hooks/codex/hooks.json"
_OWN = {"type": "command", "command": "/opt/mine/audit.sh", "timeout": 5}

pytestmark = pytest.mark.skipif(
    shutil.which("launchctl") is not None,
    reason="a host with launchctl takes the launchd branch",
)


def _executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _prepare(tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    """A copy of the installer in a fake workspace, and a temporary home."""
    workspace = tmp_path / "workspace"
    repo = workspace / "omniclaude"
    for name in (
        _INSTALLER,
        _SHIPPED,
        "scripts/systemd/ai.omninode.hook-emit-drainer.service",
    ):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO_ROOT / name, repo / name)
    _executable(
        repo / ".venv/bin/python3",
        "#!/usr/bin/env bash\n"
        '[[ "${2:-}" == "import omnibase_infra, omnimarket" ]] && exit 0\n'
        f'exec "{sys.executable}" "$@"\n',
    )
    _executable(tmp_path / "bin/systemctl", "#!/usr/bin/env bash\nexit 0\n")
    home = tmp_path / "home"
    home.mkdir()
    (workspace / ".onex_state").mkdir()
    env = {
        "HOME": str(home),
        "OMNI_HOME": str(workspace),
        "ONEX_STATE_DIR": str(workspace / ".onex_state"),
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
    }
    return repo, env, home / ".codex"


def _install(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / _INSTALLER)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _commands(document: dict[str, Any], event: str) -> list[str]:
    return [h["command"] for g in document["hooks"][event] for h in g["hooks"]]


def test_install_merges_capture_hooks_and_keeps_other_entries(tmp_path: Path) -> None:
    repo, env, codex_home = _prepare(tmp_path)
    codex_home.mkdir()
    before = {
        "description": "mine",
        "hooks": {"PostToolUse": [{"matcher": "shell", "hooks": [_OWN]}]},
    }
    hooks_file = codex_home / "hooks.json"
    hooks_file.write_text(json.dumps(before), encoding="utf-8")

    result = _install(repo, env)

    assert result.returncode == 0, result.stdout + result.stderr
    merged = json.loads(hooks_file.read_text(encoding="utf-8"))
    assert merged["description"] == "mine"
    assert merged["hooks"]["PostToolUse"][0] == before["hooks"]["PostToolUse"][0]
    shipped = json.loads((repo / _SHIPPED).read_text(encoding="utf-8"))
    root = repo / "plugins/onex"
    for event, groups in shipped["hooks"].items():
        for hook in (h for group in groups for h in group["hooks"]):
            installed = hook["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(root))
            wanted = f"CLAUDE_PLUGIN_ROOT={root} {installed}"
            assert wanted in _commands(merged, event), (event, wanted)
    assert "/hooks" in result.stdout, "the operator must be told to trust them"

    once = hooks_file.read_bytes()
    again = _install(repo, env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert hooks_file.read_bytes() == once, "a reinstall adds nothing twice"


def test_install_creates_no_codex_home_on_a_host_without_codex(tmp_path: Path) -> None:
    repo, env, codex_home = _prepare(tmp_path)

    result = _install(repo, env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not codex_home.exists()


def test_install_fails_and_leaves_an_unreadable_hooks_file(tmp_path: Path) -> None:
    repo, env, codex_home = _prepare(tmp_path)
    codex_home.mkdir()
    (codex_home / "hooks.json").write_text("not json", encoding="utf-8")

    result = _install(repo, env)

    assert result.returncode != 0
    assert (codex_home / "hooks.json").read_text(encoding="utf-8") == "not json"


def test_both_supervisor_branches_finish_through_the_merge() -> None:
    source = (_REPO_ROOT / _INSTALLER).read_text(encoding="utf-8")
    assert 'finish_install "${LINUX_PYTHON}"' in source
    assert 'finish_install "${DAEMON_PYTHON}"' in source

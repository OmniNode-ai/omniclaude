# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""drainer_install_branch: the installer installs a pushed revision and records it. [OMN-23976]

Before this the unit always ran the canonical clone, so a drainer change could
not be installed and read before it merged.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UNIT = "ai.omninode.hook-emit-drainer.service"
_DRAINER = "plugins/onex/hooks/lib/hook_emit_drainer.py"
_INSTALLER = "scripts/install-hook-emit-drainer.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("launchctl") is not None,
    reason="a host with launchctl takes the launchd branch",
)


def _executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(
        ["git", "-C", str(repo), *identity, *args],
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(repo)},
        capture_output=True,
        text=True,
    ).stdout.strip()


def _prepare(tmp_path: Path) -> tuple[Path, dict[str, str], Path, str]:
    """A fake clone on its landing branch with one pushed branch ahead of it."""
    workspace = tmp_path / "workspace"
    repo = workspace / "omniclaude"
    for relative in (_INSTALLER, f"scripts/systemd/{_UNIT}"):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO_ROOT / relative, repo / relative)
    (repo / _DRAINER).parent.mkdir(parents=True)
    (repo / _DRAINER).write_text("# merged\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / _DRAINER).write_text("# branch\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "change")
    pushed = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/feature", pushed)
    _git(repo, "reset", "-q", "--hard", base)

    _executable(
        repo / ".venv" / "bin" / "python3",
        "#!/usr/bin/env bash\n"
        '[[ "${2:-}" == "import omnibase_infra, omnimarket" ]] && exit 0\n'
        f'exec "{sys.executable}" "$@"\n',
    )
    _executable(tmp_path / "bin" / "systemctl", "#!/usr/bin/env bash\nexit 0\n")
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "OMNI_HOME": str(workspace),
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
    }
    return repo, env, home / ".config" / "systemd" / "user" / _UNIT, pushed


def _run(
    repo: Path, env: dict[str, str], *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / _INSTALLER), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_drainer_install_branch_runs_the_revision_and_records_it(
    tmp_path: Path,
) -> None:
    repo, env, unit, pushed = _prepare(tmp_path)

    result = _run(repo, env, "--revision", "feature")

    assert result.returncode == 0, result.stdout + result.stderr
    text = unit.read_text(encoding="utf-8")
    exec_start = next(x for x in text.splitlines() if x.startswith("ExecStart="))
    drainer = Path(exec_start.split()[1])
    assert drainer.read_text(encoding="utf-8") == "# branch\n"
    assert f"ONEX_HOOK_EMIT_DRAINER_REVISION={pushed}" in text
    checkout = drainer.parents[4]
    assert f'PYTHONPATH={checkout}/src:{checkout}"' in text
    # The clone itself is not moved.
    assert (repo / _DRAINER).read_text(encoding="utf-8") == "# merged\n"
    assert f"Revision: {pushed}" in _run(repo, env, "--status").stdout

    # A plain reinstall goes back to the clone and records no revision.
    assert _run(repo, env).returncode == 0
    assert "ONEX_HOOK_EMIT_DRAINER_REVISION" not in unit.read_text(encoding="utf-8")


def test_drainer_install_branch_dry_run_writes_nothing(tmp_path: Path) -> None:
    repo, env, unit, pushed = _prepare(tmp_path)

    result = _run(repo, env, "--revision", pushed, "--dry-run")

    assert result.returncode == 0, result.stdout + result.stderr
    assert pushed in result.stdout
    assert not unit.exists()
    assert not (Path(env["OMNI_HOME"]) / ".onex_state").exists()


@pytest.mark.parametrize("revision", ["no-such-branch", "UNPUSHED"])
def test_drainer_install_branch_refuses_what_is_not_pushed(
    tmp_path: Path, revision: str
) -> None:
    repo, env, unit, _pushed = _prepare(tmp_path)
    if revision == "UNPUSHED":
        _git(repo, "commit", "-q", "--allow-empty", "-m", "local only")
        revision = _git(repo, "rev-parse", "HEAD")

    result = _run(repo, env, "--revision", revision)

    assert result.returncode != 0
    assert "pushed" in result.stderr
    assert not unit.exists()


@pytest.mark.parametrize(
    "declared", ["$OMNI_HOME/.onex_state", "${OMNI_HOME}/.onex_state"]
)
def test_drainer_install_branch_reads_a_state_folder_declared_by_omni_home(
    tmp_path: Path, declared: str
) -> None:
    """A lab operator env file spells the hooks' folder through $OMNI_HOME."""
    repo, env, unit, _pushed = _prepare(tmp_path)
    operator = tmp_path / "operator.env"
    operator.write_text(f'ONEX_STATE_DIR="{declared}"\n', encoding="utf-8")

    result = _run(repo, env | {"OMNIBASE_OPERATOR_ENV_FILE": str(operator)})

    assert result.returncode == 0, result.stdout + result.stderr
    assert unit.is_file()

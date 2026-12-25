# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-16913: version check and post-merge bump for plugins/onex-delegate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.ci.test_plugin_version_bump_gate import (
    VALIDATOR,
    WORKFLOW,
    _commit,
    _git,
    _git_env,
    _run_validator,
    _versions,
    _write_versions,
    gate,
)

# OMN-16913: the customer plugin (plugins/onex-delegate, entry "onex" in the root
# marketplace) is version-keyed in the plugin cache the same way the dev one is.
DELEGATE_JSON = "plugins/onex-delegate/.claude-plugin/plugin.json"
ROOT_MARKETPLACE_JSON = ".claude-plugin/marketplace.json"
DELEGATE_SKILL = "plugins/onex-delegate/skills/delegate/SKILL.md"


def _write_delegate(repo: Path, plugin: str, marketplace: str | None = None) -> None:
    (repo / DELEGATE_JSON).parent.mkdir(parents=True, exist_ok=True)
    (repo / ROOT_MARKETPLACE_JSON).parent.mkdir(parents=True, exist_ok=True)
    (repo / DELEGATE_JSON).write_text(json.dumps({"name": "onex", "version": plugin}))
    (repo / ROOT_MARKETPLACE_JSON).write_text(
        json.dumps(
            {
                "version": "2.2.0",
                "plugins": [{"name": "onex", "version": marketplace or plugin}],
            }
        )
    )


def _delegate_versions(repo: Path) -> tuple[str, str]:
    return (
        json.loads((repo / DELEGATE_JSON).read_text())["version"],
        json.loads((repo / ROOT_MARKETPLACE_JSON).read_text())["plugins"][0]["version"],
    )


@pytest.fixture
def delegate_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    _write_versions(repo, "1.0.0")
    _write_delegate(repo, "0.4.0")
    (repo / DELEGATE_SKILL).parent.mkdir(parents=True)
    (repo / DELEGATE_SKILL).write_text("one\n")
    _commit(repo)
    _git(repo, "checkout", "-q", "-B", "feature")
    return repo


@pytest.mark.unit
def test_onex_delegate_version_unbumped_shipped_change_is_refused(
    delegate_repo: Path,
) -> None:
    (delegate_repo / DELEGATE_SKILL).write_text("two\n")
    _commit(delegate_repo)
    proc = _run_validator(delegate_repo, "--base", "dev", "--require-bump")
    assert proc.returncode == 1, proc.stderr
    assert "UNBUMPED" in proc.stderr
    assert DELEGATE_JSON in proc.stderr


@pytest.mark.unit
def test_onex_delegate_version_pr_gate_asks_for_no_bump(delegate_repo: Path) -> None:
    (delegate_repo / DELEGATE_SKILL).write_text("two\n")
    _commit(delegate_repo)
    assert _run_validator(delegate_repo, "--base", "dev").returncode == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ("plugin", "marketplace", "kind"),
    [
        ("0.3.9", "0.3.9", "LOWERED_VERSION"),
        ("0.x", "0.x", "BROKEN_VERSION"),
        ("0.4.1", "0.4.0", "MARKETPLACE_SKEW"),
    ],
)
def test_onex_delegate_version_bad_value_is_refused(
    delegate_repo: Path, plugin: str, marketplace: str, kind: str
) -> None:
    _write_delegate(delegate_repo, plugin, marketplace)
    _commit(delegate_repo)
    assert [f.kind for f in gate.check(delegate_repo, "dev")] == [kind]


@pytest.mark.unit
def test_onex_delegate_version_bump_raises_manifest_and_entry_only(
    delegate_repo: Path,
) -> None:
    (delegate_repo / DELEGATE_SKILL).write_text("two\n")
    _commit(delegate_repo)
    assert gate.bump_to_base(delegate_repo, "dev") == [
        f"bumped {DELEGATE_JSON}: onex 0.4.0 -> 0.4.1",
        f"bumped {ROOT_MARKETPLACE_JSON}: onex 0.4.0 -> 0.4.1",
    ]
    assert _delegate_versions(delegate_repo) == ("0.4.1", "0.4.1")
    assert _versions(delegate_repo) == ("1.0.0", "1.0.0")
    assert gate.check(delegate_repo, "dev", require_bump=True) == []


@pytest.mark.unit
def test_onex_delegate_version_tests_are_exempt(delegate_repo: Path) -> None:
    path = delegate_repo / "plugins/onex-delegate/tests/test_x.py"
    path.parent.mkdir(parents=True)
    path.write_text("x\n")
    _commit(delegate_repo)
    assert gate.bump_to_base(delegate_repo, "dev") == []
    assert gate.check(delegate_repo, "dev", require_bump=True) == []


@pytest.mark.unit
def test_onex_delegate_version_workflow_bumps_from_its_own_last_version_commit(
    delegate_repo: Path, tmp_path: Path
) -> None:
    (delegate_repo / DELEGATE_SKILL).write_text("two\n")
    _commit(delegate_repo)
    # A later onex version commit must not hide the older delegate change.
    _write_versions(delegate_repo, "1.0.1")
    validator = delegate_repo / "scripts/validation/validate_plugin_version_bump.py"
    validator.parent.mkdir(parents=True)
    shutil.copyfile(VALIDATOR, validator)
    _commit(delegate_repo)
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["plugin-version-bump"]["steps"]
    bump = next(step for step in steps if step.get("id") == "bump")
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "python").symlink_to(sys.executable)
    proc = subprocess.run(
        ["bash", "-c", bump["run"]],
        cwd=delegate_repo,
        capture_output=True,
        text=True,
        check=False,
        env={
            **_git_env(delegate_repo),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(runner_temp / "output"),
            "PATH": f"{shim}:{os.environ['PATH']}",
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _delegate_versions(delegate_repo) == ("0.4.1", "0.4.1")
    assert _versions(delegate_repo) == ("1.0.1", "1.0.1")
    publish = next(
        step
        for step in steps
        if step.get("name", "").startswith("Open, update or close")
    )
    assert DELEGATE_JSON in publish["run"]
    assert ROOT_MARKETPLACE_JSON in publish["run"]

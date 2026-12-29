# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The sweep start script that could not start a sweep stays removed (OMN-28704).

The start command model of the pull request sweep forbids unknown fields, and the
script always wrote ``onex_state_dir`` into its command, so every start by it was
refused. The script and its timer template are deleted.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Mapping
from pathlib import Path

import pytest
from omnimarket.nodes.node_pr_lifecycle_orchestrator.handlers.handler_pr_lifecycle_orchestrator import (
    ModelPrLifecycleStartCommand,
)
from pydantic import ValidationError

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
TICKET = "OMN-28704"
SCRIPT = "scripts/cron-merge-sweep.sh"
TIMER = "scripts/launchd/ai.omninode.merge-sweep.plist"
LABEL = "ai.omninode.merge-sweep"
UNINSTALLER = "scripts/tick-bundle-uninstall.sh"
# Matches the file names, the timer's label and the upper case variable names.
NAMES = r"cron[-_]merge[-_]sweep|ai\.omninode\.merge[-_]sweep"
# Records of past work; each one that names the script must say why it is gone.
RECORDS = ("contracts/", "docs/evidence/")
# Git exports these into hook environments, and they override ``git -C``.
_GIT_LOCATION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
    "GIT_NAMESPACE",
)


def scrub_git_location_env(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k not in _GIT_LOCATION_VARS}


def _files_naming_either() -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(ROOT), "grep", "--untracked", "-I", "-i", "-l", "-E", NAMES],
        capture_output=True,
        text=True,
        check=False,
        env=scrub_git_location_env(os.environ),
    )
    assert result.returncode in (0, 1), result.stderr
    own = Path(__file__).resolve().relative_to(ROOT).as_posix()
    return sorted(path for path in result.stdout.splitlines() if path != own)


@pytest.mark.parametrize("path", [SCRIPT, TIMER])
def test_removed_sweep_start_script_and_timer_are_absent(path: str) -> None:
    assert not (ROOT / path).exists(), f"{path} is back"


def test_removed_sweep_start_script_is_named_by_no_live_file() -> None:
    live = [
        path
        for path in _files_naming_either()
        if path != UNINSTALLER and not path.startswith(RECORDS)
    ]
    assert live == [], f"these files still name the removed script or timer: {live}"


def test_removed_sweep_start_script_records_say_why() -> None:
    silent = [
        path
        for path in _files_naming_either()
        if path.startswith(RECORDS)
        and TICKET not in (ROOT / path).read_text(encoding="utf-8")
    ]
    assert silent == [], f"these records do not say why it is gone: {silent}"


def test_removed_sweep_start_script_timer_can_still_be_uninstalled() -> None:
    text = (ROOT / UNINSTALLER).read_text(encoding="utf-8")
    ticks = text.split("TICKS=(", 1)[1].split("\n)", 1)[0]
    assert f'"{LABEL}"' in ticks, (
        f"{UNINSTALLER} no longer removes an installed {LABEL} timer"
    )


def test_removed_sweep_start_script_command_is_refused_for_onex_state_dir() -> None:
    assert not (ROOT / SCRIPT).exists(), f"{SCRIPT} still writes this command"
    # The fields the removed script wrote, with its default values.
    command: dict[str, object] = {
        "correlation_id": str(uuid.uuid4()),
        "run_id": "20261229-000000-abc123",
        "repos": "",
        "onex_state_dir": "state",
        "dry_run": False,
        "inventory_only": False,
        "fix_only": False,
        "merge_only": False,
        "max_parallel_polish": 20,
        "enable_auto_rebase": True,
        "use_dag_ordering": True,
        "enable_trivial_comment_resolution": True,
        "verify": False,
        "verify_timeout_seconds": 30,
        "loop_until_done": True,
        "max_sweep_passes": 20,
        "sweep_sleep_seconds": 1800,
    }

    with pytest.raises(ValidationError) as refusal:
        ModelPrLifecycleStartCommand.model_validate(command)
    assert [(e["type"], e["loc"]) for e in refusal.value.errors()] == [
        ("extra_forbidden", ("onex_state_dir",))
    ]

    del command["onex_state_dir"]
    ModelPrLifecycleStartCommand.model_validate(command)

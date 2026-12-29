# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The sweep's start command names a repository selection only when one was given.

OMN-28704. The script is sourced, so its own argument parsing and its own
``build_runtime_payload`` run while its environment, preflight and dispatch
blocks are skipped: no sweep starts and no command is sent.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cron-merge-sweep.sh"

PROBE = (
    'script="$1"; shift; source "$script" "$@"; '
    "CORRELATION_ID=correlation RUN_ID=run ONEX_STATE_DIR=/state; "
    "build_runtime_payload"
)


@pytest.mark.parametrize(
    ("arguments", "selection"),
    [
        pytest.param([], {}, id="no-selection"),
        pytest.param(["--repos", "a"], {"repos": "a"}, id="one-name"),
        pytest.param(["--repos", "a,b"], {"repos": "a,b"}, id="two-names"),
        pytest.param(["--repos=a,b"], {"repos": "a,b"}, id="equals-form"),
    ],
)
def test_start_command_names_only_a_given_selection(
    arguments: list[str], selection: dict[str, str], tmp_path: Path
) -> None:
    completed = subprocess.run(
        ["bash", "-c", PROBE, "probe", str(SCRIPT), *arguments],
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin",
            "HOME": str(tmp_path),
            "ONEX_REGISTRY_ROOT": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    assert json.loads(completed.stdout) == {
        "correlation_id": "correlation",
        "run_id": "run",
        "onex_state_dir": "/state",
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
        **selection,
    }

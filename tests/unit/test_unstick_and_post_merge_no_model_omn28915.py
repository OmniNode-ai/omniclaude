# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The queue unstick tick and the post-merge hook run no model command."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
TICK = REPO / "scripts/cron-unstick-queue.sh"
MODEL_COMMAND = re.compile(r"^[^#]*(?<![\w./-])claude(?![\w./-])")


def test_the_tick_runs_no_model_command() -> None:
    lines = TICK.read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if MODEL_COMMAND.search(line)] == []


def test_the_post_merge_hook_is_gone() -> None:
    assert not (REPO / "scripts/git-hooks/post-merge").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_escalation_is_recorded_without_a_model(
    tmp_path: Path, dry_run: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    verdict = '{"action": "escalate", "head_pr": 7, "repo": "omniclaude"}'
    # "uv" stands in for the runner with one escalate line, and runs any other
    # python call with this interpreter.
    stubs = {
        "gh": "exit 0",
        "uv": 'while [ "$1" != python ]; do shift; done; shift\n'
        f"case \"$1\" in *run-unstick-queue.py) echo '{verdict}';; "
        f'*) exec "{sys.executable}" "$@";; esac',
    }
    for name, body in stubs.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    state = tmp_path / "state_dir"
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "ONEX_STATE_DIR": str(state),
        "ONEX_REGISTRY_ROOT": str(tmp_path),
    }
    argv = ["bash", str(TICK), *(["--dry-run"] if dry_run else [])]

    result = subprocess.run(
        argv, env=env, capture_output=True, text=True, timeout=120, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
    registry = state / "state/friction/friction.ndjson"
    if dry_run:
        assert not registry.exists()
        return
    assert registry.exists(), result.stdout + result.stderr
    event = json.loads(registry.read_text(encoding="utf-8"))
    assert event["skill"] == "unstick_queue"
    assert event["severity"] == "high"
    assert "omniclaude-7" in event["surface"]

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Run the Lab dev tick shell regression in CI [OMN-19922].

The shell test stubs npm, ps, kill and sleep and builds its own local git
repositories, so it needs no network, launchd or live vite server.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

SHELL_TEST = Path(__file__).with_name("test_omnidash_lab_dev_tick.sh")
CI_WORKFLOW = Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"


@pytest.mark.unit
def test_omnidash_lab_dev_tick_shell_regression() -> None:
    # A git hook exports GIT_DIR and friends, which would redirect the fixtures.
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("GIT_", "OMNIDASH_LAB_DEV_"))
    }
    result = subprocess.run(
        ["bash", str(SHELL_TEST)],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ALL TESTS PASSED" in result.stdout


@pytest.mark.unit
def test_ci_runs_the_lab_dev_tick_regression() -> None:
    # The selective test path need not collect tests/scripts/, so CI names this file.
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    commands = [
        step.get("run", "")
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
    ]
    wrapper = f"tests/scripts/{Path(__file__).name}"
    assert any(wrapper in command for command in commands), (
        f"no ci.yml step runs {wrapper}"
    )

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

SHELL_TEST = Path(__file__).with_name("test_omnidash_lab_dev_tick.sh")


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

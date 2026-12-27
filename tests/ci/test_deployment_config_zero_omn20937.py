# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The shipped tree carries no deployment configuration (OMN-20937).

Runs the public-repo hygiene gate's ``deployment-config`` class over the whole
tree. The gate's CI ratchet only stops the recorded residue from growing; this
test holds the residue at zero.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "scripts" / "public_repo_hygiene_gate.py"


@pytest.mark.unit
def test_deployment_config_class_reports_zero_findings() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(GATE),
            "--repo-root",
            str(REPO_ROOT),
            "--only-classes",
            "deployment-config",
            "--mode",
            "enforce",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

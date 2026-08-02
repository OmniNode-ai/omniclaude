# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Functional command contract for platform-diagnostics skills (OMN-15670)."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from omnimarket.nodes.node_platform_diagnostics.models.model_diagnostics_result import (
    EnumDiagnosticDimension,
    ModelDiagnosticsResult,
)

_REPO_ROOT = Path(__file__).parents[3]
_SYSTEM_STATUS_SKILL = (
    _REPO_ROOT / "plugins" / "onex" / "skills" / "system_status" / "SKILL.md"
)
_FULL_DRY_RUN_MARKER = "For a full 7-dimension platform check:"


def _advertised_full_dry_run_command() -> str:
    content = _SYSTEM_STATUS_SKILL.read_text(encoding="utf-8")
    _, separator, remainder = content.partition(_FULL_DRY_RUN_MARKER)
    assert separator, "system_status must advertise its full 7-dimension command"
    match = re.search(r"```bash\n(?P<command>.*?)\n```", remainder, flags=re.DOTALL)
    assert match is not None, "full 7-dimension command must be a bash code block"
    return match.group("command").strip()


@pytest.mark.unit
def test_advertised_full_dry_run_executes_and_returns_typed_seven_dimensions() -> None:
    """The verbatim skill command must be executable, typed, total, and offline."""
    command = _advertised_full_dry_run_command()
    env = os.environ.copy()
    env["OMNI_HOME"] = str(_REPO_ROOT.parent)
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    completed = subprocess.run(
        ["bash", "-o", "pipefail", "-c", command],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, (
        f"advertised command exited {completed.returncode}\n"
        f"command:\n{command}\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )
    result = ModelDiagnosticsResult.model_validate(json.loads(completed.stdout))
    dimensions = [item.dimension for item in result.dimensions]
    assert Counter(dimensions) == Counter(EnumDiagnosticDimension)

    ci_status = next(
        item
        for item in result.dimensions
        if item.dimension is EnumDiagnosticDimension.CI_STATUS
    )
    assert ci_status.status.value == "WARN"
    assert ci_status.check_count == 0
    assert ci_status.raw_detail == "dry_run=True"
    assert ci_status.actionable_items == ["CI check skipped in dry_run mode"]

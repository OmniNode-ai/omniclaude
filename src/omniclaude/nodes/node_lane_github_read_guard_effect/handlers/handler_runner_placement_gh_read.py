# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One GitHub read for the placement gate, retried when it stalls (OMN-28080).

A stalled read used to escape the gate as `subprocess.TimeoutExpired`, turning
a required check red with a traceback that carries no verdict. The read is
retried as the node contract declares; one that still stalls is returned as a
FAILED read, so every caller's fail-closed handling applies. Standard library
and PyYAML only, because the exported gate installs nothing else.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import yaml

CONTRACT_PATH = Path(__file__).resolve().parents[1] / "contract.yaml"
STALLED_READ_EXIT = 124


def read_policy() -> tuple[int, int]:
    """(timeout in seconds, attempts) as declared in the node contract."""
    declared = yaml.safe_load(CONTRACT_PATH.read_text(encoding="utf-8"))
    policy = declared["runner_placement_gh_read"]
    return int(policy["timeout_seconds"]), int(policy["attempts"])


def run_gh_read(
    args: list[str], env: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one `gh` READ. Every call is a read, so repeating it changes nothing."""
    command = ["gh", *args]
    timeout_seconds, attempts = read_policy()
    for _attempt in range(attempts):
        try:
            return subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=dict(env),
            )
        except subprocess.TimeoutExpired:
            continue
    return subprocess.CompletedProcess(
        command,
        STALLED_READ_EXIT,
        "",
        f"gh read timed out after {timeout_seconds}s on each of {attempts} attempts",
    )

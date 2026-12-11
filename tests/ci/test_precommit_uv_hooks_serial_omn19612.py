# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A filename-taking hook that runs through `uv run` runs one process at a time (OMN-19612).

pre-commit splits a long file list across parallel processes unless the hook says
`require_serial: true`. Each process starts `uv run`, which syncs the shared project
venv first. In the Pre-commit Suite job the sync reinstalls a package every time, so
parallel processes uninstall `omnibase_core` under each other and a sibling dies with
`No module named 'omnibase_core...'` (omniclaude#3375, validate-spdx-headers and
check-no-faked-boundary). Serial execution removes the race without skipping a file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit]

PRECOMMIT_CONFIG = Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml"


def _uv_filename_hooks() -> list[dict]:
    config = yaml.safe_load(PRECOMMIT_CONFIG.read_text(encoding="utf-8"))
    hooks: list[dict] = []
    for repo in config["repos"]:
        if repo.get("repo") != "local":
            continue
        for hook in repo["hooks"]:
            entry = str(hook.get("entry", ""))
            if "uv run" not in entry and "uv-run-worktree-safe" not in entry:
                continue
            if hook.get("pass_filenames", True):
                hooks.append(hook)
    return hooks


def test_positive_control_hooks_are_found() -> None:
    ids = {str(h["id"]) for h in _uv_filename_hooks()}
    assert {"validate-spdx-headers", "check-no-faked-boundary"} <= ids


def test_uv_filename_hooks_are_serial() -> None:
    parallel = sorted(
        str(h["id"])
        for h in _uv_filename_hooks()
        if h.get("require_serial") is not True
    )
    assert parallel == [], (
        "these hooks start `uv run` once per parallel file chunk and race on the "
        f"shared venv sync; add require_serial: true: {parallel}"
    )

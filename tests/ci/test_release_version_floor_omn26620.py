# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The omninode-claude release that carries the one customer onex plugin reads 0.28.1 (OMN-26620).

The release PR changes only pyproject.toml, uv.lock and the ticket contract, so
the evidence gate has no test-side change to lay over the merge base for its
must-fail control. These tests are that change: both files must read at least
0.28.1 (a later release raises the floor, never lowers it), and they must agree.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from packaging.version import Version

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
# The release this ticket cuts; a later release raises it.
FLOOR = Version("0.28.1")
PACKAGE = "omninode-claude"


def _pyproject_version() -> Version:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return Version(data["project"]["version"])


def _locked_version() -> Version:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions = [p["version"] for p in lock["package"] if p["name"] == PACKAGE]
    assert len(versions) == 1, f"uv.lock resolves {PACKAGE} {versions}"
    return Version(versions[0])


def test_pyproject_version_reaches_the_release_floor() -> None:
    assert _pyproject_version() >= FLOOR


def test_lock_entry_reaches_the_release_floor() -> None:
    assert _locked_version() >= FLOOR


def test_pyproject_and_lock_agree() -> None:
    assert _pyproject_version() == _locked_version()

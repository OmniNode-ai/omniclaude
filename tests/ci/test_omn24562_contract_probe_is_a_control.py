# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-24562: a deploy probe of the contract must read the tree it is run in.

repo-evidence / dod-verify runs every item this pull request binds at the merge base as a
must-fail control. A probe pinned to a fix commit's sha reads the same bytes at the head and at
the merge base, so the control passes ("always-pass") and the check is red. A probe that reads
the file in its own tree is red at the merge base and green at the head.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "OMN-24562.yaml"
SHA = re.compile(r"\b[0-9a-f]{40}\b")


def command_checks(item: dict[str, Any]) -> list[str]:
    return [
        str(check["check_value"])
        for check in item.get("checks", [])
        if check.get("check_type") == "command"
    ]


def ac2_probe_commands() -> list[str]:
    contract = yaml.safe_load(CONTRACT.read_text())
    commands: list[str] = []
    for item in contract["dod_evidence"]:
        if "AC2" in item.get("binds_ac", []):
            commands.extend(command_checks(item))
    return commands


def test_ac2_has_a_command_probe() -> None:
    assert ac2_probe_commands(), "AC2 binds no command probe"


def test_ac2_probe_is_not_pinned_to_a_commit() -> None:
    for command in ac2_probe_commands():
        assert not SHA.search(command), f"probe is pinned to a commit: {command}"
        assert "ref=" not in command, f"probe reads a fixed ref: {command}"


def test_ac2_probe_reads_the_handler_in_its_own_tree() -> None:
    contract = yaml.safe_load(CONTRACT.read_text())
    for item in contract["dod_evidence"]:
        if "AC2" in item.get("binds_ac", []):
            for check in item.get("checks", []):
                if check.get("check_type") == "command":
                    assert "handler_subagent_lane_resolve.py" in check["check_value"]
                    assert check.get("cwd", "").endswith("/omniclaude")

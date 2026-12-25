# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The repo-evidence caller pins a receipt gate that leaves a fixed-commit read alone.

A carried evidence item whose only check reads a file at a full commit id returns
the same bytes at every head. From the omnibase_core dev-merge tag below, the
receipt gate no longer runs such an item again when the pull request changes that
file. With an older pin the item runs, the verifier adds a live pull request
read the hosted token cannot make, and repo-evidence / dod-verify goes red.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.ci.receipt_gate_pin import RECEIPT_GATE_REUSABLE

pytestmark = pytest.mark.unit

# First omnibase_core dev-merge tag whose scope step holds the rule.
FIXED_COMMIT_READ_FLOOR_TAG = "dev-20261225210340-05fe4425848a"

_TAG = re.compile(r"dev-(\d{14})-[0-9a-f]{12}")

# Read from the caller itself, not from the test-side constant: the must-fail
# control lays the tests over the merge base, so a constant under tests/ would
# carry the new pin there and the check could not fail.
_CALLER = (
    Path(__file__).resolve().parents[2]
    / ".github/workflows/call-repo-evidence-gate.yml"
)


def _stamp(tag: str) -> int:
    match = _TAG.fullmatch(tag)
    assert match is not None, f"not a dev-merge tag: {tag}"
    return int(match.group(1))


def _caller_pin() -> str:
    found = re.findall(
        rf"uses: {re.escape(RECEIPT_GATE_REUSABLE)}@(\S+)", _CALLER.read_text()
    )
    assert len(found) == 1, f"expected one receipt-gate uses line, found {found}"
    return str(found[0])


def test_pin_is_at_or_after_the_fixed_commit_read_tag() -> None:
    assert _stamp(_caller_pin()) >= _stamp(FIXED_COMMIT_READ_FLOOR_TAG)


def test_floor_control_rejects_the_previous_pin() -> None:
    # Positive control: the pin held before the rule existed sits below the floor.
    assert _stamp("dev-20261108023315-fe0d8082717e") < _stamp(
        FIXED_COMMIT_READ_FLOOR_TAG
    )

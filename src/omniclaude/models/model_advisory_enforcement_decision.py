# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Which enforced job, if any, fails on another workflow's result (OMN-28420)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelAdvisoryEnforcementDecision:
    """``enforced_by`` is the key of the reading job, or None when there is none."""

    enforced_by: str | None

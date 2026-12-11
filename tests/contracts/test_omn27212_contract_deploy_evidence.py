# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-27212: the ticket contract declares a falsifiable deploy probe.

The deploy gate refuses a PR that touches a runtime path unless a cited ticket
contract carries a dod_evidence check that reads a live surface. A grep of a
file in the checkout reads text the PR wrote, so it never goes red.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent.parent
CONTRACT = ROOT / "contracts" / "OMN-27212.yaml"


@pytest.mark.unit
def test_contract_declares_a_falsifiable_deploy_probe() -> None:
    sys.path.insert(0, str(ROOT / ".github" / "actions" / "deploy-gate"))
    from validate_pr_deploy_required import has_deploy_evidence

    assert has_deploy_evidence(CONTRACT, "OMN-27212") is True

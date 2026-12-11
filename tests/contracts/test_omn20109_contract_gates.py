# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""contracts/OMN-20109.yaml satisfies the deploy gate and binds evidence of its own (OMN-20109).

The first head of omniclaude#3349 carried a deploy item that grepped a file in the
checked-out tree, which deploy-gate rejects as non-falsifiable, and no item binding
a criterion, which the repo-evidence control rejects as "zero bound checks".
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent.parent
CONTRACT = ROOT / "contracts" / "OMN-20109.yaml"


def test_contract_declares_a_falsifiable_deploy_probe() -> None:
    sys.path.insert(0, str(ROOT / ".github" / "actions" / "deploy-gate"))
    from validate_pr_deploy_required import has_deploy_evidence

    assert has_deploy_evidence(CONTRACT, "OMN-20109") is True


def test_contract_binds_at_least_one_item_to_a_live_criterion() -> None:
    items = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))["dod_evidence"]
    bound = [i["id"] for i in items if i.get("binds_ac")]
    assert bound, "no dod_evidence item binds a criterion"

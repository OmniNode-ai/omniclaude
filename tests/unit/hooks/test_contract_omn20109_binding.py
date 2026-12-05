# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-20109: the ticket contract binds each own evidence item to a criterion.

repo-evidence dod-verify runs the merge-base control over the bound checks only
(``binds_ac`` non-empty). A contract whose items bind nothing fails that control
with "zero bound checks", so every item must name a criterion label of the ticket.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

CONTRACT = Path(__file__).resolve().parents[3] / "contracts" / "OMN-20109.yaml"
TICKET_LABELS = {"AC1", "AC2", "AC3", "AC4", "AC5"}
OWN_ITEMS = {
    "dod-omn20109-migration-streams",
    "dod-omn20109-installer-state-folder",
}


def _items() -> dict[str, dict]:
    data = yaml.safe_load(CONTRACT.read_text())
    return {item["id"]: item for item in data["dod_evidence"]}


@pytest.mark.unit
def test_own_items_exist() -> None:
    assert set(_items()) >= OWN_ITEMS


@pytest.mark.unit
@pytest.mark.parametrize("item_id", sorted(OWN_ITEMS))
def test_own_item_binds_a_ticket_criterion(item_id: str) -> None:
    binds = _items()[item_id].get("binds_ac")
    assert binds, (
        f"{item_id} binds no criterion; the base control finds zero bound checks"
    )
    assert set(binds) <= TICKET_LABELS

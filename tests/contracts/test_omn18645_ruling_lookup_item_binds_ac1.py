# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-18645's ruling-lookup item binds the live ticket's AC1.

The repo-evidence must-fail control runs only checks that carry ``binds_ac``, so an
item of this change that binds none reads "zero bound checks; nothing is bound, so
nothing can fail".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.unit

_CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "OMN-18645.yaml"
_TEST_FILE = "tests/unit/handlers/test_ruling_lookup_causes_omn18645.py"


def _item(item_id: str) -> dict[str, Any]:
    document = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))
    return next(i for i in document["dod_evidence"] if i["id"] == item_id)


def test_ruling_lookup_item_binds_ac1() -> None:
    item = _item("dod-omn18645-ruling-lookup-names-cause")
    assert item["binds_ac"] == ["AC1"]
    assert _TEST_FILE in item["checks"][0]["check_value"]

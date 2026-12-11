# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-19229's contract validates against omnibase_core's ModelTicketContract.

The ``contract-validation`` required check runs ``ModelTicketContract.model_validate`` on
``contracts/<ticket>.yaml`` at the omnibase-core commit uv.lock pins. That model forbids
extra top-level keys, so a key the model does not declare (``delivers``) fails the check.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from omnibase_core.models.ticket.model_ticket_contract import ModelTicketContract

pytestmark = pytest.mark.unit

_CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "OMN-19229.yaml"


def test_contract_validates_against_ticket_contract_model() -> None:
    data = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))
    ModelTicketContract.model_validate(data)

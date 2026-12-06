# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""contracts/OMN-19229.yaml must validate against the pinned ModelTicketContract.

The ``contract-validation`` CI job loads the contract into omnibase_core's
``ModelTicketContract`` (``extra="forbid"``) at the version ``uv.lock`` pins.
A top-level key the model does not declare, such as ``delivers``, fails it.
"""

from pathlib import Path

import yaml
from omnibase_core.models.ticket.model_ticket_contract import ModelTicketContract

CONTRACT = Path(__file__).resolve().parents[2] / "contracts" / "OMN-19229.yaml"


def test_omn19229_contract_has_only_declared_top_level_keys() -> None:
    data = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    undeclared = set(data) - set(ModelTicketContract.model_fields)
    assert undeclared == set()


def test_omn19229_contract_validates_against_ticket_contract_model() -> None:
    data = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    ModelTicketContract.model_validate(data)

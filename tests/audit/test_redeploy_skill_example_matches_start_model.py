# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-27397: the /onex:redeploy example start payload validates against the node's model.

The skill's `onex run-node node_redeploy_orchestrator --input '<json>'` example was stale:
the node's start command (extra="forbid", `correlation_id` a required UUID) refused
`correlation_id: null`, `skip_sync` and `verify_only` before any redeploy ran. The documented
example is parsed here and validated against `ModelRedeployStartCommand` itself, and every
`--flag` the frontmatter documents must map to a field of that model.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from omnimarket.nodes.node_redeploy_orchestrator.models.model_redeploy_start_command import (
    ModelRedeployStartCommand,
)
from pydantic import ValidationError

SKILL_MD = (
    Path(__file__).resolve().parents[2]
    / "plugins"
    / "onex"
    / "skills"
    / "redeploy"
    / "SKILL.md"
)


def _text() -> str:
    return SKILL_MD.read_text(encoding="utf-8")


def _example_payload() -> dict[str, object]:
    match = re.search(r"--input '(\{.*?\})'", _text(), re.DOTALL)
    assert match, "SKILL.md must show the --input '<json>' start payload"
    payload = json.loads(match.group(1))
    assert isinstance(payload, dict)
    return payload


@pytest.mark.unit
def test_documented_example_validates_against_start_model() -> None:
    ModelRedeployStartCommand.model_validate(_example_payload())


@pytest.mark.unit
def test_documented_example_names_only_model_fields() -> None:
    assert set(_example_payload()) <= set(ModelRedeployStartCommand.model_fields)


@pytest.mark.unit
def test_documented_example_carries_a_uuid_correlation_id() -> None:
    assert isinstance(_example_payload().get("correlation_id"), str)


@pytest.mark.unit
@pytest.mark.parametrize(
    "stale",
    [{"correlation_id": None}, {"skip_sync": False}, {"verify_only": False}],
)
def test_control_stale_payload_is_refused_by_the_model(
    stale: dict[str, object],
) -> None:
    """Known bad: the pre-fix example fields are refused (positive control for the checks above)."""
    payload = {**_example_payload(), **stale}
    with pytest.raises(ValidationError):
        ModelRedeployStartCommand.model_validate(payload)


@pytest.mark.unit
def test_documented_flags_map_to_model_fields() -> None:
    frontmatter = yaml.safe_load(_text().split("---", 2)[1])
    fields = set(ModelRedeployStartCommand.model_fields)
    for arg in frontmatter["args"]:
        name = arg["name"].lstrip("-").replace("-", "_")
        assert name in fields, (
            f"{arg['name']} has no field on ModelRedeployStartCommand"
        )

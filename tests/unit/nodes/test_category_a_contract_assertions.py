# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Contract assertion stubs for Category A critical path skill orchestrator nodes.

Category A: ~65-80 execution-critical nodes with no integration test (OMN-8442 W3.2).
This file covers Batch A — top-20 highest-priority skill orchestrators.

For each node this verifies:
1. contract.yaml exists and is parseable YAML
2. Required top-level fields are present (name, description, node_type, event_bus)
3. Subscribe topic follows onex.cmd.omniclaude.*.v{N} convention
4. Publish topics (success + failure) follow onex.evt.omniclaude.*.v{N} convention
5. node.py exists and NodeClass is importable

These are CONTRACT assertions, not handler behavior tests.
Handler behavior tests (dod_evidence with SIDE_EFFECT_ASSERTED) are tracked in OMN-8459.

Note: Tests marked @pytest.mark.unit run without any infrastructure (no Kafka, no DB).
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

# Root of omniclaude src — resolved relative to this test file
_NODES_ROOT = Path(__file__).parents[3] / "src" / "omniclaude" / "nodes"

# Top-20 Category A critical skill orchestrators (OMN-8442 W3.2 Batch A)
_CATEGORY_A_TOP_20 = [
    "node_skill_build_loop_orchestrator",
    "node_skill_ticket_pipeline_orchestrator",
    "node_skill_ticket_work_orchestrator",
    "node_skill_merge_sweep_orchestrator",
    "node_skill_hostile_reviewer_orchestrator",
    "node_skill_overnight_orchestrator",
    "node_skill_autopilot_orchestrator",
    "node_skill_dispatch_worker_orchestrator",
    "node_skill_epic_team_orchestrator",
    "node_skill_platform_readiness_orchestrator",
    "node_skill_runtime_sweep_orchestrator",
    "node_skill_dod_sweep_orchestrator",
    "node_skill_dod_verify_orchestrator",
    "node_skill_golden_chain_sweep_orchestrator",
    "node_skill_pr_review_orchestrator",
    "node_skill_pr_review_bot_orchestrator",
    "node_skill_coverage_sweep_orchestrator",
    "node_skill_contract_sweep_orchestrator",
    "node_skill_session_orchestrator",
    "node_skill_data_flow_sweep_orchestrator",
]

_CMD_TOPIC_RE = re.compile(r"^onex\.cmd\.omniclaude\.[a-z0-9_\-]+\.v\d+$")
_EVT_TOPIC_RE = re.compile(r"^onex\.evt\.omniclaude\.[a-z0-9_\-]+\.v\d+$")

_REQUIRED_TOP_LEVEL_FIELDS = {
    "name",
    "description",
    "node_type",
    "event_bus",
    "capabilities",
}


def _load_contract(node_name: str) -> dict:
    contract_path = _NODES_ROOT / node_name / "contract.yaml"
    with contract_path.open() as f:
        return yaml.safe_load(f)


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_yaml_exists(node_name: str) -> None:
    contract_path = _NODES_ROOT / node_name / "contract.yaml"
    assert contract_path.exists(), (
        f"contract.yaml missing for {node_name}. "
        f"Run: uv run python scripts/generate_skill_node.py {node_name}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_yaml_parseable(node_name: str) -> None:
    contract = _load_contract(node_name)
    assert isinstance(contract, dict), (
        f"{node_name} contract.yaml did not parse to a dict"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_required_fields(node_name: str) -> None:
    contract = _load_contract(node_name)
    missing = _REQUIRED_TOP_LEVEL_FIELDS - set(contract.keys())
    assert not missing, f"{node_name} contract.yaml missing required fields: {missing}"


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_node_type_is_orchestrator(node_name: str) -> None:
    contract = _load_contract(node_name)
    assert contract.get("node_type") == "ORCHESTRATOR_GENERIC", (
        f"{node_name} expected node_type=ORCHESTRATOR_GENERIC, "
        f"got: {contract.get('node_type')}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_subscribe_topic_convention(node_name: str) -> None:
    contract = _load_contract(node_name)
    event_bus = contract.get("event_bus", {})
    subscribe = event_bus.get("subscribe", {})
    topic = subscribe.get("topic", "")
    # Strip quotes if present (YAML may preserve them from generator)
    topic = topic.strip('"').strip("'")
    assert _CMD_TOPIC_RE.match(topic), (
        f"{node_name} subscribe topic '{topic}' does not match "
        f"pattern onex.cmd.omniclaude.<name>.v<N>"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_publish_topics_convention(node_name: str) -> None:
    contract = _load_contract(node_name)
    event_bus = contract.get("event_bus", {})
    publish = event_bus.get("publish", {})
    for field in ("success_topic", "failure_topic"):
        topic = publish.get(field, "")
        topic = topic.strip('"').strip("'")
        assert _EVT_TOPIC_RE.match(topic), (
            f"{node_name} publish.{field} '{topic}' does not match "
            f"pattern onex.evt.omniclaude.<name>.v<N>"
        )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_subscribe_topics_registry(node_name: str) -> None:
    """subscribe_topics canonical registry must be present and non-empty."""
    contract = _load_contract(node_name)
    event_bus = contract.get("event_bus", {})
    subscribe_topics = event_bus.get("subscribe_topics", [])
    assert isinstance(subscribe_topics, list) and len(subscribe_topics) >= 1, (
        f"{node_name} event_bus.subscribe_topics must be a non-empty list"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_publish_topics_registry(node_name: str) -> None:
    """publish_topics canonical registry must declare at least 2 topics."""
    contract = _load_contract(node_name)
    event_bus = contract.get("event_bus", {})
    publish_topics = event_bus.get("publish_topics", [])
    assert isinstance(publish_topics, list) and len(publish_topics) >= 2, (
        f"{node_name} event_bus.publish_topics must have >= 2 entries "
        f"(success + failure topics)"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_contract_description_non_empty(node_name: str) -> None:
    contract = _load_contract(node_name)
    description = str(contract.get("description", "")).strip()
    assert len(description) >= 10, (
        f"{node_name} description is too short or empty: {description!r}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_node_py_exists(node_name: str) -> None:
    node_py = _NODES_ROOT / node_name / "node.py"
    assert node_py.exists(), f"node.py missing for {node_name}"


@pytest.mark.parametrize("node_name", _CATEGORY_A_TOP_20)
def test_node_class_importable(node_name: str) -> None:
    """NodeClass must be importable without infrastructure side effects."""
    # Convert node_name to module path: node_skill_build_loop_orchestrator -> NodeSkillBuildLoopOrchestrator
    parts = node_name.split("_")
    class_name = "".join(p.capitalize() for p in parts)
    module_path = f"omniclaude.nodes.{node_name}.node"
    try:
        mod = importlib.import_module(module_path)
        assert hasattr(mod, class_name), (
            f"{module_path} does not export {class_name}. "
            f"Check __all__ or class name convention."
        )
    except ImportError as e:
        pytest.fail(f"Cannot import {module_path}: {e}")

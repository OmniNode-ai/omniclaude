# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Contract assertion stubs for Category B skill orchestrator nodes.

Category B: nodes with no dod_evidence and no integration test (OMN-8442 W3).
This file covers Batches B-P — remaining 74 skill orchestrators beyond Batch A.

Same 11-assertion contract check as test_category_a_contract_assertions.py.
Target: close 200+ of 380 Category B gaps in this session (OMN-8442 W3.3-W3.18).

All tests are @pytest.mark.unit — no infrastructure required.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

_NODES_ROOT = Path(__file__).parents[3] / "src" / "omniclaude" / "nodes"

# 74 remaining skill orchestrators (Category B — beyond Batch A top-20)
_CATEGORY_B_ORCHESTRATORS = [
    "node_skill_adversarial_pipeline_orchestrator",
    "node_skill_agent_healthcheck_orchestrator",
    "node_skill_aislop_sweep_orchestrator",
    "node_skill_authorize_orchestrator",
    "node_skill_auto_merge_orchestrator",
    "node_skill_baseline_orchestrator",
    "node_skill_begin_day_orchestrator",
    "node_skill_bus_audit_orchestrator",
    "node_skill_checkpoint_orchestrator",
    "node_skill_ci_watch_orchestrator",
    "node_skill_coderabbit_triage_orchestrator",
    "node_skill_compliance_sweep_orchestrator",
    "node_skill_crash_recovery_orchestrator",
    "node_skill_create_followup_tickets_orchestrator",
    "node_skill_create_ticket_orchestrator",
    "node_skill_dashboard_sweep_orchestrator",
    "node_skill_database_sweep_orchestrator",
    "node_skill_decision_store_orchestrator",
    "node_skill_decompose_epic_orchestrator",
    "node_skill_delegate_orchestrator",
    "node_skill_demo_orchestrator",
    "node_skill_dep_cascade_dedup_orchestrator",
    "node_skill_design_to_plan_orchestrator",
    "node_skill_dispatch_watchdog_orchestrator",
    "node_skill_doc_freshness_sweep_orchestrator",
    "node_skill_duplication_sweep_orchestrator",
    "node_skill_env_parity_orchestrator",
    "node_skill_executing_plans_orchestrator",
    "node_skill_feature_dashboard_orchestrator",
    "node_skill_friction_triage_orchestrator",
    "node_skill_gap_orchestrator",
    "node_skill_generate_node_orchestrator",
    "node_skill_handoff_orchestrator",
    "node_skill_hook_health_alert_orchestrator",
    "node_skill_insights_to_plan_orchestrator",
    "node_skill_integration_sweep_orchestrator",
    "node_skill_linear_epic_org_orchestrator",
    "node_skill_linear_housekeeping_orchestrator",
    "node_skill_linear_insights_orchestrator",
    "node_skill_linear_triage_orchestrator",
    "node_skill_local_review_orchestrator",
    "node_skill_login_orchestrator",
    "node_skill_multi_agent_orchestrator",
    "node_skill_observability_orchestrator",
    "node_skill_onboarding_orchestrator",
    "node_skill_pipeline_audit_orchestrator",
    "node_skill_pipeline_fill_orchestrator",
    "node_skill_plan_audit_orchestrator",
    "node_skill_plan_to_tickets_orchestrator",
    "node_skill_pr_polish_orchestrator",
    "node_skill_pr_watch_orchestrator",
    "node_skill_preflight_orchestrator",
    "node_skill_recall_orchestrator",
    "node_skill_record_friction_orchestrator",
    "node_skill_redeploy_orchestrator",
    "node_skill_refill_sprint_orchestrator",
    "node_skill_release_orchestrator",
    "node_skill_resume_session_orchestrator",
    "node_skill_rewind_orchestrator",
    "node_skill_rrh_orchestrator",
    "node_skill_runner_orchestrator",
    "node_skill_set_session_orchestrator",
    "node_skill_start_environment_orchestrator",
    "node_skill_system_status_orchestrator",
    "node_skill_systematic_debugging_orchestrator",
    "node_skill_tech_debt_sweep_orchestrator",
    "node_skill_ticket_plan_orchestrator",
    "node_skill_using_git_worktrees_orchestrator",
    "node_skill_verification_sweep_orchestrator",
    "node_skill_verify_plugin_orchestrator",
    "node_skill_wave_scheduler_orchestrator",
    "node_skill_worktree_orchestrator",
    "node_skill_writing_skills_orchestrator",
]

_CMD_TOPIC_RE = re.compile(r"^onex\.cmd\.omniclaude\.[a-z0-9_\-]+\.v\d+$")
_EVT_TOPIC_RE = re.compile(r"^onex\.evt\.omniclaude\.[a-z0-9_\-]+\.v\d+$")

_REQUIRED_FIELDS = {"name", "description", "node_type", "event_bus", "capabilities"}


def _load_contract(node_name: str) -> dict:
    contract_path = _NODES_ROOT / node_name / "contract.yaml"
    with contract_path.open() as f:
        return yaml.safe_load(f)


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_yaml_exists(node_name: str) -> None:
    assert (_NODES_ROOT / node_name / "contract.yaml").exists(), (
        f"contract.yaml missing for {node_name}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_yaml_parseable(node_name: str) -> None:
    assert isinstance(_load_contract(node_name), dict), (
        f"{node_name} contract.yaml did not parse to a dict"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_required_fields(node_name: str) -> None:
    contract = _load_contract(node_name)
    missing = _REQUIRED_FIELDS - set(contract.keys())
    assert not missing, f"{node_name} missing required fields: {missing}"


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_node_type_is_orchestrator(node_name: str) -> None:
    contract = _load_contract(node_name)
    assert contract.get("node_type") == "ORCHESTRATOR_GENERIC", (
        f"{node_name} expected ORCHESTRATOR_GENERIC, got: {contract.get('node_type')}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_subscribe_topic_convention(node_name: str) -> None:
    contract = _load_contract(node_name)
    topic = (
        contract.get("event_bus", {})
        .get("subscribe", {})
        .get("topic", "")
        .strip('"')
        .strip("'")
    )
    assert _CMD_TOPIC_RE.match(topic), (
        f"{node_name} subscribe topic '{topic}' does not match onex.cmd.omniclaude.*.v{{N}}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_publish_topics_convention(node_name: str) -> None:
    contract = _load_contract(node_name)
    publish = contract.get("event_bus", {}).get("publish", {})
    for field in ("success_topic", "failure_topic"):
        topic = publish.get(field, "").strip('"').strip("'")
        assert _EVT_TOPIC_RE.match(topic), (
            f"{node_name} publish.{field} '{topic}' does not match onex.evt.omniclaude.*.v{{N}}"
        )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_subscribe_topics_registry(node_name: str) -> None:
    contract = _load_contract(node_name)
    sub = contract.get("event_bus", {}).get("subscribe_topics", [])
    assert isinstance(sub, list) and len(sub) >= 1, (
        f"{node_name} event_bus.subscribe_topics must be a non-empty list"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_publish_topics_registry(node_name: str) -> None:
    contract = _load_contract(node_name)
    pub = contract.get("event_bus", {}).get("publish_topics", [])
    assert isinstance(pub, list) and len(pub) >= 2, (
        f"{node_name} event_bus.publish_topics must have >= 2 entries"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_contract_description_non_empty(node_name: str) -> None:
    contract = _load_contract(node_name)
    desc = str(contract.get("description", "")).strip()
    assert len(desc) >= 10, f"{node_name} description too short: {desc!r}"


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_node_py_exists(node_name: str) -> None:
    assert (_NODES_ROOT / node_name / "node.py").exists(), (
        f"node.py missing for {node_name}"
    )


@pytest.mark.parametrize("node_name", _CATEGORY_B_ORCHESTRATORS)
def test_node_class_importable(node_name: str) -> None:
    parts = node_name.split("_")
    class_name = "".join(p.capitalize() for p in parts)
    module_path = f"omniclaude.nodes.{node_name}.node"
    try:
        mod = importlib.import_module(module_path)
        assert hasattr(mod, class_name), f"{module_path} does not export {class_name}"
    except ImportError as e:
        pytest.fail(f"Cannot import {module_path}: {e}")

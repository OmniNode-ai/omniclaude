# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The hard-coded parameter ratchet (OMN-28039, child of OMN-28030).

limits, timeouts, retries, intervals, counts, URLs, hosts, ports and model names live only as
contract defaults, which the settings store overrides. The shared check
(``check-hardcoded-model-config-compute``, families O and B) holds the count that exists today in
``config/hardcoded_model_config_baseline.yaml`` and lets it only shrink. These tests pin the three
properties that make it a ratchet here: the hook and the workflow run one core revision, a new
literal fails while the committed baseline passes, and the moved values are read from their contract.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from omnibase_core.validators.no_unguarded_git_subprocess import scrub_git_location_env

from omniclaude.config.settings import Settings
from omniclaude.handlers.work_ledger_rows import (
    LedgerRowsUnavailable,
    reader_timeout_s,
)
from omniclaude.lib.core.agent_router import AgentRouter
from omniclaude.lib.core.intelligence_event_client import IntelligenceEventClient
from omniclaude.lib.core.routing_event_client import (
    RoutingEventClient,
    RoutingEventClientContext,
    route_via_events,
)
from omniclaude.models.model_lib_timeouts import lib_timeouts

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
BASELINE = REPO_ROOT / "config" / "hardcoded_model_config_baseline.yaml"
PRE_COMMIT = REPO_ROOT / ".pre-commit-config.yaml"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "hardcoded-model-config.yml"
CHECKER = (
    "omnibase_core.validation.hardcoded_model_config.runtime_hardcoded_model_config"
)
#: The baseline entries the adoption wrote at the core revision that first carried families O and B.
#: The ratchet holds below it; the shared check refuses any growth.
ADOPTED_ENTRIES = 1007


def _hook_rev() -> str:
    text = PRE_COMMIT.read_text(encoding="utf-8")
    found = re.search(
        r"repo: https://github\.com/OmniNode-ai/omnibase_core\n\s+rev: (?P<rev>\S+)\n"
        r"\s+hooks:\n\s+- id: check-hardcoded-model-config-compute\b",
        text,
    )
    assert found, (
        "check-hardcoded-model-config-compute is not wired in .pre-commit-config.yaml"
    )
    return found["rev"]


def _run_checker(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", CHECKER, *args],
        cwd=cwd,
        env=scrub_git_location_env(os.environ),
        capture_output=True,
        text=True,
        check=False,
    )


def _scratch_repo(root: Path, source: str) -> None:
    subprocess.run(
        ["git", "init", "-q"],
        cwd=root,
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    package = root / "src" / "scratch_pkg"
    package.mkdir(parents=True)
    (package / "mod.py").write_text(source, encoding="utf-8")
    subprocess.run(
        ["git", "add", "-A"],
        cwd=root,
        check=True,
        env=scrub_git_location_env(os.environ),
    )


def test_pin_parity_hook_rev_and_workflow_core_ref_name_one_commit() -> None:
    rev = _hook_rev()
    core_ref = re.search(
        r"core_ref:\s*(?P<sha>[0-9a-f]{40})", WORKFLOW.read_text("utf-8")
    )
    assert core_ref, "the workflow carries no 40-hex core_ref"
    assert rev.startswith("dev-"), f"the hook rev {rev} is not a core dev-merge tag"
    assert core_ref["sha"].startswith(rev.rsplit("-", 1)[1])


def test_new_literal_fails_baseline_passes(tmp_path: Path) -> None:
    _scratch_repo(
        tmp_path,
        "def fetch(timeout_s: float = 150.0) -> float:\n    return timeout_s\n",
    )
    baseline = tmp_path / "baseline.yaml"
    baseline.write_text("schema_version: 1\nentries: []\n", encoding="utf-8")
    refused = _run_checker(tmp_path, "--all", "--baseline", str(baseline))
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert "timeout_s=150.0" in refused.stdout

    written = _run_checker(
        tmp_path, "--all", "--baseline", str(baseline), "--write-baseline"
    )
    assert written.returncode == 0, written.stdout + written.stderr
    accepted = _run_checker(tmp_path, "--all", "--baseline", str(baseline))
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr

    (tmp_path / "src" / "scratch_pkg" / "other.py").write_text(
        "def poll(request_timeout_ms: int = 5000) -> int:\n    return request_timeout_ms\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "add", "-A"],
        cwd=tmp_path,
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    grown = _run_checker(tmp_path, "--all", "--baseline", str(baseline))
    assert grown.returncode == 1, grown.stdout + grown.stderr
    assert "request_timeout_ms=5000" in grown.stdout


def test_committed_baseline_is_below_the_adopted_count() -> None:
    entries = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))["entries"]
    assert len(entries) < ADOPTED_ENTRIES


def test_agent_router_count_comes_from_the_lib_timeouts_contract() -> None:
    contract = yaml.safe_load(
        (
            REPO_ROOT / "src/omniclaude/contracts/contract_omniclaude_lib_timeouts.yaml"
        ).read_text("utf-8")
    )["lib"]
    assert (
        lib_timeouts().agent_router_max_recommendations
        == contract["agent_router_max_recommendations"]
    )
    for method in (AgentRouter.route, AgentRouter.route_async):
        default = inspect.signature(method).parameters["max_recommendations"].default
        assert default == lib_timeouts().agent_router_max_recommendations


def test_moved_values_leave_no_literal_in_their_modules() -> None:
    moved = {
        "src/omniclaude/lib/core/agent_router.py": ("max_recommendations: int = 5",),
        "src/omniclaude/lib/kafka_producer_utils.py": (
            "KAFKA_PUBLISH_TIMEOUT_SECONDS",
        ),
        "src/omniclaude/handlers/work_ledger_rows.py": ("timeout_s: float = 150.0",),
        "src/omniclaude/handlers/work_ledger_ruling_lookup.py": (
            "timeout_s: float = 150.0",
        ),
    }
    for relative, literals in moved.items():
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        for literal in literals:
            assert literal not in text, f"{relative} still spells {literal}"


def test_reader_bound_comes_from_the_contract_then_the_overlay_then_the_caller() -> (
    None
):
    contract_bound = reader_timeout_s({})
    assert contract_bound > 0
    assert reader_timeout_s({"OMNICLAUDE_WORK_LEDGER_READER_TIMEOUT_S": "7.5"}) == 7.5
    assert (
        reader_timeout_s({"OMNICLAUDE_WORK_LEDGER_READER_TIMEOUT_S": "7.5"}, 3.0) == 3.0
    )


@pytest.mark.parametrize("bad", ["0", "-1", "nan", "inf", "soon"])
def test_reader_bound_overlay_that_is_not_positive_and_finite_is_refused(
    bad: str,
) -> None:
    with pytest.raises(LedgerRowsUnavailable):
        reader_timeout_s({"OMNICLAUDE_WORK_LEDGER_READER_TIMEOUT_S": bad})


#: The value AC3 names for each parameter: no module may spell it as that parameter's own default
#: or argument. A contract file is where the value is declared, so only Python files are read.
MOVED_LITERALS: dict[str, float] = {
    "max_recommendations": 5,
    "request_timeout_ms": 5000,
    "timeout_s": 150,
}


def _named_values(tree: ast.AST) -> list[tuple[str, ast.expr, int]]:
    """Every (name, value) pair a module spells: defaults, keywords, assignments, CLI options."""
    pairs: list[tuple[str, ast.expr, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            for arg, default in zip(
                positional[len(positional) - len(args.defaults) :],
                args.defaults,
                strict=True,
            ):
                pairs.append((arg.arg, default, node.lineno))
            for arg, kw_default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
                if kw_default is not None:
                    pairs.append((arg.arg, kw_default, node.lineno))
        elif isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg is not None:
                    pairs.append((keyword.arg, keyword.value, node.lineno))
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                option = first.value.lstrip("-").replace("-", "_")
                pairs.extend(
                    (option, k.value, node.lineno)
                    for k in node.keywords
                    if k.arg == "default"
                )
        elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    pairs.append((target.id, node.value, node.lineno))
                elif isinstance(target, ast.Attribute):
                    pairs.append((target.attr, node.value, node.lineno))
    return pairs


def test_moved_values_read_contract_no_module_spells_them() -> None:
    spelled: list[str] = []
    for top in ("src", "plugins", "scripts"):
        for path in sorted((REPO_ROOT / top).rglob("*.py")):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for name, value, line in _named_values(tree):
                if (
                    name in MOVED_LITERALS
                    and isinstance(value, ast.Constant)
                    and value.value == MOVED_LITERALS[name]
                ):
                    spelled.append(f"{path.relative_to(REPO_ROOT)}:{line} {name}")
    assert not spelled, "\n".join(spelled)


def test_moved_values_read_contract_defaults_of_the_lib_callers() -> None:
    declared = yaml.safe_load(
        (
            REPO_ROOT / "src/omniclaude/contracts/contract_omniclaude_lib_timeouts.yaml"
        ).read_text("utf-8")
    )["lib"]
    node = yaml.safe_load(
        (
            REPO_ROOT
            / "src/omniclaude/nodes/node_routing_emission_effect/contract.yaml"
        ).read_text("utf-8")
    )
    timeout_ms = node["defaults"]["kafka_request_timeout_ms"]
    count = declared["agent_router_max_recommendations"]
    for client_type in (IntelligenceEventClient, RoutingEventClient):
        assert client_type("broker:1").request_timeout_ms == timeout_ms
        assert client_type("broker:1", request_timeout_ms=7).request_timeout_ms == 7
    assert RoutingEventClientContext("broker:1").client.request_timeout_ms == timeout_ms
    assert Settings.model_fields["request_timeout_ms"].get_default(
        call_default_factory=True
    ) == (timeout_ms)
    for function in (RoutingEventClient.request_routing, route_via_events):
        parameters = inspect.signature(function).parameters
        assert parameters["max_recommendations"].default == count


def test_moved_values_read_contract_plugin_router_reads_its_own_contract(
    tmp_path: Path,
) -> None:
    hooks = REPO_ROOT / "plugins/onex/hooks"
    contract = hooks / "contracts/contract_agent_router.json"
    declared = json.loads(contract.read_text(encoding="utf-8"))
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); import agent_router;"
        "from pathlib import Path;"
        "print(agent_router.default_max_recommendations());"
        "print(agent_router.default_max_recommendations(Path(sys.argv[2])))"
    )
    changed = tmp_path / "contract.json"
    changed.write_text('{"router": {"max_recommendations": 2}}', encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", probe, str(hooks / "lib"), str(changed)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.split() == [str(declared["router"]["max_recommendations"]), "2"]

# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-26202: structure-shaped searches are pointed at the code graph.

AC2 refusals, AC3 allow and fail-open, AC4 overlay mode and one counted event. The graph is a
fixture probe for the decision tests; the process tests run the node's hook entry with a
stand-in graph interpreter under a fixture registry root. The entry is not registered in
hooks.json yet (OMN-26202).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from omnibase_core.validators.no_unguarded_git_subprocess import scrub_git_location_env

from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_mode import (
    EnumSearchGuardMode,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.handlers.handler_code_graph_search_guard import (
    HandlerCodeGraphSearchGuard,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_graph_answer import (
    ModelGraphAnswer,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_candidate import (
    ModelSearchCandidate,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_decision import (
    ModelSearchGuardDecision,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_request import (
    ModelSearchGuardRequest,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_settings import (
    ModelSearchGuardSettings,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
ENTRY = "omniclaude.nodes.node_lane_github_read_guard_effect.runtime_code_graph_search_guard"
NODE = ROOT / "src/omniclaude/nodes/node_lane_github_read_guard_effect"
HEAD = "a" * 40


class FixtureProbe:
    def __init__(self, status: str = "found", answered_from: str = HEAD[:12]) -> None:
        self.answer = ModelGraphAnswer(
            status=status, answered_from=answered_from, checkout_commits=(HEAD,)
        )
        self.asked: list[ModelSearchCandidate] = []

    def ask(
        self, candidate: ModelSearchCandidate, timeout_seconds: float
    ) -> ModelGraphAnswer:
        self.asked.append(candidate)
        return self.answer


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    home = tmp_path / "registry"
    for checkout in (home / "somerepo", home / "omni_worktrees/T-1/somerepo"):
        (checkout / ".git").mkdir(parents=True)
        (checkout / "src/pkg").mkdir(parents=True)
    (home / "somerepo/src/pkg/a.py").write_text("x = 1\n")
    return home


def _decide(
    registry: Path,
    tool: str,
    probe: FixtureProbe | None = None,
    mode: EnumSearchGuardMode = EnumSearchGuardMode.BLOCK,
    **operands: str,
) -> ModelSearchGuardDecision:
    probe = probe or FixtureProbe()
    request = ModelSearchGuardRequest(
        tool_name=tool,
        cwd=str(registry / "somerepo"),
        registry_root=str(registry),
        settings=ModelSearchGuardSettings(
            mode=mode,
            switch_date=date(2027, 1, 1),
            lookup_timeout_seconds=2,
            default_repo="somerepo",
        ),
        **operands,
    )
    handler = HandlerCodeGraphSearchGuard()
    decision = handler.handle(request)
    if decision.candidate is None:
        return decision
    answer = probe.ask(decision.candidate, 2)
    return handler.handle(request.model_copy(update={"answer": answer}))


@pytest.mark.parametrize(
    ("tool", "operands", "question"),
    [
        (
            "Grep",
            {"pattern": "def build_version"},
            "definition --repo somerepo --symbol build_version",
        ),
        ("Grep", {"pattern": "^class CodeGraphLookup\\b"}, "--symbol CodeGraphLookup"),
        ("Grep", {"pattern": "from a.b import Thing"}, "--symbol Thing"),
        (
            "Grep",
            {"pattern": "import a.b"},
            "importers --repo somerepo --path src/a/b.py",
        ),
        ("Grep", {"pattern": "CodeGraphLookup"}, "--symbol CodeGraphLookup"),
        ("Grep", {"pattern": "answer_lookup"}, "--symbol answer_lookup"),
        (
            "Grep",
            {"pattern": "node_code_graph_effect"},
            "locate --repo somerepo --target node_code_graph_effect",
        ),
        ("Grep", {"pattern": "handler_code_graph.py"}, "--symbol HandlerCodeGraph"),
        ("Glob", {"pattern": "**/contract.yaml"}, "handlers --repo somerepo"),
        ("Glob", {"pattern": "**/node_x_effect/**"}, "--target node_x_effect"),
        ("Bash", {"command": "grep -rn 'def answer' src"}, "--symbol answer"),
        (
            "Bash",
            {"command": "cd $OMNI_HOME && rg -n CodeGraphLookup somerepo"},
            "--symbol CodeGraphLookup",
        ),
        (
            "Bash",
            {"command": "find $OMNI_HOME -name '*.py'"},
            "handlers --repo somerepo",
        ),
        (
            "Bash",
            {"command": "find $OMNI_HOME/omni_worktrees"},
            "handlers --repo somerepo",
        ),
        ("Bash", {"command": "find . -name 'handler_a_b.py'"}, "--symbol HandlerAB"),
        ("Bash", {"command": "ls -R $OMNI_HOME/somerepo"}, "handlers --repo somerepo"),
    ],
)
def test_structure_search_is_refused_with_the_graph_command(
    registry: Path, tool: str, operands: dict[str, str], question: str
) -> None:
    decision = _decide(registry, tool, **operands)
    assert (decision.verdict.value, decision.reason.value) == (
        "refuse",
        "structure-search",
    )
    assert (
        "omnimarket.nodes.node_code_graph_effect lookup --question" in decision.message
    )
    assert question in decision.message


@pytest.mark.parametrize(
    ("tool", "operands", "reason"),
    [
        ("Grep", {"pattern": "connection refused by peer"}, "exact-text"),
        ("Grep", {"pattern": "CodeGraphLookup", "glob": "*.md"}, "non-code-file"),
        ("Grep", {"pattern": "CodeGraphLookup", "path": "src/pkg/a.py"}, "exact-path"),
        ("Glob", {"pattern": "src/pkg/*.py"}, "one-directory"),
        ("Bash", {"command": "grep -n answer_lookup src/pkg/a.py"}, "exact-path"),
        ("Bash", {"command": "cat x | grep -r answer_lookup"}, "not-a-search"),
        (
            "Bash",
            {"command": "find src/pkg -maxdepth 1 -name 'node_a'"},
            "one-directory",
        ),
        ("Bash", {"command": "find . -name '*.md'"}, "non-code-file"),
        (
            "Bash",
            {"command": "grep -r answer_lookup /tmp/elsewhere"},
            "outside-registry",
        ),
    ],
)
def test_other_searches_are_allowed_without_asking(
    registry: Path, tool: str, operands: dict[str, str], reason: str
) -> None:
    probe = FixtureProbe()
    decision = _decide(registry, tool, probe, **operands)
    assert (decision.verdict.value, decision.reason.value) == ("allow", reason)
    assert probe.asked == []


@pytest.mark.parametrize(
    ("status", "answered_from", "reason"),
    [
        ("not-found", HEAD[:12], "name-not-held"),
        ("found", "b" * 12, "stale-index"),
        ("timeout", "", "graph-slow"),
        ("failed", "", "graph-unavailable"),
    ],
)
def test_every_doubt_allows_with_its_reason(
    registry: Path, status: str, answered_from: str, reason: str
) -> None:
    decision = _decide(
        registry, "Grep", FixtureProbe(status, answered_from), pattern="CodeGraphLookup"
    )
    assert (decision.verdict.value, decision.reason.value) == ("allow", reason)


def test_counting_mode_would_refuse(registry: Path) -> None:
    decision = _decide(
        registry, "Grep", mode=EnumSearchGuardMode.WARN, pattern="CodeGraphLookup"
    )
    assert decision.verdict.value == "would-refuse"


def test_hook_source_holds_no_literal_mode_value() -> None:
    sources = [*NODE.glob("handlers/*search*.py"), *NODE.glob("*search_guard.py")]
    assert len(sources) == 2
    for source in sources:
        text = source.read_text()
        assert '"warn"' not in text and "'warn'" not in text
        assert 'mode="block"' not in text and 'mode == "block"' not in text


def _run_hook(
    tmp_path: Path, registry: Path, overlay_block: str | None
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, str]]]:
    graph = registry / "omnimarket/.venv/bin/python"
    graph.parent.mkdir(parents=True, exist_ok=True)
    graph.write_text(
        f"#!/bin/sh\necho 'LOOKUP question=definition status=found answered_from={HEAD[:12]}'\n"
    )
    graph.chmod(0o755)
    git_dir = registry / "somerepo/.git"
    subprocess.run(["rm", "-rf", str(git_dir)], check=True)
    env = {
        k: v
        for k, v in scrub_git_location_env(os.environ).items()
        if not k.startswith("ONEX_")
    }
    repo = registry / "somerepo"
    for argv in (
        ["init", "-q"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "x",
        ],
    ):
        subprocess.run(
            ["git", "-C", str(repo), *argv],
            check=True,
            env=scrub_git_location_env(os.environ),
        )
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=scrub_git_location_env(os.environ),
    ).stdout.strip()
    graph.write_text(
        f"#!/bin/sh\necho 'LOOKUP question=definition status=found answered_from={head[:12]}'\n"
    )
    overlays = tmp_path / "overlays"
    node_overlay = overlays / "node_lane_github_read_guard_effect"
    node_overlay.mkdir(parents=True, exist_ok=True)
    if overlay_block is not None:
        (node_overlay / "overlay.yaml").write_text(overlay_block)
    env.update(
        OMNI_HOME=str(registry),
        ONEX_STATE_DIR=str(tmp_path / "state"),
        ONEX_HOOK_LOG=str(tmp_path / "hooks.log"),
        ONEX_SKILL_OVERLAY_ROOTS=str(overlays),
        PLUGIN_PYTHON_BIN=sys.executable,
        OMNICLAUDE_MODE="full",
        HOME=str(tmp_path),
    )
    payload = {
        "tool_name": "Grep",
        "tool_input": {"pattern": "CodeGraphLookup"},
        "cwd": str(repo),
    }
    done = subprocess.run(
        [sys.executable, "-m", ENTRY],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    log = tmp_path / "state/hooks/logs/code-graph-search-guard.jsonl"
    rows = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return done, rows


def _block(mode: str) -> str:
    return (
        "code_graph_search_guard:\n"
        f"  mode: {mode}\n  switch_date: 2027-01-01\n"
        "  lookup_timeout_seconds: 5\n  default_repo: somerepo\n"
    )


def test_process_entry_refuses_in_block_mode(tmp_path: Path, registry: Path) -> None:
    done, rows = _run_hook(tmp_path, registry, _block("block"))
    assert done.returncode == 2, done.stderr
    assert "--symbol CodeGraphLookup" in json.loads(done.stdout)["reason"]
    assert [r["verdict"] for r in rows] == ["refuse"]


def test_process_entry_counts_one_event_in_warn_mode(
    tmp_path: Path, registry: Path
) -> None:
    done, rows = _run_hook(tmp_path, registry, _block("warn"))
    assert (done.returncode, done.stdout) == (0, ""), done.stderr
    assert [(r["verdict"], r["mode"]) for r in rows] == [("would-refuse", "warn")]


@pytest.mark.parametrize(
    "block", [None, "code_graph_search_guard:\n  switch_date: 2027-01-01\n"]
)
def test_missing_overlay_value_is_a_typed_refusal_and_no_default(
    tmp_path: Path, registry: Path, block: str | None
) -> None:
    done, rows = _run_hook(tmp_path, registry, block)
    assert (done.returncode, done.stdout) == (1, ""), done.stderr
    assert "refused to judge" in done.stderr
    assert [(r["verdict"], r["reason"]) for r in rows] == [
        ("config-refused", "overlay-value-missing")
    ]

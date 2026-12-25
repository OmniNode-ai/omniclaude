# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Tests for the hook-edge lane contract and its resolver/gate (OMN-17204).

OMN-17204 is the RULE half of the hook-edge lane defect; OMN-17034 is the
INSTANCE half. Before this ticket, the answer to "which lane does the hook
edge publish to" was decided by shell sourcing order inside
``plugins/onex/hooks/scripts/common.sh`` (which sources ``~/.omnibase/.env``
under ``set -a`` *after* the Claude session env is already in place), racing
against ``~/.claude/settings.json``'s own ``KAFKA_BOOTSTRAP_SERVERS`` export
and against ``omnibase_infra/config/overlays/mac-dev.yaml`` -- three surfaces,
three answers, no declared authority. That undeclared fact produced three
separate wrong conclusions (OMN-16162 flipped Done -> Backlog on a wrong-lane
probe, OMN-16996 was filed then falsified, ``beta/GOAL.md`` row 0's hook
clause was written unfalsifiable).

These tests pin the three acceptance criteria:

  * **AC1** -- the broker target is resolved from the contract, and every
    ``*_bus_mirror.sh`` applies that resolution *after* ``common.sh``, so no
    ``.env`` sourcing order can pick a lane.
  * **AC2** -- a publisher/consumer lane mismatch on the hook topics is caught
    by a check that returns non-zero, not by a human reading two offsets.
  * **AC3** -- neither ``~/.claude/settings.json`` nor ``~/.omnibase/.env`` is
    the authority any more; the contract is, and a surface that disagrees is
    reported by the check rather than silently winning.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("hook_lane_overlay")]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOKS_DIR = _REPO_ROOT / "plugins" / "onex" / "hooks"
_LIB_DIR = _HOOKS_DIR / "lib"
_SCRIPTS_DIR = _HOOKS_DIR / "scripts"
_CONTRACT_PATH = _HOOKS_DIR / "contracts" / "hook_edge_lane.yaml"
_SHELL_RESOLVER = _SCRIPTS_DIR / "hook_edge_lane.sh"
_VALIDATOR = _REPO_ROOT / "scripts" / "validation" / "validate_hook_edge_lane.py"

_BUS_MIRROR_SCRIPTS = (
    "session_start_bus_mirror.sh",
    "session_end_bus_mirror.sh",
    "post_tool_use_bus_mirror.sh",
    "user_prompt_submit_bus_mirror.sh",
)


def _load_lib() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "hook_edge_lane", _LIB_DIR / "hook_edge_lane.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["hook_edge_lane"] = module
    spec.loader.exec_module(module)
    return module


# =============================================================================
# AC1 -- the lane is declared in a contract, not derived from sourcing order
# =============================================================================


def test_contract_file_exists() -> None:
    """The hook edge has exactly one declared lane authority."""
    assert _CONTRACT_PATH.is_file(), (
        f"missing hook-edge lane contract at {_CONTRACT_PATH}; without it the "
        "lane is still decided by .env sourcing order"
    )


def test_contract_declares_one_lane_for_both_sides() -> None:
    """Publisher and relay consumer read the SAME declared lane name.

    The pairing is a single field, not two fields that could drift apart --
    that is the structural half of AC2: a declaration in which publisher and
    consumer disagree is unrepresentable.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)

    assert contract.lane, "contract must name a lane"
    assert contract.lane in contract.known_lanes, (
        f"declared lane {contract.lane!r} is not one of the known lanes "
        f"{sorted(contract.known_lanes)}"
    )
    # The relay's required network is derived from the same lane entry, so a
    # publisher/consumer split cannot be written down in the first place.
    assert (
        contract.relay_required_network == contract.known_lanes[contract.lane].network
    ), "relay network must be the declared lane's network, not an independent value"


def test_contract_declares_the_dev_lane_per_the_ruling() -> None:
    """OMN-17034's behaviour ruling, made 2026-09-10 by the operator.

    OMN-17204 declared the pairing but deliberately left the lane CHOICE to
    OMN-17034, because repointing the publisher is a behaviour decision, not a
    declaration cleanup. The operator made that decision on 2026-09-10: the
    local hook producer targets the DEV lane directly, rather than depending on
    the stability -> dev gateway mirror to carry its rows across.

    This test pins the decided value. Without it the lane is a free field again
    and the next edit that flips it back is indistinguishable from a typo.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)

    assert contract.lane == "dev", (
        f"the hook edge declares lane {contract.lane!r}; the 2026-09-10 operator "
        "ruling (OMN-17034) is that the local hook producer publishes to the DEV "
        "lane directly, which is also the lane node_projection_work_events reads "
        "omninode_internal.work_events from"
    )
    # Derived, never re-spelled: the network literal has one home, known_lanes.
    assert contract.relay_required_network == contract.known_lanes["dev"].network, (
        "the relay must consume the same dev lane the publisher writes to"
    )
    assert contract.bootstrap_servers == contract.configured_brokers()["dev"]


def test_contract_prose_records_the_ruling_rather_than_the_old_refusal() -> None:
    """The header cannot still say the file refuses to make the lane choice.

    Prose that contradicts the declaration below it is how a reader ends up
    trusting the wrong half of the same file. The refusal sentence was correct
    while the ruling was outstanding; it is false the moment ``lane`` moves.
    """
    text = _CONTRACT_PATH.read_text(encoding="utf-8")
    assert "deliberately does NOT silently repoint the publisher" not in text, (
        "the contract still carries OMN-17204's refusal-to-rule prose while "
        "declaring a repointed lane — amend the header to record the ruling"
    )
    assert "2026-09-10" in text, (
        "the header must date the ruling that moved the lane, so a later reader "
        "can tell a decision from a drive-by edit"
    )
    assert "OMN-18134" in text, (
        "the header must name the ticket that retires the secondary "
        "stability -> dev gateway mirror path"
    )


def test_contract_bootstrap_servers_matches_declared_lane() -> None:
    """The exported broker is the declared lane's broker, not a free-text value."""
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)
    assert contract.bootstrap_servers == contract.configured_brokers()[contract.lane]


def test_contract_declares_the_hook_topics() -> None:
    """Every event type the bus-mirror hooks emit is covered by the pairing.

    The contract names canonical-registry CONSTANTS, never topic literals, so
    the topic string keeps exactly one home
    (``src/omniclaude/hooks/topic_registry.yaml``). This resolves them and
    compares against what the scripts actually emit.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)
    resolved = lib.resolve_governed_event_types(contract, repo_root=_REPO_ROOT)
    assert set(resolved) == set(contract.governed_topics)
    # CLAUDE_HOOK_EVENT is the eighth (OMN-18471 AC7). It was in the live
    # producer fan-out and in no revision of this list, and that was not a
    # paperwork gap: with the other seven granted and this one not, EVERY
    # publish failed on it, the journal held at its 50,000-record bound and
    # zero records drained. It is also the only `onex.cmd.omniintelligence.*`
    # topic here -- the access-restricted class -- so omitting it also
    # understated the blast radius of the grant this list implies.
    assert set(contract.governed_topics) == {
        "PROMPT_SUBMITTED",
        "SESSION_ENDED",
        "SESSION_STARTED",
        "SKILL_COMPLETED",
        "SKILL_STARTED",
        "TOOL_EXECUTED",
        "TOOL_OUTPUT_CAPTURED",
        "CLAUDE_HOOK_EVENT",
    }

    emitted: set[str] = set()
    for name in _BUS_MIRROR_SCRIPTS:
        text = (_SCRIPTS_DIR / name).read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("--event-type"):
                emitted.add(stripped.split('"')[1])

    assert emitted, "no --event-type found in the bus-mirror scripts"
    missing = emitted - set(resolved.values())
    assert not missing, (
        f"hook topics emitted but not declared on the lane contract: {sorted(missing)}"
    )


def test_contract_declares_every_event_class_the_edge_emits() -> None:
    """OMN-18471 AC2: the contract declares CLASSES, not only topics.

    The topic assertion above could not have caught the OMN-18471 defect.
    Eight classes -- skill.started, skill.completed, agent.action,
    response.stopped, session.outcome, routing.feedback, llm.cost.completed,
    utilization.scoring.requested -- had call sites on this edge and no
    delivery path at all from 2026-06-08, because their only emitter was
    emit_via_daemon and that socket was gone. Their topics were beside the
    point; nothing compared the emitted CLASS list against the contract.

    A class list and a topic list are genuinely different: `prompt.submitted`
    fans out to two topics, and `response.stopped` shares one of them.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)
    declared = set(contract.governed_event_classes)

    twelve = {
        "session.started",
        "session.ended",
        "tool.executed",
        "prompt.submitted",
        "skill.started",
        "skill.completed",
        "agent.action",
        "response.stopped",
        "session.outcome",
        "routing.feedback",
        "llm.cost.completed",
        "utilization.scoring.requested",
    }
    assert not twelve - declared, (
        f"classes the edge emits that the contract does not declare: "
        f"{sorted(twelve - declared)}"
    )

    # dod.guard.fired is the thirteenth, found by the gate rather than by the
    # ticket: it already appends to the journal
    # (pre_tool_use_dod_completion_guard.sh) and was undeclared too.
    assert "dod.guard.fired" in declared


def test_shell_resolver_exists_and_exports_the_contract_broker() -> None:
    """The shell resolver exports the contract's broker into the hook env."""
    assert _SHELL_RESOLVER.is_file(), f"missing shell resolver at {_SHELL_RESOLVER}"

    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)

    # Deliberately pre-set a CONFLICTING value, exactly as ~/.claude/settings.json
    # and ~/.omnibase/.env do today. The resolver must win.
    script = f"""
set -u
export KAFKA_BOOTSTRAP_SERVERS="wrong-lane.invalid:1234"
source "{_SHELL_RESOLVER}"
printf '%s' "$KAFKA_BOOTSTRAP_SERVERS"
"""
    proc = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == contract.bootstrap_servers, (
        "the contract must override a conflicting pre-set KAFKA_BOOTSTRAP_SERVERS; "
        f"got {proc.stdout.strip()!r}"
    )


def test_resolver_is_sourced_after_common_sh_in_every_bus_mirror() -> None:
    """AC1: no ``*_bus_mirror.sh`` lets ``.env`` sourcing order pick the lane.

    ``common.sh`` sources ``~/.omnibase/.env`` and ``$PROJECT_ROOT/.env`` under
    ``set -a``. If the contract resolver ran before it, those files would still
    win. The resolver must therefore appear strictly after the ``common.sh``
    source line in every bus-mirror script.
    """
    for name in _BUS_MIRROR_SCRIPTS:
        text = (_SCRIPTS_DIR / name).read_text(encoding="utf-8")
        lines = text.splitlines()
        common_idx = next(
            (
                i
                for i, line in enumerate(lines)
                if "scripts/common.sh" in line and "source" in line
            ),
            None,
        )
        resolver_idx = next(
            (
                i
                for i, line in enumerate(lines)
                if "hook_edge_lane.sh" in line and "source" in line
            ),
            None,
        )
        assert common_idx is not None, f"{name}: no common.sh source line found"
        assert resolver_idx is not None, (
            f"{name}: does not source hook_edge_lane.sh -- the lane is still "
            "decided by .env sourcing order (AC1)"
        )
        assert resolver_idx > common_idx, (
            f"{name}: sources hook_edge_lane.sh at line {resolver_idx + 1} but "
            f"common.sh at line {common_idx + 1}; the contract must be applied "
            "AFTER common.sh loads .env, or .env still wins"
        )


def test_no_bus_mirror_hardcodes_a_broker_endpoint() -> None:
    """A second hardcoded endpoint would re-open the same class of defect."""
    for name in _BUS_MIRROR_SCRIPTS:
        text = (_SCRIPTS_DIR / name).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if line.lstrip().startswith("#"):
                continue
            assert (
                ":9092" not in line and ":19092" not in line and ":39092" not in line
            ), (
                f"{name}:{lineno} hardcodes a broker endpoint; the lane must come "
                "from the contract"
            )


# =============================================================================
# AC2 -- a mismatch is caught by a failing check, not by reading two offsets
# =============================================================================


def test_validator_exists() -> None:
    assert _VALIDATOR.is_file(), f"missing lane gate at {_VALIDATOR}"


def test_validator_passes_on_the_shipped_tree() -> None:
    """The static gate is green on the repo as shipped (it is a merge gate)."""
    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(_REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (
        f"static hook-edge lane gate failed on the shipped tree:\n"
        f"{proc.stdout}\n{proc.stderr}"
    )


def test_validator_fails_when_a_bus_mirror_drops_the_resolver(tmp_path: Path) -> None:
    """AC2 (publisher side): dropping the contract resolution FAILS the gate."""
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    target = (
        fake_root
        / "plugins"
        / "onex"
        / "hooks"
        / "scripts"
        / "post_tool_use_bus_mirror.sh"
    )
    text = target.read_text(encoding="utf-8")
    stripped = "\n".join(
        line for line in text.splitlines() if "hook_edge_lane.sh" not in line
    )
    target.write_text(stripped + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0, (
        "gate passed a bus-mirror script that no longer resolves the lane from "
        "the contract -- this is exactly the silent regression AC2 must catch"
    )
    assert "post_tool_use_bus_mirror.sh" in (proc.stdout + proc.stderr)


def test_validator_fails_when_relay_network_diverges_from_lane(tmp_path: Path) -> None:
    """AC2 (consumer side): a relay pinned to another lane's network FAILS."""
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    contract_path = (
        fake_root / "plugins" / "onex" / "hooks" / "contracts" / "hook_edge_lane.yaml"
    )
    # The networks are DERIVED from the contract's own known_lanes rather than
    # spelled here. A literal would silently stop matching the day the declared
    # lane moves -- the replacement would no-op, the tree would stay valid, and
    # this negative test would pass while proving nothing.
    lib = _load_lib()
    contract = lib.load_contract(contract_path)
    other_lane = next(
        name for name in sorted(contract.known_lanes) if name != contract.lane
    )
    text = contract_path.read_text(encoding="utf-8")
    mutated = text.replace(
        f'required_network: "{contract.known_lanes[contract.lane].network}"',
        f'required_network: "{contract.known_lanes[other_lane].network}"',
    )
    assert mutated != text, (
        "the relay's required_network line was not found, so the mismatch this "
        "test injects was never injected"
    )
    contract_path.write_text(mutated, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0, (
        "gate passed a contract whose relay consumes a different lane than the "
        "publisher writes -- that mismatch is the OMN-17034 defect and must fail "
        "as a check, not as a zero row count"
    )


def test_validator_fails_when_a_governed_topic_leaves_the_registry(
    tmp_path: Path,
) -> None:
    """AC2 (topic side): a governed constant the registry no longer carries FAILS.

    Without this, renaming a topic in the canonical registry would leave the
    lane policy governing nothing at all -- passing green while covering an
    empty set, which is the same un-noticed nothing the ticket exists to
    retire.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    registry = fake_root / "src" / "omniclaude" / "hooks" / "topic_registry.yaml"
    registry.write_text(
        registry.read_text(encoding="utf-8").replace(
            'topic_base_constant: "TOOL_EXECUTED"',
            'topic_base_constant: "TOOL_EXECUTED_RENAMED"',
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0, (
        "gate passed a contract governing a topic constant the canonical "
        "registry no longer defines"
    )
    assert "TOOL_EXECUTED" in (proc.stdout + proc.stderr)


# =============================================================================
# AC3 -- neither settings.json nor .env is the authority
# =============================================================================


def test_surface_disagreement_is_reported_not_obeyed() -> None:
    """A conflicting host surface loses to the contract and is *named*.

    "Either they agree or neither is authority" -- this ships the second
    branch: the contract wins, and the resolver records which surfaces
    disagreed so the disagreement is legible instead of decisive.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)

    # The conflicting value is DERIVED from another declared lane, never spelled
    # as a literal: a literal endpoint here would agree with the contract the
    # day the declared lane moves onto it, and this test would then assert that
    # a disagreement nobody injected was reported.
    other_lane = next(
        name for name in sorted(contract.known_lanes) if name != contract.lane
    )
    conflicting = contract.configured_brokers()[other_lane]
    assert conflicting != contract.bootstrap_servers

    findings = lib.audit_surfaces(
        contract,
        surfaces={
            "~/.omnibase/.env": contract.bootstrap_servers,
            "~/.claude/settings.json": conflicting,
        },
    )
    disagreeing = {f.surface for f in findings if not f.agrees}
    assert disagreeing == {"~/.claude/settings.json"}, (
        f"expected exactly the conflicting surface to be reported, got {disagreeing}"
    )
    # And the resolution itself is unaffected by the disagreement.
    assert lib.resolve_bootstrap_servers(contract) == contract.bootstrap_servers


def test_contract_names_the_non_authoritative_surfaces() -> None:
    """The contract lists the surfaces it demotes, so an audit reads one file."""
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)
    demoted = set(contract.non_authoritative_surfaces)
    for expected in ("~/.omnibase/.env", "~/.claude/settings.json"):
        assert expected in demoted, (
            f"{expected} disagreed in production and must be explicitly demoted "
            "by the contract"
        )


# =============================================================================
# helpers
# =============================================================================


def _copy_gate_tree(dest: Path) -> None:
    """Copy the minimal tree the static gate reads into a scratch root."""
    import shutil

    for rel in (
        Path("plugins/onex/hooks/contracts/hook_edge_lane.yaml"),
        # the canonical topic registry the contract's constants resolve through
        Path("src/omniclaude/hooks/topic_registry.yaml"),
        Path("plugins/onex/hooks/scripts/hook_edge_lane.sh"),
        # OMN-17224: the drainer is the process that actually publishes, so the
        # gate reads it too -- see test_validator_fails_when_drainer_drops_the_lane.
        Path("plugins/onex/hooks/lib/hook_emit_drainer.py"),
        Path("scripts/launchd/ai.omninode.hook-emit-drainer.plist"),
        # OMN-18627: the gate resolves a `topic=TopicBase.X` override against
        # the tree's own enum, and scans the verification directory for
        # emissions, so both have to exist in the scratch copy. Without the
        # emitter the contract's `team.evidence.written` declaration would
        # read as stale policy here and every negative test would carry a
        # spurious second violation.
        Path("src/omniclaude/hooks/topics.py"),
        Path("src/omniclaude/verification/evidence_writer.py"),
        *[Path("plugins/onex/hooks/scripts") / n for n in _BUS_MIRROR_SCRIPTS],
    ):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_REPO_ROOT / rel, target)


# =============================================================================
# the drainer is on the edge too (OMN-17224 follow-on)
# =============================================================================
# OMN-17204 made every *_bus_mirror.sh apply the declared lane. OMN-17224 then
# moved the publish OUT of those scripts and into hook_emit_drainer.py, which
# launchd starts with an environment of exactly {OMNI_HOME, ONEX_STATE_DIR,
# HOME}. The gate's four bus-mirror scripts were, from that moment, the only
# lane-governed files on a path that no longer publishes anything.
#
# Verified on the operator Mac 2026-08-30 under that exact launchd env:
# `publish raised ... 'KAFKA_BOOTSTRAP_SERVERS'`, record stayed queued.


def test_drainer_applies_the_declared_lane() -> None:
    """The publishing process resolves its broker from the contract."""
    drainer = _REPO_ROOT / "plugins/onex/hooks/lib/hook_emit_drainer.py"
    text = drainer.read_text(encoding="utf-8")
    assert "hook_edge_lane" in text, (
        "hook_emit_drainer.py does not resolve the declared lane. It is the "
        "only process on the hook edge that publishes; a lane policy the "
        "publisher ignores governs nothing."
    )


def test_validator_fails_when_drainer_drops_the_lane(tmp_path: Path) -> None:
    """Removing lane resolution from the publisher FAILS the gate."""
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    target = fake_root / "plugins/onex/hooks/lib/hook_emit_drainer.py"
    text = target.read_text(encoding="utf-8")
    stripped = "\n".join(
        line for line in text.splitlines() if "hook_edge_lane" not in line
    )
    target.write_text(stripped + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0, (
        "gate passed a drainer that publishes to whatever the ambient env "
        "happens to say -- the regression this check exists to catch"
    )
    assert "hook_emit_drainer.py" in (proc.stdout + proc.stderr)


def test_validator_fails_when_plist_hardcodes_a_lane(tmp_path: Path) -> None:
    """A broker pinned in the launchd plist is a second answer. FAIL."""
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    # The endpoint to inject is DERIVED from the contract, never spelled here:
    # a literal in this test would be one more place a lane is written down,
    # which is the defect the gate exists to close.
    lib = _load_lib()
    contract = lib.load_contract(
        fake_root / "plugins/onex/hooks/contracts/hook_edge_lane.yaml"
    )
    pinned = contract.bootstrap_servers

    plist = fake_root / "scripts/launchd/ai.omninode.hook-emit-drainer.plist"
    text = plist.read_text(encoding="utf-8")
    text = text.replace(
        "<key>OMNI_HOME</key>",
        "<key>KAFKA_BOOTSTRAP_SERVERS</key>\n"
        f"    <string>{pinned}</string>\n"
        "    <key>OMNI_HOME</key>",
        1,
    )
    plist.write_text(text, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode != 0, (
        "gate passed a launchd plist that pins the drainer's broker -- that is "
        "a second place a lane endpoint is spelled, which is the whole defect"
    )
    assert "hook-emit-drainer.plist" in (proc.stdout + proc.stderr)


def test_gate_workflow_triggers_on_every_input() -> None:
    """Every file the gate READS must also be able to TRIGGER it.

    A path-filtered workflow that does not list one of its own inputs is
    detection, not enforcement: a PR touching only that file skips the gate
    entirely. That is precisely how the publisher ended up off the declared
    lane -- OMN-17204's gate governed four shell scripts, and OMN-17224 moved
    the publish into a fifth file the filter never named.

    OMN-17204 (AC2, enforcement half) answers that concern by DELETION rather
    than by extending the list: the workflow now carries no ``paths:`` filter,
    so every input triggers it -- including inputs nobody has written yet, which
    a maintained list can never cover. A list would also re-open skip-vector 1
    now that ``Hook Edge Lane Gate`` is a REQUIRED context: a PR touching only
    excluded paths would never report it and would sit PENDING forever. This
    test therefore asserts the stronger property; see also
    ``test_gate_workflow_carries_no_path_filter``.
    """
    import yaml

    workflow_path = _REPO_ROOT / ".github/workflows/hook-edge-lane-gate.yml"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    triggers = workflow[True] if True in workflow else workflow["on"]

    for event in ("push", "pull_request"):
        assert event in triggers, f"{workflow_path} lost its `{event}` trigger"
        spec = triggers[event]
        if not isinstance(spec, dict):
            continue
        for key in ("paths", "paths-ignore"):
            assert key not in spec, (
                f"{workflow_path} `{event}` trigger has a `{key}` filter again. "
                "The gate reads the four *_bus_mirror.sh scripts, the contract, "
                "hook_edge_lane.py, hook_emit_drainer.py, the drainer's launchd "
                "plist and the validator; any filter that misses one lets a PR "
                "change it without running the gate."
            )


# ---------------------------------------------------------------------------
# AC2, enforcement half: the gate is a MERGE gate, not an advisory red run.
# ---------------------------------------------------------------------------
# hook-edge-lane-gate.yml's own header asserts "Detection that is not a merge
# gate gets ignored, so this ships as one." When OMN-17204's first PR landed
# that sentence was false: the context was absent from omniclaude `dev`'s
# required_status_checks AND from ci_summary_gate.py's
# EXPECTED_EXTERNAL_CONTEXTS, so a PR that dropped the resolver out of a
# *_bus_mirror.sh would go red on this workflow and still merge. A ticket whose
# whole subject is "a rule nobody owns" cannot ship its own rule as advisory.
# These tests pin the three mechanical facts that make it blocking, in the
# shape OMN-16878 already used for deploy-gate / receipt-honesty /
# contract-validation.

_GATE_CONTEXT = "Hook Edge Lane Gate"
_GATE_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "hook-edge-lane-gate.yml"
_REQUIRED_CHECKS_MANIFEST = _REPO_ROOT / ".github" / "required-checks.yaml"


def _load_gate_workflow() -> dict:
    import yaml

    return yaml.safe_load(_GATE_WORKFLOW.read_text(encoding="utf-8"))


def test_gate_has_a_required_row_in_the_required_checks_manifest() -> None:
    """The manifest is reconciled against live branch protection hourly.

    ``required-check-manifest-reconcile.yml`` fails closed in BOTH directions,
    so a REQUIRED row here and a live context are the same fact stated twice on
    purpose. No row means the context is not required.
    """
    import yaml

    manifest = yaml.safe_load(_REQUIRED_CHECKS_MANIFEST.read_text(encoding="utf-8"))
    rows = {gate["name"]: gate for gate in manifest["gates"]}
    assert _GATE_CONTEXT in rows, (
        f"{_GATE_CONTEXT!r} has no row in .github/required-checks.yaml — the hook-edge "
        "lane gate cannot block a merge, so a PR that drops the resolver merges red."
    )
    row = rows[_GATE_CONTEXT]
    assert row["mode"] == "REQUIRED", f"{_GATE_CONTEXT} row is mode={row['mode']!r}"
    assert row["skip_semantics"] == "never"
    assert "OMN-17204" in row["rationale"]


def test_gate_workflow_carries_no_path_filter() -> None:
    """Skip-vector 1: a REQUIRED context behind a ``paths:`` filter wedges PRs.

    A PR touching only excluded paths never runs the job, so the required
    context never reports and the PR sits PENDING forever. The guard
    (``validate_no_required_check_skip_vectors.py``) rejects this shape; the
    gate is a ~1s static check, so it runs on every PR instead.
    """
    workflow = _load_gate_workflow()
    triggers = workflow[True] if True in workflow else workflow["on"]
    for event, spec in triggers.items():
        if not isinstance(spec, dict):
            continue
        for key in ("paths", "paths-ignore"):
            assert key not in spec, (
                f"hook-edge-lane-gate.yml `{event}` trigger still has a `{key}` filter; "
                "a REQUIRED context behind a path filter is skip-vector 1."
            )


def test_gate_job_fails_closed_when_occ_preflight_does_not_succeed() -> None:
    """Skip-vector 5: ``needs:`` with no ``if:`` lets a red dependency SKIP the job.

    A skipped job SATISFIES branch protection, so requiring the context without
    ``if: always()`` would wire in a silent-pass bypass on the gate itself.
    """
    workflow = _load_gate_workflow()
    job = workflow["jobs"]["hook-edge-lane-gate"]
    assert job.get("if") == "${{ !github.event.pull_request.draft && always() }}", (
        "hook-edge-lane-gate job needs `if: always()` — otherwise a failed "
        "occ-preflight skips it and the skip satisfies branch protection."
    )


def test_gate_context_is_asserted_by_the_ci_summary_umbrella() -> None:
    """CI Summary asserts every expected external context is present AND green.

    Branch protection alone is satisfied by a context that never reports at
    all in some shapes; the umbrella closes that by asserting presence.
    """
    source = (_REPO_ROOT / "scripts" / "ci" / "ci_summary_gate.py").read_text(
        encoding="utf-8"
    )
    assert f'"{_GATE_CONTEXT}"' in source, (
        f"{_GATE_CONTEXT!r} is not in ci_summary_gate.py's EXPECTED_EXTERNAL_CONTEXTS"
    )


def test_every_granted_class_has_a_journal_call_site() -> None:
    """OMN-18471 AC1: a class whose fan-out is granted must be re-homed.

    The journal is the only path that delivers; ``emit_via_daemon`` writes to a
    socket absent since 2026-06-08. A class left on the legacy path alone is
    not dual-homed, it is undelivered -- which is how eight of them went three
    months with no delivery and no surface reporting it.

    The two classes deliberately absent from this list are
    ``session.outcome`` and ``utilization.scoring.requested``. Both fan out to
    an ``onex.cmd.omniintelligence.*`` topic that the hook edge's principal has
    no produce ACL for, and a denied topic does not fail only its own record --
    it stops the drain. Measured on the live path: an ungranted topic in the
    fan-out held the backlog at 503 records and a publish every ~17 minutes;
    the grant dropped it to 1 record inside a minute. So the grant comes
    first and the call site second, never the other way round.
    """
    granted_classes = {
        "session.started",
        "session.ended",
        "tool.executed",
        "prompt.submitted",
        "dod.guard.fired",
        "skill.started",
        "response.stopped",
        "skill.completed",
        "agent.action",
        "routing.feedback",
        "llm.cost.completed",
        "session.outcome",
        "utilization.scoring.requested",
    }
    # Empty since 2026-09-17: the last two classes were granted their
    # onex.cmd.omniintelligence.* fan-out topics and re-homed. The set is kept
    # rather than deleted because it is the mechanism that refuses a journal
    # call site for a class whose fan-out is not fully permitted, and that
    # refusal is the thing worth keeping, not the two names that were in it.
    held_classes: set[str] = set()

    journalled: set[str] = set()
    for path in sorted(_SCRIPTS_DIR.glob("*.sh")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for token in ("emit_to_journal ", "--event-type "):
                if token in stripped:
                    parts = stripped.split('"')
                    if len(parts) >= 2 and "." in parts[1]:
                        journalled.add(parts[1])

    missing = granted_classes - journalled
    assert not missing, (
        f"classes whose fan-out is granted but which have no journal call "
        f"site, so they are emitted and never delivered: {sorted(missing)}"
    )

    wrongly_journalled = held_classes & journalled
    assert not wrongly_journalled, (
        f"these classes fan out to a topic the hook edge has no produce ACL "
        f"for, so a journal call site would stop the drain for every record "
        f"behind them: {sorted(wrongly_journalled)}"
    )


def test_validator_catches_an_undeclared_class_emitted_from_lib(
    tmp_path: Path,
) -> None:
    """OMN-18627 AC2: the gate scans `hooks/lib/*.py`, not only `scripts/*.sh`.

    This is the case that went undetected. `routing.decision` and
    `artifact.captured` had real call sites under `hooks/lib/` and no entry in
    `governed_event_classes`, so nothing derived from the contract could
    provision their broker grants. On 2026-09-17 the first of those denials
    stopped the drain outright -- `drain_once` halts at the first failure to
    preserve ordering -- and held 1,333 spooled records of four AUTHORIZED
    classes behind one ungranted class.

    The new module is written into `hooks/lib/` rather than `scripts/`
    precisely so that a gate which still scanned shell only would pass it.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    lib_dir = fake_root / "plugins" / "onex" / "hooks" / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    # Multi-line call shape on purpose: the real `artifact.captured` emission
    # puts the literal on the line AFTER the open paren, and a line-scoped
    # scan reports that call site as absent -- indistinguishable from a class
    # that is genuinely never emitted.
    (lib_dir / "omn18627_probe_emitter.py").write_text(
        "from emit_client_wrapper import emit_event\n"
        "\n"
        "def emit() -> None:\n"
        "    emit_event(\n"
        '        "omn18627.undeclared.probe",\n'
        "        {},\n"
        "    )\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, (
        "gate passed a class emitted from hooks/lib that the contract does "
        "not declare -- this is the OMN-18627 defect, and a gate that only "
        "scans scripts/*.sh cannot see it"
    )
    assert "omn18627.undeclared.probe" in combined, (
        "the refusal must name the class; a reader has to know WHICH class to "
        f"declare. Got: {combined}"
    )
    assert "omn18627_probe_emitter.py" in combined, (
        "the refusal must name the file and line, not just the class"
    )


def test_validator_has_no_per_file_or_per_class_suppression(tmp_path: Path) -> None:
    """OMN-18627 AC5: the widened scan cannot be silenced by narrowing it.

    A gate that carries an exclusion list is one edit away from the gap it
    exists to close: the cheapest way to make the previous test green is to
    add the offending file to an allowlist, and that is exactly how the
    original `scripts/`-only scope stopped being a deliberate bound and became
    an invisible one. This asserts no such mechanism exists to reach for.
    """
    source = _VALIDATOR.read_text(encoding="utf-8")
    forbidden = (
        "SUPPRESS",
        "IGNORE_CLASSES",
        "EXEMPT",
        "ALLOWLIST",
        "ALLOWED_UNDECLARED",
        "SKIP_CLASSES",
        "noqa: hook-edge",
    )
    present = [token for token in forbidden if token in source]
    assert not present, (
        "the hook-edge lane gate must carry no per-file or per-class "
        f"suppression surface; found {present}. If a scope bound is genuinely "
        "needed it belongs in `scan_surfaces` as a directory the edge does "
        "not emit from, justified in the source."
    )


def test_validator_reports_the_call_site_line_for_a_multi_line_emission(
    tmp_path: Path,
) -> None:
    """OMN-18627: the reported line is the CALL SITE line, and it is exact.

    Two reviewer findings meet here. The line number is now resolved by binary
    search over a per-file index of line starts rather than by counting
    newlines in the prefix of every match, which was quadratic in file length
    times match count. And a multi-line call has two candidate lines -- the one
    carrying `emit_event(` and the one carrying the literal -- so which one is
    reported has to be pinned rather than left to whichever the implementation
    happens to produce. The call-site line is the useful one: it is where a
    reader edits.

    The probe file puts deliberate padding before the call so an off-by-one or
    a prefix-counting regression cannot pass by landing on line 1.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    lib_dir = fake_root / "plugins" / "onex" / "hooks" / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    body = [
        "from emit_client_wrapper import emit_event",  # 1
        "",  # 2
        "# a comment-only line, blanked by the scanner but still a line",  # 3
        "",  # 4
        "def emit() -> None:",  # 5
        "    emit_event(",  # 6  <- the call site
        '        "omn18627.lineno.probe",',  # 7  <- the literal
        "        {},",  # 8
        "    )",  # 9
    ]
    probe = lib_dir / "omn18627_lineno_probe.py"
    probe.write_text("\n".join(body) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, "the undeclared probe class must fail the gate"
    assert f"{probe}:6" in combined, (
        "the refusal must cite the CALL SITE line (6), not the literal's line "
        "(7), not line 1, and not a line shifted by the blanked comment. "
        f"Got: {combined}"
    )


# =============================================================================
# an explicit topic override cannot escape the lane policy (OMN-18627)
# =============================================================================
# The class scan above is blind to `ModelEmitRequest(topic=...)` by
# construction: the call site declares one class and publishes to another
# topic, so a class-keyed gate reads it as clean. `evidence_writer.py` did
# exactly that for `onex.evt.omniclaude.evidence-written.v1` -- a topic no
# contract declared, that was therefore never provisioned on the lab dev-lane
# and carried no WRITE grant. From 2026-09-17T20:43Z its denial sat at the
# head of the emit spool, and because the drain stops at the first failure to
# preserve ordering it held 126 records of four AUTHORIZED classes behind
# eight of its own, taxing every journal publish with a full authorization
# ladder.


def test_evidence_writer_emits_through_the_registered_class() -> None:
    """The evidence writer carries no topic override, and its class is declared.

    Pinned as behaviour rather than left to review: re-adding the override is
    a one-line edit, and the failure it causes is invisible for hours.
    """
    source = (_REPO_ROOT / "src/omniclaude/verification/evidence_writer.py").read_text(
        encoding="utf-8"
    )
    offending = [
        f"{lineno}: {line.strip()}"
        for lineno, line in enumerate(source.splitlines(), 1)
        if not line.strip().startswith("#") and "topic=" in line
    ]
    assert not offending, (
        "evidence_writer.py passes an explicit topic override again. Emit "
        "through the registered class so the destination comes from the one "
        f"registry that owns it. Offending lines: {offending}"
    )

    lib = _load_lib()
    contract = lib.load_contract(
        _REPO_ROOT / "plugins/onex/hooks/contracts/hook_edge_lane.yaml"
    )
    assert "team.evidence.written" in contract.governed_event_classes, (
        "the class the evidence writer emits must be declared in "
        "governed_event_classes, or nothing derived from the contract can "
        "provision its broker grant"
    )


def test_validator_catches_a_topic_override_to_an_ungoverned_topic(
    tmp_path: Path,
) -> None:
    """A `topic=` override to a topic no governed class produces is REFUSED.

    The probe declares a class the contract DOES declare, so the class scan
    reports it clean -- which is the whole point. Only the override check can
    see this, and this is the exact shape that wedged the drainer.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    probe = fake_root / "src" / "omniclaude" / "verification" / "omn18627_probe.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(
        "def emit() -> None:\n"
        "    handle(\n"
        '        event_type="team.evidence.written",\n'
        '        topic="onex.evt.omniclaude.omn18627-ungoverned-probe.v1",\n'
        "    )\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, (
        "gate passed a topic override to a topic no governed class produces. "
        "The class scan cannot see this -- the call site declares a DECLARED "
        "class -- so a gate without the override check reports the edge clean "
        "while the bytes go somewhere no contract names"
    )
    assert "onex.evt.omniclaude.omn18627-ungoverned-probe.v1" in combined, (
        f"the refusal must name the topic a reader has to govern. Got: {combined}"
    )
    assert "omn18627_probe.py" in combined, (
        f"the refusal must name the file and line. Got: {combined}"
    )


def test_validator_accepts_a_topic_override_to_a_governed_topic(
    tmp_path: Path,
) -> None:
    """Positive control: the check refuses UNGOVERNED overrides, not overrides.

    Without this, the previous test is also satisfied by a gate that rejects
    every `topic=` it sees, and the refusal message would be wrong about why.
    The topic is DERIVED from the contract rather than spelled, so this stays
    honest the day the governed set changes.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    lib = _load_lib()
    contract = lib.load_contract(
        fake_root / "plugins/onex/hooks/contracts/hook_edge_lane.yaml"
    )
    governed_topic = sorted(
        lib.resolve_governed_event_types(contract, repo_root=_REPO_ROOT).values()
    )[0]

    probe = fake_root / "src" / "omniclaude" / "verification" / "omn18627_ok_probe.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(
        "def emit() -> None:\n"
        "    handle(\n"
        '        event_type="team.evidence.written",\n'
        f'        topic="{governed_topic}",\n'
        "    )\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    # The scratch tree carries no shell or lib emitters, so the gate legitimately
    # reports the contract's other classes as declared-but-not-emitted and exits
    # non-zero whatever this probe does. Asserting on the exit code would
    # therefore prove nothing either way; the control is that the OVERRIDE check
    # in particular says nothing about this file.
    assert "omn18627_ok_probe.py" not in combined, (
        "gate flagged a topic override to a topic the contract's own governed "
        f"classes produce ({governed_topic!r}). Such an override is redundant, "
        f"not ungovernable, and a check that refuses every override would "
        f"satisfy the negative test above for the wrong reason. Got: {combined}"
    )


def test_phantom_evidence_written_topic_is_gone_from_every_surface() -> None:
    """`onex.evt.omniclaude.evidence-written.v1` is deleted, not deprecated.

    It survived in four places at once -- the `TopicBase` enum, the topic
    allowlist, the plugin event registry, and the one call site -- while the
    canonical daemon registry never carried its class at all. A topic declared
    in three projections and provisioned in none is not a topic; leaving any
    one of them is how the next emitter finds it again.
    """
    phantom = "onex.evt.omniclaude.evidence-written.v1"
    surfaces = (
        Path("src/omniclaude/hooks/topics.py"),
        Path("src/omniclaude/hooks/topic_allowlist.yaml"),
        Path("plugins/onex/lib/event_registry/omniclaude.yaml"),
    )
    offenders = []
    for rel in surfaces:
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        # `team-evidence-written.v1` legitimately CONTAINS the phantom as a
        # substring, so the match is anchored on the producer segment.
        if f".omniclaude.{phantom.split('.omniclaude.')[1]}" in text.replace(
            "team-evidence-written", "TEAMEVIDENCEWRITTEN"
        ):
            offenders.append(str(rel))
    assert not offenders, (
        f"the phantom topic {phantom!r} is still declared in {offenders}. It "
        "is provisioned on no broker and produced by no registered class."
    )


def test_validator_catches_the_historical_build_topic_override_shape(
    tmp_path: Path,
) -> None:
    """The exact shape that wedged the drainer is refused, not just a lookalike.

    The real call site did not spell a topic literal. It read
    `topic=build_topic(TopicBase.EVIDENCE_WRITTEN)`, so a check that only
    understood quoted topics would have passed the very line it exists to
    catch. Both arms are resolved: a member the tree defines is resolved to its
    topic and checked against the governed set, and a member the tree does not
    define is refused for being unresolvable rather than waved through.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    probe = fake_root / "src" / "omniclaude" / "verification" / "omn18627_hist.py"
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(
        "from omniclaude.hooks.topics import TopicBase, build_topic\n"
        "\n"
        "def emit() -> None:\n"
        "    handle(\n"
        '        event_type="team.evidence.written",\n'
        "        topic=build_topic(TopicBase.EVIDENCE_WRITTEN),\n"
        "    )\n",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert "omn18627_hist.py:6" in combined, (
        "the gate did not refuse the historical `build_topic(TopicBase.X)` "
        f"override shape at its call-site line. Got: {combined}"
    )
    assert "EVIDENCE_WRITTEN" in combined, (
        f"the refusal must name the member a reader has to resolve. Got: {combined}"
    )


def test_contract_declares_the_team_task_classes() -> None:
    """OMN-19075: the three team lifecycle classes are declared.

    They were emitted and undeclared from the day the wrapper was written. On
    2026-09-21 a TeamCreate put four ``team.task.assigned`` records on an
    ungranted topic at the journal head, and because ``drain_once`` stops at
    the first failure to preserve ordering, hook capture delivered NOTHING for
    105 minutes while the journal climbed to 4,339 records.

    Declaring all three is deliberate even though only ``assigned`` carries a
    produce grant. The contract header's own rule is that DECLARED IS NOT
    GRANTED: a declaration creates no call site, so it cannot cause a stall
    that the existing emission is not already causing, and an honest contract
    is the precondition for deriving a grant set from it at all.
    """
    lib = _load_lib()
    contract = lib.load_contract(_CONTRACT_PATH)
    declared = set(contract.governed_event_classes)

    team_task = {
        "team.task.assigned",
        "team.task.completed",
        "team.task.progress",
    }
    assert not team_task - declared, (
        f"team lifecycle classes the edge emits that the contract does not "
        f"declare: {sorted(team_task - declared)}"
    )


def test_validator_resolves_a_class_forwarded_through_the_team_event_wrapper(
    tmp_path: Path,
) -> None:
    """OMN-19075: the literal is at the WRAPPER's call site, not the emit call.

    ``post_tool_use_team_observability.sh`` defines ``_emit_team_event``, which
    takes the class as ``$1`` and forwards ``emit_to_journal "$event_type"``.
    A scan keyed on the argument of ``emit_to_journal`` therefore resolves a
    variable NAME and declares nothing, so three real classes were invisible
    to this gate while sitting in a directory it has scanned since OMN-17204.
    Widening the scanned DIRECTORIES under OMN-18627 AC2 did not reach them,
    because the axis that was wrong is the SHAPE of the call site.

    This is the forward direction: an undeclared class reaching the edge
    through the wrapper must be REFUSED. Against the pre-OMN-19075 scanner
    this test fails, because the gate passes such a class in silence -- which
    is precisely how the 105-minute outage of 2026-09-21 became possible.
    """
    fake_root = tmp_path / "repo"
    _copy_gate_tree(fake_root)

    scripts_dir = fake_root / "plugins" / "onex" / "hooks" / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    # The wrapper shape verbatim: the class is a literal one frame UP from the
    # transport call, which is the whole point.
    (scripts_dir / "omn19075_probe_wrapper.sh").write_text(
        "#!/bin/bash\n"
        "_emit_team_event() {\n"
        '    local event_type="$1"\n'
        '    emit_to_journal "$event_type" "$2" ""\n'
        "}\n"
        '( _emit_team_event "omn19075.undeclared.probe" "$PAYLOAD" ) &\n',
        encoding="utf-8",
    )

    proc = subprocess.run(
        [sys.executable, str(_VALIDATOR), "--repo-root", str(fake_root)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode != 0, (
        "gate passed a class the edge emits through a local wrapper and the "
        "contract does not declare -- this is the OMN-19075 defect, and a "
        "scanner that only reads the transport call's own argument cannot "
        "see it"
    )
    assert "omn19075.undeclared.probe" in combined, (
        f"the refusal must name the class a reader has to declare. Got: {combined}"
    )
    assert "omn19075_probe_wrapper.sh" in combined, (
        "the refusal must name the file, not just the class"
    )

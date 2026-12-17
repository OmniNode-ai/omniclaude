# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Tests for the shared-tree git admission gate (OMN-18798).

Written red first against an absent decision core: neither
`shared_tree_git_guard.py` nor `pre_tool_use_shared_tree_git_guard.sh`
existed before this ticket, so every test below fails at import on
`origin/dev` (`git show origin/dev:plugins/onex/hooks/lib/shared_tree_git_guard.py`
returns `fatal: path ... does not exist`).

Every blocking case reproduces a mechanism measured in the shared registry
clone at `$OMNI_HOME` and recorded on the ticket:

* `git reset` -- 20 `reset: moving to origin/main` reflog entries on
  2026-09-18 alone, twice re-orphaning a staged 1,258-row ledger-roll
  archive and twice dropping a peer lane's unpushed commit;
* `git clean` -- the verb that would have destroyed that archive outright
  during the 2h22m it existed only as an untracked file;
* `git checkout -b` / `git switch` -- the STRANDING half: a feature branch
  in the shared clone makes `commit_lock.py` refuse every other lane's
  ledger commit with exit 78 for as long as it is checked out.

There is deliberately no case admitting a refused verb in the registry clone
via some spelling of consent: each one has a sanctioned alternative that
reaches the same outcome without touching state a peer lane owns.

Positive controls are carried throughout (Operating Rule 16). A refusal test
proves nothing on its own if the guard refuses everything, so each refused
shape is paired with an allowed one, and `test_no_op_policy_admits_every_
refused_shape` re-runs the whole refusal set against a policy declaring a
verb nobody types -- the pre-change behaviour -- and asserts every one is
then admitted.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from omnibase_core.validators.no_unguarded_git_subprocess import (
    scrub_git_location_env,
)

from tests.hooks._bash_guard_registration import is_live_on_bash_matcher

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOKS_DIR = REPO_ROOT / "plugins" / "onex" / "hooks"
LIB_DIR = HOOKS_DIR / "lib"
HOOK_SCRIPT = HOOKS_DIR / "scripts" / "pre_tool_use_shared_tree_git_guard.sh"
POLICY_PATH = (
    REPO_ROOT / "src/omniclaude/nodes/node_git_effect/git_admission_policy.json"
)
NAMESAKE_SCRIPT = "pre_tool_use_scope_gate.sh"

sys.path.insert(0, str(LIB_DIR))

from omniclaude.nodes.node_git_effect.handlers.handler_git_admission import (  # noqa: E402
    GATE_BIT_NAME,
    TICKET,
    Policy,
    PolicyError,
    _joined_segments,
    _parse_git,
    _peel_grouping,
    _segments,
    evaluate_bash_command,
    load_policy,
    resolve_registry_root,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _git(*args: str) -> None:
    subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        env=scrub_git_location_env(os.environ),
    )


def _init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", "-b", "main", str(repo))
    _git("-C", str(repo), "config", "user.email", "t@example.com")
    _git("-C", str(repo), "config", "user.name", "t")
    _git("-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init")


#: Lane identity the surrounding process may carry. Every test below asserts on
#: the guard's decision outside a lane unless it sets a lane itself, so none of
#: these may leak in from the lane that runs the suite (OMN-23127: a lane
#: committing to this repository ran hook-preflight, which runs this file, and
#: the lane's own fetch and ONEX_LANE guards refused the commands under test).
_AMBIENT_LANE_ENV: tuple[str, ...] = (
    "ONEX_LANE",
    "ONEX_LANE_ID",
    "ONEX_LANE_GUARD",
    "ONEX_LANE_GUARD_DEADLINE",
    "ONEX_LANE_HOST",
    "ONEX_REMOTE_LANE",
    "ONEX_REMOTE_LANE_HOST",
    "ONEX_PARENT_LANE",
    "ONEX_WORKTREES_ROOT",
)


@pytest.fixture(autouse=True)
def _isolate_ambient_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*load_policy(POLICY_PATH).fetch_lane_envs, *_AMBIENT_LANE_ENV):
        monkeypatch.delenv(name, raising=False)


def _is_lane_path(path: Path) -> bool:
    """Whether the guard's lane-path arm would read `path` as a lane workdir."""
    markers = load_policy(POLICY_PATH).fetch_lane_path_markers
    return any(
        marker in str(candidate).rstrip("/") + "/"
        for candidate in (path, path.resolve())
        for marker in markers
    )


@pytest.fixture
def tmp_path() -> Iterator[Path]:
    """A scratch directory that is never under a lane workdir.

    pytest's own `tmp_path` follows the temp root of the process, and a lane
    runs with that root under its `lab-run/runs` workdir. The guard reads such
    a cwd as a lane (OMN-20495 fetch arm, OMN-18645 publishing arm) whatever
    the environment says, so every sanctioned-command test refused. The
    directory comes from the first system temp root that is not a lane path;
    when none is, the test fails: it never runs against a lane path.
    """
    for root in dict.fromkeys((tempfile.gettempdir(), "/tmp", "/var/tmp")):
        if Path(root).is_dir() and not _is_lane_path(Path(root)):
            break
    else:
        pytest.fail("no system temp root outside a lane workdir")
    path = Path(tempfile.mkdtemp(prefix="shared-tree-git-guard-", dir=root)).resolve()
    assert not _is_lane_path(path), path
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_scratch_is_hermetic_whatever_lane_runs_the_suite(
    tmp_path: Path, registry: Path, policy: Policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixtures above hold when the surrounding process is a lane."""
    assert not _is_lane_path(tmp_path)
    for name in _AMBIENT_LANE_ENV:
        assert name not in os.environ, name
    allowed = evaluate_bash_command(
        "git fetch origin", policy, cwd=registry, registry_root=registry
    )
    assert not allowed.blocked, allowed.reason
    # Positive control: the isolation removes ambient state, not the guard. A
    # lane set inside the test refuses the same command.
    monkeypatch.setenv("ONEX_LANE", "some-lane")
    refused = evaluate_bash_command(
        "git fetch origin", policy, cwd=registry, registry_root=registry
    )
    assert refused.blocked


def test_a_subagent_is_a_lane_for_the_fetch_arm_and_its_advice(
    registry: Path, policy: Policy
) -> None:
    """OMN-20495: a payload with a non-empty agent_id is a lane; null is not."""
    sub = evaluate_bash_command(
        "git fetch origin",
        policy,
        cwd=registry,
        registry_root=registry,
        agent_id="agent-abc",
    )
    assert sub.blocked
    assert "OMN-20495" in sub.reason
    main = evaluate_bash_command(
        "git fetch origin",
        policy,
        cwd=registry,
        registry_root=registry,
        agent_id=None,
    )
    assert not main.blocked, main.reason
    # The shared-clone refusal's advice for a subagent is the lane variant.
    advice = evaluate_bash_command(
        "git reset --hard origin/dev",
        policy,
        cwd=registry,
        registry_root=registry,
        agent_id="agent-abc",
    )
    assert advice.blocked
    assert "neither is `git fetch`" not in advice.reason
    assert "canonical_clone_sync.py refresh" in advice.reason


@pytest.fixture
def policy() -> Policy:
    return load_policy(POLICY_PATH)


@pytest.fixture
def registry(tmp_path: Path, policy: Policy) -> Path:
    """A stand-in for the shared registry clone at `$OMNI_HOME`.

    Carries both declared markers so the marker fallback can be exercised
    without an env var, and is a real git clone so `.git` is a directory.

    The markers are COMMITTED, not just written: they are tracked files in
    the real registry clone, so a worktree of this fixture must carry them too --
    which is the whole point of `test_marker_fallback_does_not_gate_a_
    registry_worktree`, whose premise would be vacuous otherwise.
    """
    root = tmp_path / "registry_clone"
    _init(root)
    for marker in policy.registry_root_markers:
        target = root / marker
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture\n")
    _git("-C", str(root), "add", "-A")
    _git("-C", str(root), "commit", "-q", "-m", "markers")
    return root


@pytest.fixture
def code_clone(registry: Path) -> Path:
    """A code-repo canonical clone under the registry root.

    Its git root is `$OMNI_HOME/<repo>`, not `$OMNI_HOME`, so it is out of
    scope -- it already has the OMN-7018/OMN-14330 worktree guard.
    """
    clone = registry / "omniclaude"
    _init(clone)
    return clone


@pytest.fixture
def registry_worktree(registry: Path) -> Path:
    """A WORKTREE of the registry clone -- the sanctioned remedy.

    It carries the same two marker files, which is exactly why the marker
    fallback also requires a `.git` DIRECTORY. Refusing here would refuse
    the thing the refusal message recommends.
    """
    worktree = registry / "omni_worktrees" / "OMN-1" / "registry_clone"
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git("-C", str(registry), "worktree", "add", str(worktree), "-b", "lane-branch")
    return worktree


# ---------------------------------------------------------------------------
# Policy loading
# ---------------------------------------------------------------------------


def test_policy_loads_and_declares_expected_vocabulary(policy: Policy) -> None:
    assert policy.ticket == "OMN-18798"
    assert policy.rule == "Operating Rule 19"
    for verb in (
        "reset",
        "checkout",
        "switch",
        "clean",
        "rebase",
        "branch",
        "merge",
        "push",
    ):
        assert verb in policy.refused_subcommands
    assert "--ff-only" in policy.merge_allowed_flags
    # OMN-18798 follow-up. `push` joins the refused set for its FORCE shapes
    # only, so it is conditional like checkout/branch/merge, never
    # unconditional -- an ordinary push is how work leaves this clone.
    assert "--force" in policy.push_force_flags
    assert "--force-with-lease" in policy.push_force_flags
    assert "-f" in policy.push_force_flags
    # The append-only coordination surface a path-scoped checkout may not
    # name. Declared as repo-relative paths, resolved against the git root.
    assert "docs/tracking/ROLLING_WORK_LEDGER.md" in policy.protected_path_operands
    # The ledger publish loop's merge, allowed on `main` only.
    assert "origin/main" in policy.merge_allowed_targets
    assert "--no-edit" in policy.merge_target_allowed_flags
    assert "main" in policy.merge_allowed_on_branches
    assert "--list" in policy.branch_read_flags
    # OMN-18974: branches no lane force-pushes, wherever it is standing.
    assert "dev" in policy.protected_push_refs
    assert "main" in policy.protected_push_refs
    assert "cd" in policy.directory_changing_programs
    # checkout and branch are the two with a sanctioned shape, so they are
    # the two that must NOT be unconditional.
    assert policy.unconditional_subcommands == frozenset(
        {"reset", "switch", "clean", "rebase"}
    )
    assert policy.unconditional_subcommands <= policy.refused_subcommands


def test_refusal_routes_commits_to_packaged_lock(
    registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        "git reset --hard", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "onex-commit-lock" in decision.reason
    assert "scripts/commit_lock.py" not in decision.reason


def test_missing_policy_file_raises(tmp_path: Path) -> None:
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "does-not-exist.json")


def test_malformed_policy_json_raises(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not valid json")
    with pytest.raises(PolicyError):
        load_policy(bad)


def test_unconditional_must_be_a_subset_of_refused(tmp_path: Path) -> None:
    raw = json.loads(POLICY_PATH.read_text())
    raw["unconditional_subcommands"] = ["reset", "not-a-refused-verb"]
    bad = tmp_path / "inconsistent.json"
    bad.write_text(json.dumps(raw))
    with pytest.raises(PolicyError):
        load_policy(bad)


# ---------------------------------------------------------------------------
# REFUSED in the registry clone
# ---------------------------------------------------------------------------


REFUSED_IN_REGISTRY = [
    "git reset",
    "git reset --hard origin/main",
    "git reset --soft HEAD~1",
    "git reset origin/main",
    "git checkout origin/main",
    "git checkout main",
    "git checkout -b lane/some-branch",
    "git checkout -B lane/some-branch",
    "git switch main",
    "git switch -c lane/some-branch",
    "git switch --detach HEAD",
    "git clean -fd",
    "git clean -n",
    "git clean -fdx docs/",
    "git rebase origin/main",
    "git rebase --continue",
    "git rebase -i HEAD~3",
    # A merge that is not --ff-only and is not the sanctioned publish-loop
    # shape runs an unbounded content merge on the shared tree.
    "git merge",
    "git merge --no-ff origin/main",
    "git merge -X theirs origin/main",
    "git merge --squash origin/main",
    "git merge origin/dev",
    "git merge some-local-branch",
    "git merge origin/main origin/dev",
    # Branch CREATION in the shared clone: strands every peer lane's ledger
    # commit for as long as the clone sits off `main`.
    "git branch lane/new-branch",
    "git branch lane/new-branch origin/main",
]

#: OMN-18798 FOLLOW-UP shapes. The merged guard admitted every one of these
#: -- measured live against the real shared clone before this change, with a
#: worktree positive control -- and each is named in the ticket's brief.
#:
#: A force-push is the one verb here that destroys rows which are ALREADY
#: SAFE. Every other refused verb costs the tree's uncommitted state; this
#: one rewrites the published history on the remote, which is where the
#: ledger's committed rows are the only surviving copy after a roll. The
#: guard exists because that copy has been the last one before.
FORCE_PUSH_REFUSED = [
    "git push --force",
    "git push --force origin main",
    "git push -f origin main",
    "git push --force-with-lease origin main",
    "git push --force-with-lease=main:abc123 origin main",
    "git push --force-if-includes origin main",
    "git push origin main --force",
    # A bundled short cluster git accepts and an exact match would admit.
    "git push -fu origin lane-branch",
]

#: A path-scoped checkout is the Operating Rule 17 restore recipe and stays
#: allowed -- EXCEPT on the append-only ledger itself. Rule 17's own text
#: warns that the restore returns the file to HEAD rather than to what was
#: in the working tree, and on this one path that silently discards every
#: row appended since the last commit. It is the verb the 14:46-14:55Z
#: incident used, and the two spellings below were asserted ALLOWED by this
#: suite until this change; the reversal is deliberate.
PROTECTED_PATH_CHECKOUT_REFUSED = [
    "git checkout -- docs/tracking/ROLLING_WORK_LEDGER.md",
    "git checkout origin/main -- docs/tracking/ROLLING_WORK_LEDGER.md",
    "git checkout HEAD -- docs/tracking/ROLLING_WORK_LEDGER.md",
    "git checkout HEAD -- ./docs/tracking/ROLLING_WORK_LEDGER.md",
    # Mixed with an innocent path: the protected one still decides.
    "git checkout HEAD -- docs/a.md docs/tracking/ROLLING_WORK_LEDGER.md",
    # The archive directory a roll writes into, same surface.
    "git checkout HEAD -- docs/tracking/archive/2026-09-18.md",
]

#: The four command shapes of the 2026-09-19 14:43-14:55Z incident, read
#: verbatim off the shared clone's own reflog, plus the merge that produced
#: the lossy resolution. Kept as a named list rather than folded into the
#: set above so a reader can see that the measured window is covered shape
#: by shape, and so removing the coverage removes a named test.
#:
#:   14:46:09Z  reset: moving to 637e93c5a8
#:   14:47:25Z  reset: moving to 637e93c5a8   (the same reset, again)
#:   14:52:55Z  checkout: moving from main to lane/ledger-rows-1435-fix
#:   14:52:55Z  merge origin/main: Merge made by the 'ort' strategy
#:   14:55:04Z  checkout: moving from lane/ledger-rows-1435-fix to main
#:
#: Measured effects: a peer lane's ledger commit was dropped from local
#: `main` by the reset and survived only because the rows were still in the
#: working tree; while the clone sat on the branch, commit_lock.py refused
#: every other lane with exit 78 (STRANDED-CLONE at 14:53:23Z); and rows
#: appended between 14:48Z and 14:53Z did not survive the round trip.
#: NOTE on the merge shape. `git merge origin/main` is NOT in this list any
#: more, and its absence is the point: on `main` that command is the
#: SANCTIONED publish loop (see PUBLISH_LOOP_MERGE_ALLOWED). What made the
#: 14:52:55Z merge lossy was the branch it ran ON -- a feature branch
#: checked out in the shared clone, reached by the `checkout -b` this list
#: still carries. The guard refuses the precondition, not the merge; the
#: off-main case is covered by
#: test_refuses_the_publish_loop_merge_when_the_clone_is_off_main.
INCIDENT_2026_09_19_SHAPES = [
    "git reset --hard 637e93c5a87d3314d0784d4321a90dbcddc4efc3",
    "git reset 637e93c5a8",
    "git checkout -b lane/ledger-rows-1435-fix",
    "git checkout main",
]


@pytest.mark.parametrize("command", REFUSED_IN_REGISTRY)
def test_refuses_destructive_verb_in_registry_clone(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command
    assert TICKET in decision.reason
    assert "Operating Rule 19" in decision.reason
    assert "omni_worktrees" in decision.reason
    assert "--ff-only" in decision.reason
    assert GATE_BIT_NAME in decision.reason


@pytest.mark.parametrize("command", INCIDENT_2026_09_19_SHAPES)
def test_refuses_every_shape_of_the_2026_09_19_incident(
    command: str, registry: Path, policy: Policy
) -> None:
    """Each command shape the shared clone's reflog recorded that window.

    This is the falsifier for the ticket's own motivating incident: if any
    of these five is admitted, the guard would not have stopped the loss it
    is being landed for.
    """
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command
    assert TICKET in decision.reason


#: OMN-18974. THE DEFECT, reproduced before anything was changed.
#:
#: A lane following Operating Rule 9 works in a worktree, but the harness
#: resets a Bash call's working directory between calls, so the PAYLOAD cwd
#: is the registry root and the lane writes a `cd <worktree> &&` prefix.
#: The guard read the payload cwd, refused, named the shared clone, and
#: advised the lane to move to the worktree it was already standing in.
#:
#: Measured against the merged guard on the real reported worktree
#: (`omni_worktrees/OMN-18955/omnibase_infra`), payload cwd at the registry
#: root: the `cd` form exited 2 on merge, rebase and force-push, while
#: `git -C <worktree>` exited 0 on all three, and a literal worktree cwd
#: exited 0 on all three AND on reset. So the ticket's stated cause -- that
#: the guard resolves a worktree back through its `.git` file -- is FALSE,
#: and so is its claim that the `-C` form was refused. The bug is the
#: unread `cd` prefix and nothing else.
CD_PREFIX_INTO_WORKTREE_ALLOWED = [
    "cd {worktree} && git merge origin/dev",
    "cd {worktree} && git rebase origin/dev",
    "cd {worktree} && git push --force-with-lease origin HEAD:lane/my-branch",
    "cd {worktree} && git reset --hard origin/dev",
    "cd {worktree} && git clean -fd",
    "cd {worktree} && git checkout -b lane/another",
    # A chain: the last cd wins.
    "cd {registry} && cd {worktree} && git rebase origin/dev",
    # Separator-agnostic: a semicolon sequences the same way.
    "cd {worktree}; git rebase origin/dev",
]


@pytest.mark.parametrize("command", CD_PREFIX_INTO_WORKTREE_ALLOWED)
def test_cd_prefix_moves_the_effective_directory_into_a_worktree(
    command: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """AC-1: a lane in its own worktree can merge, rebase and force-push."""
    decision = evaluate_bash_command(
        command.format(worktree=registry_worktree, registry=registry),
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not decision.blocked, (command, decision.reason)


#: The same prefix pointing the other way. Allowed BEFORE this change --
#: the guard read the worktree cwd and never saw the prefix -- so reading
#: it closes a hole as well as opening the worktree path.
CD_PREFIX_INTO_REGISTRY_REFUSED = [
    "cd {registry} && git reset --hard origin/main",
    "cd {registry} && git clean -fd",
    "cd {registry} && git rebase origin/main",
    "cd {registry} && git checkout -b lane/x",
    "cd {worktree} && cd {registry} && git reset --hard origin/main",
]


@pytest.mark.parametrize("command", CD_PREFIX_INTO_REGISTRY_REFUSED)
def test_cd_prefix_into_the_registry_is_refused_from_a_worktree_cwd(
    command: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """AC-3: reading the prefix must not weaken the shared tree."""
    decision = evaluate_bash_command(
        command.format(worktree=registry_worktree, registry=registry),
        policy,
        cwd=registry_worktree,
        registry_root=registry,
    )
    assert decision.blocked, command


def test_unresolvable_cd_target_refuses_a_shared_tree_mutation(
    registry: Path, code_clone: Path, policy: Policy
) -> None:
    """An unknown directory could be the registry, wherever the shell starts."""
    blocked = evaluate_bash_command(
        'cd "$WT" && git reset --hard origin/main',
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert blocked.blocked

    allowed = evaluate_bash_command(
        'cd "$WT" && git reset --hard origin/dev',
        policy,
        cwd=code_clone,
        registry_root=registry,
    )
    assert allowed.blocked, allowed.reason


#: OMN-19229 AC4. `cd "$WT"` and `git -C "$WT"` are expanded from the hook's
#: environment by the shared helper, so a lane that keeps its worktree path
#: in a variable is judged where the shell will actually run git.
def test_cd_to_a_variable_naming_a_worktree_is_followed(
    registry: Path,
    registry_worktree: Path,
    policy: Policy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMN19229_WT", str(registry_worktree))
    for command in (
        'cd "$OMN19229_WT" && git reset --hard origin/dev',
        'cd "${OMN19229_WT}" && git rebase origin/dev',
        'git -C "$OMN19229_WT" reset --hard origin/dev',
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert not decision.blocked, (command, decision.reason)


def test_cd_to_a_variable_naming_the_registry_is_refused(
    registry: Path,
    registry_worktree: Path,
    policy: Policy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same expansion closes a hole: before it, an unread `cd "$R"` left
    the effective directory at the worktree and the reset passed."""
    monkeypatch.setenv("OMN19229_R", str(registry))
    for command in (
        'cd "$OMN19229_R" && git reset --hard origin/main',
        'git -C "$OMN19229_R" reset --hard origin/main',
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry_worktree, registry_root=registry
        )
        assert decision.blocked, command


def test_unset_variable_target_is_still_refused_in_the_registry(
    registry: Path, policy: Policy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMN19229_UNSET", raising=False)
    for command in (
        'cd "$OMN19229_UNSET" && git reset --hard origin/main',
        'git -C "$OMN19229_UNSET" reset --hard origin/main',
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert decision.blocked, command


#: The review of the first AC4 revision: a variable the hook inherits is not
#: the variable the command sees when the command changes it. Each of these
#: was refused before AC4, was let through by that revision, and must stay
#: refused.
STALE_VARIABLE_STILL_REFUSED = [
    # $PWD is the hook's directory, not the one after the `cd`.
    'cd {registry} && git -C "$PWD" reset --hard origin/main',
    'cd {registry} && cd "$OLDPWD" && cd {registry} && git reset --hard origin/main',
    # The command assigns WT; the environment's WT is stale.
    'OMN19229_WT={registry}; cd "$OMN19229_WT" && git reset --hard origin/main',
    'export OMN19229_WT={registry}; git -C "$OMN19229_WT" reset --hard origin/main',
    'read OMN19229_WT; cd "$OMN19229_WT" && git reset --hard origin/main',
    # A glob is taken literally, as it always was.
    "cd {registry}/sub* && git reset --hard origin/main",
]


@pytest.mark.parametrize("command", STALE_VARIABLE_STILL_REFUSED)
def test_a_variable_the_command_changes_is_not_read_from_the_environment(
    command: str,
    registry: Path,
    registry_worktree: Path,
    policy: Policy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMN19229_WT", str(registry_worktree))
    monkeypatch.setenv("PWD", str(registry_worktree))
    monkeypatch.setenv("OLDPWD", str(registry_worktree))
    decision = evaluate_bash_command(
        command.format(registry=registry),
        policy,
        cwd=registry
        if command.startswith(("OMN19229", "export", "read"))
        else registry_worktree,
        registry_root=registry,
    )
    assert decision.blocked, command


def test_bare_cd_does_not_silently_target_the_registry(
    registry: Path, policy: Policy
) -> None:
    """A bare cd with no operand goes HOME, which is not the registry."""
    decision = evaluate_bash_command(
        "cd && git reset --hard origin/main",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not decision.blocked, decision.reason


def test_a_refusal_never_fires_inside_a_worktree(
    registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """AC-4: the advice and the refusal must stop contradicting each other.

    The refusal text tells a lane to move to a worktree. If any refusal can
    fire while the effective directory IS a worktree, that advice is a
    loop. Rather than special-casing the wording, this asserts the
    situation cannot arise: every shape refused in the shared tree passes
    there, reached both ways.
    """
    for command in REFUSED_IN_REGISTRY:
        decision = evaluate_bash_command(
            command, policy, cwd=registry_worktree, registry_root=registry
        )
        assert not decision.blocked, (command, decision.reason)
        prefixed = evaluate_bash_command(
            f"cd {registry_worktree} && {command}",
            policy,
            cwd=registry,
            registry_root=registry,
        )
        assert not prefixed.blocked, (command, prefixed.reason)


def test_the_one_refusal_that_reaches_a_worktree_gives_usable_advice(
    registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """AC-4, stated honestly rather than as a blanket.

    Two classes of refusal are meant to reach a worktree: a force push to a
    shared branch, and (OMN-18874) a path restore over uncommitted work,
    which tests/hooks/test_dirty_path_restore_guard.py holds to the same
    wording rule. Neither message may reuse the shared-clone wording, which
    calls the directory the registry clone and tells the reader to go to a
    worktree they are already in.
    """
    decision = evaluate_bash_command(
        "git push --force origin main",
        policy,
        cwd=registry_worktree,
        registry_root=registry,
    )
    assert decision.blocked
    assert "shared registry clone" not in decision.reason
    # The advice itself, not the path: the fixture worktree lives under a
    # directory of that name, so matching the bare word would be vacuous.
    assert "worktree add" not in decision.reason
    assert "instead of the shared clone" not in decision.reason
    assert str(registry_worktree) in decision.reason
    # It has to say what the reader CAN do.
    assert "your own feature branch" in decision.reason.lower()


#: OMN-18974 arm two. A force push to `dev` or `main` is refused ANYWHERE
#: under the registry root, worktrees included -- those two branches are
#: shared by every lane and by CI, and rewriting either is not a per-lane
#: decision however private the tree it is typed in. Measured ALLOWED
#: before this change from the reported worktree.
PROTECTED_FORCE_PUSH_REFUSED = [
    "git push --force origin dev",
    "git push --force origin main",
    "git push --force-with-lease origin HEAD:dev",
    "git push --force-with-lease origin HEAD:main",
    "git push --force origin refs/heads/main",
    "git push --force origin +dev",
    "git push -f origin lane/mine:dev",
]


@pytest.mark.parametrize("command", PROTECTED_FORCE_PUSH_REFUSED)
def test_force_push_to_a_protected_branch_is_refused_in_a_worktree(
    command: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry_worktree, registry_root=registry
    )
    assert decision.blocked, command
    assert TICKET in decision.reason


@pytest.mark.parametrize("command", PROTECTED_FORCE_PUSH_REFUSED)
def test_force_push_to_a_protected_branch_is_refused_via_a_cd_prefix(
    command: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        f"cd {registry_worktree} && {command}",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert decision.blocked, command


#: OMN-24734. The detached push every lane brief gives (the "Push waits for its
#: hooks" clause of the standing rules block, OMN-24639): python3 starts a new
#: session, bash runs the script, perl bounds the push and execs git. The script
#: is ONE quoted argument, so a guard that reads only the words of a simple
#: command never saw the `git push` inside it: the plain command was refused and
#: this launch with the same arguments was admitted (measured on omniclaude dev
#: ac7889091, 2026-11-16).
WRAPPED_PUSH_LAUNCH = (
    "rm -f /tmp/lane/push.pid /tmp/lane/push.done; "
    'python3 -c \'import subprocess,sys;subprocess.Popen(["bash","-c",sys.argv[1]],'
    "start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
    "stderr=subprocess.DEVNULL)' "
    '\'echo $$ > /tmp/lane/push.pid; perl -e "alarm 2400; exec @ARGV" git push {args}'
    " > /tmp/lane/push.log 2>&1; r=$?; echo $r > /tmp/lane/push.done; test $r -ne 142 || kill -- -$$'"
)

#: The other wrappers a push is run under: a shell, a bound, both.
WRAPPED_FORM = [
    WRAPPED_PUSH_LAUNCH,
    "bash -c 'git push {args}'",
    "sh -c 'echo go; git push {args} > /tmp/lane/push.log 2>&1'",
    "timeout 300 git push {args}",
    'perl -e "alarm 2400; exec @ARGV" git push {args}',
    "bash -c \"bash -c 'git push {args}'\"",
]


@pytest.mark.parametrize("form", WRAPPED_FORM)
@pytest.mark.parametrize(
    "args", ["--force origin main", "--force origin dev", "-f origin HEAD:main"]
)
def test_wrapped_force_push_to_a_protected_branch_is_refused(
    form: str, args: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        form.format(args=args), policy, cwd=registry_worktree, registry_root=registry
    )
    assert decision.blocked, form.format(args=args)
    assert TICKET in decision.reason


@pytest.mark.parametrize("form", WRAPPED_FORM)
@pytest.mark.parametrize(
    "args",
    [
        "origin HEAD:lane/my-branch",
        "--force-with-lease origin HEAD:lane/my-branch",
        "origin lane-branch",
    ],
)
def test_wrapped_force_push_of_a_lane_branch_stays_allowed(
    form: str, args: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """Positive control: the wrapper is read, not refused wholesale."""
    decision = evaluate_bash_command(
        form.format(args=args), policy, cwd=registry_worktree, registry_root=registry
    )
    assert not decision.blocked, (form.format(args=args), decision.reason)


def test_wrapped_force_push_matches_the_plain_command_verdict(
    registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """The plain command and the clause's launch with its arguments agree."""
    for args in ("--force origin main", "--force origin dev"):
        plain = evaluate_bash_command(
            f"git push {args}", policy, cwd=registry_worktree, registry_root=registry
        )
        wrapped = evaluate_bash_command(
            WRAPPED_PUSH_LAUNCH.format(args=args),
            policy,
            cwd=registry_worktree,
            registry_root=registry,
        )
        assert plain.blocked and wrapped.blocked, args


def test_force_push_to_a_lane_branch_stays_allowed_in_a_worktree(
    registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """The whole point of the fix: a lane owns its own branch."""
    for command in (
        "git push --force origin HEAD:lane/my-branch",
        "git push --force-with-lease origin HEAD:lane/my-branch",
        "git push --force-with-lease origin lane-branch",
        "git push --force origin refs/heads/lane/my-branch",
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry_worktree, registry_root=registry
        )
        assert not decision.blocked, (command, decision.reason)


def test_bare_force_push_reads_the_checked_out_branch(
    registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """A force push with no refspec pushes the current branch.

    The fixture worktree is on `lane-branch`, so it is allowed; the
    registry is on a protected branch, so it is refused. Without reading
    HEAD the no-refspec form would be a hole in the protected-branch arm.
    """
    allowed = evaluate_bash_command(
        "git push --force", policy, cwd=registry_worktree, registry_root=registry
    )
    assert not allowed.blocked, allowed.reason
    blocked = evaluate_bash_command(
        "git push --force", policy, cwd=registry, registry_root=registry
    )
    assert blocked.blocked


def test_protected_force_push_does_not_reach_outside_the_registry_root(
    tmp_path: Path, registry: Path, policy: Policy
) -> None:
    """Scope: an unrelated clone elsewhere on disk is nobody's business."""
    outside = tmp_path / "unrelated"
    _init(outside)
    decision = evaluate_bash_command(
        "git push --force origin main", policy, cwd=outside, registry_root=registry
    )
    assert not decision.blocked, decision.reason


@pytest.mark.parametrize("command", FORCE_PUSH_REFUSED)
def test_refuses_a_force_push_from_the_registry_clone(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command
    assert TICKET in decision.reason
    assert "Operating Rule 19" in decision.reason
    assert GATE_BIT_NAME in decision.reason


@pytest.mark.parametrize("command", PROTECTED_PATH_CHECKOUT_REFUSED)
def test_refuses_a_path_scoped_checkout_of_the_protected_ledger(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command
    assert TICKET in decision.reason


def test_protected_path_is_resolved_against_the_git_root_not_the_cwd(
    registry: Path, policy: Policy
) -> None:
    """A checkout run from a SUBDIRECTORY still names the same file.

    The operand is relative to the caller's cwd, the protected path is
    declared relative to the repo root, and conflating the two is how a
    guard refuses from the root and admits from one level down.
    """
    subdir = registry / "docs" / "tracking"
    subdir.mkdir(parents=True, exist_ok=True)
    decision = evaluate_bash_command(
        "git checkout HEAD -- ROLLING_WORK_LEDGER.md",
        policy,
        cwd=subdir,
        registry_root=registry,
    )
    assert decision.blocked, decision.reason

    # Positive control: the same relative operand from the root names a
    # DIFFERENT, unprotected file and is allowed.
    allowed = evaluate_bash_command(
        "git checkout HEAD -- ROLLING_WORK_LEDGER.md",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not allowed.blocked, allowed.reason


def test_protected_path_checkout_is_allowed_in_a_worktree(
    registry_worktree: Path, policy: Policy, registry: Path
) -> None:
    """Scope holds for the new arm too: a worktree is never the shared tree.

    Without this, the protected-path arm would be the one rule in this guard
    that fires outside the clone it is scoped to.
    """
    decision = evaluate_bash_command(
        "git checkout HEAD -- docs/tracking/ROLLING_WORK_LEDGER.md",
        policy,
        cwd=registry_worktree,
        registry_root=registry,
    )
    assert not decision.blocked, decision.reason


def test_force_push_is_allowed_in_a_worktree(
    registry_worktree: Path, policy: Policy, registry: Path
) -> None:
    decision = evaluate_bash_command(
        "git push --force origin lane-branch",
        policy,
        cwd=registry_worktree,
        registry_root=registry,
    )
    assert not decision.blocked, decision.reason


def test_force_push_refusal_names_the_sanctioned_sync_loop(
    registry: Path, policy: Policy
) -> None:
    """The refusal has to say what to do instead, not only what is refused.

    Text drafted through the governed delegation path, receipt
    9f38bfae-9648-496f-ada1-7b571ed6699e.
    """
    decision = evaluate_bash_command(
        "git push --force origin main", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    for fragment in ("commit_lock", "--ff-only", "pull request", "squash"):
        assert fragment in decision.reason, fragment


#: The ledger publish loop, ruled by the operator on 2026-09-19 after the
#: `--ff-only` step lost the race against concurrent appends EIGHT cycles
#: running: commit_lock rows, `git merge --no-edit origin/main`, push a
#: fresh branch, pull request, land it. Lanes ledger-publish-1655 and -1750
#: ran it cleanly (registry pull requests 439-443).
#:
#: This is a non-fast-forward merge and the first revision of this guard
#: refused it, which would have broken the only working publish path the
#: moment the hook went live in a new session. It is allowed for exactly
#: one target, on exactly one branch.
PUBLISH_LOOP_MERGE_ALLOWED = [
    "git merge origin/main",
    "git merge --no-edit origin/main",
    "git -C {registry} merge --no-edit origin/main",
]


@pytest.mark.parametrize("command", PUBLISH_LOOP_MERGE_ALLOWED)
def test_allows_the_ruled_publish_loop_merge_on_main(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command.format(registry=registry),
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not decision.blocked, (command, decision.reason)


def test_refuses_the_publish_loop_merge_when_the_clone_is_off_main(
    registry: Path, policy: Policy
) -> None:
    """The 14:52:55Z shape: the same merge, run on a feature branch.

    This is the discriminator the whole allowance rests on. `git merge
    origin/main` on `main` fast-forwards or makes one merge commit on the
    branch every lane commits to; the SAME command on a feature branch
    checked out in the shared clone is what dropped rows appended between
    14:48Z and 14:53Z. Allowing the verb without pinning the branch would
    re-open the measured loss.
    """
    _git("-C", str(registry), "checkout", "-q", "-b", "lane/ledger-rows-1435-fix")
    try:
        for command in ("git merge origin/main", "git merge --no-edit origin/main"):
            decision = evaluate_bash_command(
                command, policy, cwd=registry, registry_root=registry
            )
            assert decision.blocked, command
            assert "main" in decision.reason
    finally:
        _git("-C", str(registry), "checkout", "-q", "main")

    # Positive control: back on main, the same command is allowed again.
    allowed = evaluate_bash_command(
        "git merge --no-edit origin/main", policy, cwd=registry, registry_root=registry
    )
    assert not allowed.blocked, allowed.reason


def test_publish_loop_merge_fails_closed_when_head_is_unreadable(
    registry: Path, policy: Policy
) -> None:
    """No readable HEAD means the branch precondition cannot be checked."""
    (registry / ".git" / "HEAD").unlink()
    decision = evaluate_bash_command(
        "git merge --no-edit origin/main", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked


def test_publish_loop_allowance_does_not_widen_to_other_targets_or_flags(
    registry: Path, policy: Policy
) -> None:
    """The allowance is one target and one flag, not `merge` in general."""
    for command in (
        "git merge origin/dev",
        "git merge --no-ff origin/main",
        "git merge --squash origin/main",
        "git merge -X theirs origin/main",
        "git merge origin/main origin/dev",
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert decision.blocked, command


def test_refuses_branch_creation_in_the_shared_clone(
    registry: Path, policy: Policy
) -> None:
    """Creation strands peer lanes as surely as the checkout that follows it.

    `git branch <name>` does not itself move the tree, which is why the
    first revision allowed it. But it exists only to be checked out, and
    the refusal points at the worktree that is the actual remedy.
    """
    decision = evaluate_bash_command(
        "git branch lane/new-branch", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "omni_worktrees" in decision.reason


def test_branch_read_shapes_are_not_mistaken_for_creation(
    registry: Path, policy: Policy
) -> None:
    """A listing flag with an operand is a filter, not a new branch."""
    for command in (
        "git branch --list 'lane/*'",
        "git branch --contains HEAD",
        "git branch --merged origin/main",
        "git branch -a",
        "git branch",
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert not decision.blocked, (command, decision.reason)


def test_refuses_a_non_ff_merge_but_allows_the_ff_only_sync(
    registry: Path, policy: Policy
) -> None:
    """The merge arm's two sides, asserted together.

    The pair is the point: `--ff-only` is a sanctioned sync verb and must
    stay open, so a guard that refused both would be refusing the remedy its
    own message recommends.

    The blocked case uses a DIFFERENT target deliberately. `git merge
    origin/main` on `main` is the ruled publish loop and is allowed -- see
    PUBLISH_LOOP_MERGE_ALLOWED -- so asserting it blocked here would pin the
    behaviour this revision exists to remove.
    """
    blocked = evaluate_bash_command(
        "git merge origin/dev", policy, cwd=registry, registry_root=registry
    )
    assert blocked.blocked
    assert "CONTENT merge" in blocked.reason
    allowed = evaluate_bash_command(
        "git merge --ff-only origin/main",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not allowed.blocked


@pytest.mark.parametrize(
    "command", ["git merge --abort", "git merge --quit", "git merge --continue"]
)
def test_allows_in_progress_merge_management(
    command: str, registry: Path, policy: Policy
) -> None:
    """Refusing these would strand the tree mid-conflict, not protect it."""
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


def test_refuses_blanket_path_scoped_checkout(registry: Path, policy: Policy) -> None:
    """`git checkout -- .` is path-scoped syntax doing a blanket revert."""
    decision = evaluate_bash_command(
        "git checkout -- .", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "BLANKET" in decision.reason


def test_refuses_checkout_with_operand_and_no_double_dash(
    registry: Path, policy: Policy
) -> None:
    """git cannot tell a ref from a path without `--`, so neither can this."""
    decision = evaluate_bash_command(
        "git checkout docs/tracking/ROLLING_WORK_LEDGER.md",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert decision.blocked
    assert "`--` separator" in decision.reason


def test_refuses_branch_delete_of_the_current_branch(
    registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        "git branch -D main", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "'main'" in decision.reason


def test_refuses_branch_rename_with_one_operand(registry: Path, policy: Policy) -> None:
    """`git branch -m <new>` renames the CURRENT branch."""
    decision = evaluate_bash_command(
        "git branch -m renamed", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "renames the" in decision.reason


def test_refuses_when_head_is_unreadable(registry: Path, policy: Policy) -> None:
    """A detached HEAD leaves the target branch unknowable -- fail closed."""
    _git("-C", str(registry), "checkout", "-q", "--detach")
    decision = evaluate_bash_command(
        "git branch -D some-branch", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "could not be read" in decision.reason


def test_dash_c_target_is_checked_instead_of_cwd(
    registry: Path, code_clone: Path, policy: Policy
) -> None:
    """cwd is a harmless clone; `-C` points at the registry -- that wins."""
    decision = evaluate_bash_command(
        f"git -C {registry} reset --hard origin/main",
        policy,
        cwd=code_clone,
        registry_root=registry,
    )
    assert decision.blocked


def test_refused_verb_inside_a_compound_command_is_found(
    registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        "git fetch origin && git reset --hard origin/main",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert decision.blocked


def test_wrapped_invocation_is_still_matched(registry: Path, policy: Policy) -> None:
    decision = evaluate_bash_command(
        "env FOO=1 git clean -fd", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked


# ---------------------------------------------------------------------------
# ALLOWED in the registry clone -- the positive controls
# ---------------------------------------------------------------------------


ALLOWED_IN_REGISTRY = [
    # The Operating Rule 17 path-scoped restore recipe, on any path that is
    # not the protected coordination surface. The two ledger spellings that
    # sat here until the OMN-18798 follow-up now live in
    # PROTECTED_PATH_CHECKOUT_REFUSED.
    "git checkout -- docs/standards/a.md",
    "git checkout origin/main -- scripts/ledger_lock.py",
    "git checkout HEAD -- docs/a.md docs/b.md",
    # A path whose name merely STARTS with the protected one is a different
    # file and is not protected -- prefix matching would refuse it.
    "git checkout HEAD -- docs/tracking/ROLLING_WORK_LEDGER.md.bak",
    # An ordinary push is how work leaves this clone; only force is refused.
    "git push",
    "git push origin main",
    "git push origin main:refs/heads/lane-branch",
    "git push --set-upstream origin lane-branch",
    # The same cluster WITHOUT the force bit stays allowed -- the positive
    # control for the bundled-flag arm just above.
    "git push -u origin lane-branch",
    "git push -q origin main",
    # Bare checkout changes nothing.
    "git checkout",
    # Fast-forward-only sync.
    "git merge --ff-only origin/main",
    "git pull --ff-only origin main",
    "git fetch origin",
    "git fetch --all --prune",
    # The ledger publish loop, ruled 2026-09-19 after `--ff-only` lost the
    # race against concurrent appends eight cycles running.
    "git merge origin/main",
    "git merge --no-edit origin/main",
    # Branch shapes that neither move the tree nor create a branch in it.
    "git branch -D some-other-branch",
    "git branch --list",
    "git branch --list 'lane/*'",
    "git branch -a",
    "git branch --show-current",
    "git branch --contains HEAD",
    # Every read.
    "git status --porcelain",
    "git log --oneline -5",
    "git diff origin/main",
    "git show HEAD:docs/a.md",
    "git rev-parse HEAD",
    "git reflog -5",
    "git worktree list",
    "git stash list",
    # Prose that merely names a refused verb is not an invocation.
    "echo 'never run git reset --hard in the shared tree'",
    "grep -rn 'git clean' docs/",
]


@pytest.mark.parametrize("command", ALLOWED_IN_REGISTRY)
def test_allows_sanctioned_command_in_registry_clone(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


def test_non_git_command_never_matches(registry: Path, policy: Policy) -> None:
    decision = evaluate_bash_command(
        "rm -rf build/", policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked


# ---------------------------------------------------------------------------
# SCOPE: only the registry clone itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", REFUSED_IN_REGISTRY)
def test_allows_every_refused_verb_in_a_registry_worktree(
    command: str, registry_worktree: Path, registry: Path, policy: Policy
) -> None:
    """The sanctioned remedy must not be refused by the refusal's own guard."""
    decision = evaluate_bash_command(
        command, policy, cwd=registry_worktree, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


def test_allows_reset_in_a_code_repo_canonical_clone(
    code_clone: Path, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        "git reset --hard origin/dev", policy, cwd=code_clone, registry_root=registry
    )
    assert not decision.blocked


def test_allows_reset_in_an_unrelated_clone(
    tmp_path: Path, registry: Path, policy: Policy
) -> None:
    elsewhere = tmp_path / "elsewhere" / "some-repo"
    _init(elsewhere)
    decision = evaluate_bash_command(
        "git reset --hard origin/main", policy, cwd=elsewhere, registry_root=registry
    )
    assert not decision.blocked


def test_allows_reset_outside_any_git_repository(
    tmp_path: Path, registry: Path, policy: Policy
) -> None:
    loose = tmp_path / "loose"
    loose.mkdir()
    decision = evaluate_bash_command(
        "git reset --hard", policy, cwd=loose, registry_root=registry
    )
    assert not decision.blocked


# ---------------------------------------------------------------------------
# Registry-root resolution
# ---------------------------------------------------------------------------


def test_registry_root_resolves_from_the_declared_env_vars(
    registry: Path, policy: Policy
) -> None:
    assert resolve_registry_root(policy, {"OMNI_HOME": str(registry)}) == registry
    assert (
        resolve_registry_root(policy, {"ONEX_REGISTRY_ROOT": str(registry)}) == registry
    )
    assert resolve_registry_root(policy, {}) is None


def test_a_stale_env_value_pointing_nowhere_is_ignored(
    tmp_path: Path, policy: Policy
) -> None:
    missing = tmp_path / "does-not-exist"
    assert resolve_registry_root(policy, {"OMNI_HOME": str(missing)}) is None


def test_marker_fallback_gates_the_registry_when_the_env_is_absent(
    registry: Path, policy: Policy
) -> None:
    """With no env var the guard must not go dark in the tree it protects."""
    decision = evaluate_bash_command(
        "git reset --hard origin/main", policy, cwd=registry, registry_root=None
    )
    assert decision.blocked


def test_marker_fallback_does_not_gate_a_registry_worktree(
    registry_worktree: Path, policy: Policy
) -> None:
    """The worktree carries the same markers; its `.git` is a FILE.

    Positive control for the test above: the two differ only in the `.git`
    entry's type, so a fallback that matched on markers alone would refuse
    the sanctioned remedy.
    """
    for marker in policy.registry_root_markers:
        assert (registry_worktree / marker).exists()
    assert (registry_worktree / ".git").is_file()
    decision = evaluate_bash_command(
        "git reset --hard origin/main",
        policy,
        cwd=registry_worktree,
        registry_root=None,
    )
    assert not decision.blocked


def test_env_root_is_authoritative_over_the_markers(
    registry: Path, tmp_path: Path, policy: Policy
) -> None:
    """A second checkout carrying the markers is not the shared clone."""
    other = tmp_path / "personal" / "registry_clone"
    _init(other)
    for marker in policy.registry_root_markers:
        target = other / marker
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("fixture\n")
    decision = evaluate_bash_command(
        "git reset --hard origin/main", policy, cwd=other, registry_root=registry
    )
    assert not decision.blocked


# ---------------------------------------------------------------------------
# Untokenisable commands: narrow fail-closed
# ---------------------------------------------------------------------------


def test_untokenisable_command_naming_a_refused_verb_is_refused(
    registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        "git reset --hard 'unbalanced", policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    assert "could not be tokenised" in decision.reason


def test_untokenisable_command_naming_no_refused_verb_passes(
    registry: Path, policy: Policy
) -> None:
    """An unbalanced quote in unrelated work is not this guard's business."""
    decision = evaluate_bash_command(
        "echo 'unbalanced", policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked


@pytest.mark.parametrize("delimiter", ["EOF", "'EOF'", "\\EOF"])
def test_heredoc_then_worktree_commit_is_admitted(
    delimiter: str, registry: Path, registry_worktree: Path, policy: Policy
) -> None:
    """OMN-18936 AC-1: message prose cannot poison the git invocation."""
    command = (
        f"cat > /tmp/message.txt <<{delimiter}\n"
        "Don't git reset or merge the shared tree.\nEOF\n"
        f"git -C {registry_worktree} commit -F /tmp/message.txt"
    )
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, decision.reason
    ambiguous = evaluate_bash_command(
        command + " 'unbalanced", policy, cwd=registry, registry_root=registry
    )
    assert ambiguous.blocked
    assert "segment starting at line 4, column 1" in ambiguous.reason


@pytest.mark.parametrize(
    "operand", ["'unbalanced", '"unbalanced', "$(unbalanced", "`unbalanced"]
)
@pytest.mark.parametrize(
    "prefix", ["echo ready && ", "cat <<'EOF'\nDon't reset.\nEOF\n"]
)
def test_parse_refusal_identifies_the_git_segment(
    operand: str, prefix: str, registry: Path, policy: Policy
) -> None:
    """OMN-18936 AC-3: locate the failed segment without echoing its arguments."""
    command = prefix + "git reset --hard " + operand
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked
    line = prefix.count("\n") + 1
    column = len(prefix.rsplit("\n", 1)[-1]) + 1
    assert f"segment starting at line {line}, column {column}" in decision.reason
    assert "unterminated" in decision.reason
    assert operand not in decision.reason


def test_shell_wrapper_reports_failed_segment_after_heredoc(
    tmp_path: Path, registry: Path
) -> None:
    """The registered adapter must expose the same AC-3 diagnostic."""
    result = _run_hook(
        tmp_path,
        "cat <<'EOF'\nDon't reset.\nEOF\ngit reset --hard 'unbalanced",
        cwd=registry,
        omni_home_dir=str(registry),
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "segment starting at line 4, column 1" in result.stdout + result.stderr


def test_shell_wrapper_admits_heredoc_then_worktree_commit(
    tmp_path: Path, registry: Path, registry_worktree: Path
) -> None:
    result = _run_hook(
        tmp_path,
        "cat > /tmp/message.txt <<'EOF'\nDon't git reset.\nEOF\n"
        f"git -C {registry_worktree} commit -F /tmp/message.txt",
        cwd=registry,
        omni_home_dir=str(registry),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


# ---------------------------------------------------------------------------
# OMN-17427: the command is read the way the shell reads it
# ---------------------------------------------------------------------------
#
# The guard split a command with `shlex`, for which an apostrophe in a
# here-document body or a comment is an unbalanced quote. The raw-text fallback
# then refused any command whose PROSE said `git` beside `merge`, `push` or
# `branch`: writing a note, a commit message or a ledger row. And a newline was
# plain whitespace, so the second line of a script joined the first line's
# segment and was never read as a git command.

PROSE_NAMING_A_REFUSED_VERB = [
    # A here-document body: data handed to a program, not shell.
    "cat <<'EOF' > note.md\nit's a git merge note, push later\nEOF",
    "cat > note.md <<'EOF'\nDon't git reset the branch; it's shared.\nEOF\necho done",
    "git commit -m \"$(cat <<'EOF'\nfix: don't merge the branch; git push later\nEOF\n)\"",
    # A comment on a line of its own.
    "# don't run git merge or git push here\nls -la",
    "ls -la # it's not a git branch\n",
    # A quoted argument of a program that is not git.
    'echo "it\'s a git merge"',
    "grep -n 'git reset' notes.md",
]


@pytest.mark.parametrize("command", PROSE_NAMING_A_REFUSED_VERB)
def test_prose_naming_a_refused_verb_is_not_a_git_command(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


COMMANDS_AFTER_PROSE_OR_A_NEWLINE = [
    # The here-document ends, and a real reset follows it.
    "cat <<'EOF' > note.md\nit's a note\nEOF\ngit -C {reg} reset --hard",
    # A comment ends at its newline; the next line is a command.
    "# it's a comment\ngit -C {reg} reset --hard",
    # Two lines: the first moves the directory, the second is the refused verb.
    "cd /tmp\ngit -C {reg} reset --hard",
    "cd {reg}\ngit reset --hard origin/main",
    "cd {reg}\ngit checkout -b lane/x",
    "cd {reg}\ngit clean -fd",
    # A refused verb after a real separator, with a here-document before it.
    "cat <<'EOF' | wc -l\ndon't\nEOF\ncd {reg} && git switch main",
    # A subshell that spans lines.
    "(\ncd {reg}\ngit reset --hard\n)",
]


@pytest.mark.parametrize("command", COMMANDS_AFTER_PROSE_OR_A_NEWLINE)
def test_a_refused_verb_on_a_later_line_is_still_refused(
    command: str, registry: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command.format(reg=registry), policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command


def test_a_refused_verb_on_a_later_line_passes_outside_the_registry(
    registry: Path, code_clone: Path, policy: Policy
) -> None:
    """The positive control: the same two-line shape aimed at a code clone."""
    decision = evaluate_bash_command(
        f"cd {code_clone}\ngit reset --hard origin/main",
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not decision.blocked, decision.reason


def test_a_genuinely_unbalanced_git_command_is_still_refused(
    registry: Path, policy: Policy
) -> None:
    for command in (
        "git reset --hard 'unbalanced",
        'cat <<EOF\ngit reset --hard\nEOF\ngit push "unterminated',
    ):
        decision = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert decision.blocked, command
        assert "could not be tokenised" in decision.reason


# ---------------------------------------------------------------------------
# The RED control: a policy refusing nothing admits every shape
# ---------------------------------------------------------------------------


def test_no_op_policy_admits_every_refused_shape(
    tmp_path: Path, registry: Path
) -> None:
    """Reproduces the pre-change state: no refused vocabulary, no refusals.

    Without this, every refusal test above would also pass against a guard
    that refuses unconditionally. Operating Rule 16: prove the zero.
    """
    raw = json.loads(POLICY_PATH.read_text())
    raw["refused_subcommands"] = ["a-verb-nobody-types"]
    raw["unconditional_subcommands"] = ["a-verb-nobody-types"]
    noop_path = tmp_path / "noop.json"
    noop_path.write_text(json.dumps(raw))
    noop = load_policy(noop_path)
    for command in REFUSED_IN_REGISTRY + FORCE_PUSH_REFUSED:
        decision = evaluate_bash_command(
            command, noop, cwd=registry, registry_root=registry
        )
        assert not decision.blocked, command


# ---------------------------------------------------------------------------
# The bit borrow is faithful: registering the namesake must turn this red.
# ---------------------------------------------------------------------------


def test_borrowed_bit_namesake_is_unregistered() -> None:
    """SCOPE_GATE is borrowed from pre_tool_use_scope_gate.sh.

    hook_bits.sh is GENERATED from omnibase_core's hook_activations.yaml, so
    minting a dedicated bit is a cross-repo change this guard does not need.
    The borrow is only safe while the namesake stays unregistered -- if it
    were registered, `onex hooks disable SCOPE_GATE` would silently disable
    two independent controls at once. This test is the pin: it must turn red
    the moment someone registers the namesake without giving this guard its
    own bit first.
    """
    assert GATE_BIT_NAME == "SCOPE_GATE"
    hooks_json = json.loads((HOOKS_DIR / "hooks.json").read_text())
    all_commands = json.dumps(hooks_json)
    assert NAMESAKE_SCRIPT not in all_commands, (
        f"{NAMESAKE_SCRIPT} is now registered in hooks.json, which means the "
        f"{GATE_BIT_NAME} bit this guard borrows is no longer an uncontested "
        "borrow. Give pre_tool_use_shared_tree_git_guard.sh its own bit, or "
        "pick a different unregistered namesake, before registering that "
        "script."
    )


def test_the_guard_is_registered_on_the_bash_matcher() -> None:
    # OMN-20118: registered through the one Bash guards entrypoint, which
    # sources this guard in its former order.
    assert is_live_on_bash_matcher("pre_tool_use_shared_tree_git_guard.sh"), (
        "the guard must be live on the Bash matcher"
    )


# ---------------------------------------------------------------------------
# End-to-end shell wrapper
# ---------------------------------------------------------------------------


def _run_hook(
    tmp_path: Path,
    command: str,
    cwd: Path,
    omni_home_dir: str | None = None,
    mask: str | None = None,
    extra_env: dict[str, str] | None = None,
    hook_script: Path = HOOK_SCRIPT,
) -> subprocess.CompletedProcess[str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload: dict[str, object] = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": str(cwd),
    }
    env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(HOOKS_DIR.parent),
        # Always the REAL omniclaude checkout, never the synthetic tmp repo
        # under test: is_omninode_repo() (repo_guard.sh) resolves its root
        # from CLAUDE_PROJECT_DIR and would otherwise pass this fixture
        # through untouched before the guard ever runs. The payload's own
        # `cwd` field -- not this env var -- is what the decision core
        # resolves its target directory from.
        "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
        "PLUGIN_PYTHON_BIN": sys.executable,
        "ONEX_HOOK_LOG": str(tmp_path / "hook.log"),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "OMNICLAUDE_MODE": "full",
    }
    if omni_home_dir is not None:
        env["OMNI_HOME"] = omni_home_dir
    if mask is not None:
        env["ONEX_HOOKS_MASK"] = mask
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(hook_script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard origin/main",
        "git checkout -b lane/some-branch",
        "git switch main",
        "git clean -fd",
        "git rebase origin/main",
        "git checkout origin/main",
        # OMN-18798 follow-up: both new arms proven end to end through the
        # real shell wrapper, not only through the decision core.
        "git push --force origin main",
        "git checkout origin/main -- docs/tracking/ROLLING_WORK_LEDGER.md",
    ],
)
def test_shell_wrapper_refuses_in_registry_clone(
    command: str, tmp_path: Path, registry: Path
) -> None:
    result = _run_hook(tmp_path, command, cwd=registry, omni_home_dir=str(registry))
    assert result.returncode == 2, (command, result.stdout, result.stderr)
    combined = result.stdout + result.stderr
    assert '"decision": "block"' in combined
    assert TICKET in combined
    assert "Operating Rule 19" in combined


@pytest.mark.parametrize(
    "command",
    [
        "git checkout origin/main -- docs/standards/a.md",
        "git push origin main:refs/heads/lane-branch",
        "git merge --ff-only origin/main",
        "git fetch origin",
        "git status --porcelain",
    ],
)
def test_shell_wrapper_allows_sanctioned_command(
    command: str, tmp_path: Path, registry: Path
) -> None:
    result = _run_hook(tmp_path, command, cwd=registry, omni_home_dir=str(registry))
    assert result.returncode == 0, (command, result.stdout, result.stderr)


def test_shell_wrapper_allows_refused_verb_in_a_worktree(
    tmp_path: Path, registry_worktree: Path, registry: Path
) -> None:
    result = _run_hook(
        tmp_path,
        "git reset --hard origin/main",
        cwd=registry_worktree,
        omni_home_dir=str(registry),
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_shell_wrapper_ignores_a_non_bash_tool(tmp_path: Path, registry: Path) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload = {
        "tool_name": "Edit",
        "tool_input": {"command": "git reset --hard origin/main"},
        "cwd": str(registry),
    }
    result = subprocess.run(
        ["bash", str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
            "HOME": str(home),
            "CLAUDE_PLUGIN_ROOT": str(HOOKS_DIR.parent),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hook.log"),
            "ONEX_STATE_DIR": str(tmp_path / "state"),
            "OMNICLAUDE_MODE": "full",
            "OMNI_HOME": str(registry),
        },
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_shell_wrapper_disabled_via_mask(tmp_path: Path, registry: Path) -> None:
    result = _run_hook(
        tmp_path,
        "git reset --hard origin/main",
        cwd=registry,
        omni_home_dir=str(registry),
        mask="0x0",
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


# ---------------------------------------------------------------------------
# OMN-19852: the effective directory of the command, not the session cwd
# ---------------------------------------------------------------------------
#
# A lane's Bash call starts in the session cwd (the registry clone), so the
# only place a merge, rebase or reset can be aimed at the lane's own worktree
# is inside the command itself. Three spellings of that were read as the
# session cwd and refused: a variable the command assigns, a subshell or brace
# group around the `cd`, and `--work-tree`. Each is paired with the same
# command aimed at the registry, which must stay refused.

_WT_VERBS = ("merge origin/dev", "rebase origin/dev", "reset --hard origin/dev")


@pytest.mark.parametrize("verb", _WT_VERBS)
@pytest.mark.parametrize(
    "template",
    [
        'WT="{t}"; git -C "$WT" {v}',
        'WT={t}; cd "$WT" && git {v}',
        'export WT="{t}"; git -C "$WT" {v}',
        'A={t}; B="$A"; git -C "$B" {v}',
        "(cd {t} && git {v})",
        "{{ cd {t} && git {v}; }}",
        "( cd {t}; git {v} )",
        "git --work-tree={t} {v}",
    ],
)
def test_effective_directory_in_a_worktree_is_admitted(
    template: str,
    verb: str,
    registry: Path,
    registry_worktree: Path,
    policy: Policy,
) -> None:
    command = template.format(t=registry_worktree, v=verb)
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


@pytest.mark.parametrize("verb", _WT_VERBS)
@pytest.mark.parametrize(
    "template",
    [
        'WT="{t}"; git -C "$WT" {v}',
        'WT={t}; cd "$WT" && git {v}',
        'A={t}; B="$A"; git -C "$B" {v}',
        "(cd {t} && git {v})",
        "{{ cd {t} && git {v}; }}",
        "git --work-tree={t} {v}",
        # a later assignment replaces an earlier one
        'WT={w}; WT={t}; git -C "$WT" {v}',
        # a subshell `cd` does not leak out of the subshell
        "(cd {w}); git {v}",
        "(cd {w} && true) && git {v}",
        # an unresolvable assignment stays unresolvable
        'WT=$(pwd); git -C "$WT" {v}',
    ],
)
def test_same_spellings_aimed_at_the_registry_stay_refused(
    template: str,
    verb: str,
    registry: Path,
    registry_worktree: Path,
    policy: Policy,
) -> None:
    command = template.format(t=registry, v=verb, w=registry_worktree)
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command


# ---------------------------------------------------------------------------
# OMN-21000: the guard's interpreter must import its decision core
# ---------------------------------------------------------------------------


def _non_importing_python(tmp_path: Path) -> Path:
    """An executable that stands in for a bare Homebrew python: no omniclaude."""
    fake = tmp_path / "bare-python3"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    return fake


def test_plugin_python_bin_without_the_core_falls_through_to_one_that_imports(
    tmp_path: Path, registry: Path
) -> None:
    data = tmp_path / "plugin-data"
    (data / ".venv" / "bin").mkdir(parents=True)
    (data / ".venv" / "bin" / "python3").symlink_to(sys.executable)
    result = _run_hook(
        tmp_path,
        "git reset --hard origin/main",
        cwd=registry,
        omni_home_dir=str(registry),
        extra_env={
            "PLUGIN_PYTHON_BIN": str(_non_importing_python(tmp_path)),
            "CLAUDE_PLUGIN_DATA": str(data),
        },
    )
    # the real decision core ran (a refusal), not "could not evaluate"
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "could not evaluate" not in result.stdout


def test_host_where_no_interpreter_imports_the_core_is_refused_by_name(
    tmp_path: Path, registry: Path
) -> None:
    # A plugin copy outside the repo, so no repo venv sits two levels above it.
    plugin = tmp_path / "plugin" / "plugins" / "onex"
    shutil.copytree(HOOKS_DIR, plugin / "hooks")
    fake = _non_importing_python(tmp_path)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git reset --hard origin/main"},
        "cwd": str(registry),
    }
    result = subprocess.run(
        ["bash", str(plugin / "hooks" / "scripts" / HOOK_SCRIPT.name)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(home),
            "CLAUDE_PLUGIN_ROOT": str(plugin),
            "CLAUDE_PROJECT_DIR": str(REPO_ROOT),
            "ONEX_HOOK_LOG": str(tmp_path / "hook.log"),
            "ONEX_STATE_DIR": str(tmp_path / "state"),
            "OMNICLAUDE_MODE": "full",
            "OMNI_HOME": str(registry),
            "PLUGIN_PYTHON_BIN": str(fake),
        },
        timeout=60,
        check=False,
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "imports omniclaude.nodes.node_git_effect" in result.stdout
    assert str(fake) in result.stdout


def test_registered_entrypoint_reports_missing_core_before_traceback(
    tmp_path: Path, registry: Path
) -> None:
    # Keep the plugin away from any repo venv, as on a host with no install.
    plugin = tmp_path / "plugin" / "plugins" / "onex"
    shutil.copytree(HOOKS_DIR, plugin / "hooks")
    python = tmp_path / "python-without-site-packages"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    python.chmod(0o755)
    result = _run_hook(
        tmp_path,
        "git switch -c x",
        cwd=registry,
        omni_home_dir=str(registry),
        extra_env={
            "PATH": "/usr/bin:/bin",
            "CLAUDE_PLUGIN_ROOT": str(plugin),
            "PLUGIN_PYTHON_BIN": str(python),
        },
        hook_script=plugin / "hooks/scripts/pre_tool_use_bash_guards.sh",
    )
    assert result.returncode == 2, (result.stdout, result.stderr)
    verdict = json.loads(result.stdout)
    assert verdict["decision"] == "block"
    reason = verdict["reason"]
    assert "could not evaluate" in reason
    assert "No module named 'omniclaude'" in reason
    detail = reason.split("Detail: ", 1)[1][:400]
    assert detail.startswith("guard core cannot be imported: ModuleNotFoundError:")
    assert "Traceback" not in detail or detail.index("No module named") < detail.index(
        "Traceback"
    )


def test_registered_entrypoint_runs_the_core_under_the_declared_venv_when_plugin_python_bin_cannot_import(
    tmp_path: Path, registry: Path
) -> None:
    plugin = tmp_path / "plugin" / "plugins" / "onex"
    shutil.copytree(HOOKS_DIR, plugin / "hooks")
    # OMN-19998: h105's PLUGIN_PYTHON_BIN is a system python with no omniclaude,
    # while the plugin's declared venv (CLAUDE_PLUGIN_DATA/.venv) imports it.
    python = tmp_path / "python-without-site-packages"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "$@"\n')
    python.chmod(0o755)
    data = tmp_path / "plugin-data"
    (data / ".venv" / "bin").mkdir(parents=True)
    (data / ".venv" / "bin" / "python3").symlink_to(sys.executable)
    # A venv is its pyvenv.cfg and site-packages, not the binary: reuse this one's.
    (data / ".venv" / "pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix) / 'bin'}\ninclude-system-site-packages = false\n"
    )
    (data / ".venv" / "lib").symlink_to(Path(sys.prefix) / "lib")
    env = {
        "PATH": "/usr/bin:/bin",
        "CLAUDE_PLUGIN_ROOT": str(plugin),
        "PLUGIN_PYTHON_BIN": str(python),
    }
    for declared_venv in (True, False):
        result = _run_hook(
            tmp_path,
            "git branch --list",
            cwd=registry,
            omni_home_dir=str(registry),
            extra_env={**env, "CLAUDE_PLUGIN_DATA": str(data)}
            if declared_venv
            else env,
            hook_script=plugin / "hooks/scripts/pre_tool_use_bash_guards.sh",
        )
        if declared_venv:
            assert result.returncode == 0, (result.stdout, result.stderr)
            assert "could not evaluate" not in result.stdout + result.stderr
            assert "No module named" not in result.stdout + result.stderr
        else:
            assert result.returncode == 2, (result.stdout, result.stderr)
            reason = json.loads(result.stdout)["reason"]
            assert "No module named 'omniclaude'" in reason
            assert "declared interpreters tried" in reason


# ---------------------------------------------------------------------------
# OMN-18927: one segment's tokens are its own.
#
# Reported as a false BLOCK: the sanctioned publish-loop merge was refused
# mid-loop whenever a second, unrelated statement shared the same Bash call
# (`git merge --no-edit origin/main` then `echo hi`). That half no longer
# reproduces -- OMN-17427 replaced shlex with the shared tokenizer, which ends
# a command at a newline -- and the cases below pin it so it cannot return.
#
# The same isolation defect was still live in the other direction, as a false
# ALLOW: a reserved word standing in front of a simple command stayed in the
# segment, so `_parse_git` read the program as `then` and the git call inside
# a compound command was never judged at all. Measured on dev 43a2b2b6 in the
# registry fixture: `if true; then git reset --hard origin/main; fi` was
# ADMITTED, while the identical `git reset --hard origin/main` alone was
# refused. `do` and `{` were already peeled (OMN-19380); the rest were not.
# ---------------------------------------------------------------------------

#: AC1. The publish-loop merge, each time sharing its Bash call with another
#: statement. Allowed on `main`, and -- the half that proves the merge is
#: actually READ rather than skipped -- refused off it.
MULTI_STATEMENT_PUBLISH_LOOP = [
    "git merge --no-edit origin/main\necho hi",
    "git merge --no-edit origin/main && echo hi",
    "git merge --no-edit origin/main; git status",
    "echo start\ngit merge --no-edit origin/main",
    "git merge --no-edit origin/main > /tmp/merge.log 2>&1",
    "if true; then git merge --no-edit origin/main; fi",
    "if git merge --no-edit origin/main; then echo ok; fi",
    "for ref in origin/main; do git merge --no-edit origin/main; done",
]


@pytest.mark.parametrize("command", MULTI_STATEMENT_PUBLISH_LOOP)
def test_multi_statement_publish_loop_merge_is_allowed_on_main(
    command: str, registry: Path, policy: Policy
) -> None:
    """AC1: the trailing statement does not change the merge's own shape."""
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, (command, decision.reason)


def test_multi_statement_publish_loop_merge_is_refused_off_main(
    registry: Path, policy: Policy
) -> None:
    """AC1/AC3: every shape above is READ, so the branch rule still binds.

    An allowance that comes from the guard never recognising the merge is
    indistinguishable from the correct allowance when the clone is on `main`.
    Off `main` the two part company: a merge that is read is refused, and a
    merge the segmenter dropped is admitted. The keyword-wrapped shapes were
    admitted here before this ticket.
    """
    _git("-C", str(registry), "checkout", "-q", "-b", "lane/omn-18927-probe")
    try:
        for command in MULTI_STATEMENT_PUBLISH_LOOP:
            decision = evaluate_bash_command(
                command, policy, cwd=registry, registry_root=registry
            )
            assert decision.blocked, command
            assert "main" in decision.reason, command
    finally:
        _git("-C", str(registry), "checkout", "-q", "main")

    # Positive control: back on main every one of them is allowed again.
    for command in MULTI_STATEMENT_PUBLISH_LOOP:
        allowed = evaluate_bash_command(
            command, policy, cwd=registry, registry_root=registry
        )
        assert not allowed.blocked, (command, allowed.reason)


#: AC3. A refused verb carried by a compound command. Each one is the exact
#: command the guard refuses on its own, wearing a reserved word in front.
KEYWORD_WRAPPED_REFUSED = [
    "if true; then git reset --hard origin/main; fi",
    "if git reset --hard origin/main; then echo ok; fi",
    "if false; then echo no; else git clean -fd; fi",
    "if false; then echo no; elif git switch -c lane/x; then echo y; fi",
    "while git reset --hard origin/main; do echo spin; done",
    "until git clean -fdx; do echo spin; done",
    "! git reset --hard origin/main",
]


@pytest.mark.parametrize("command", KEYWORD_WRAPPED_REFUSED)
def test_refused_verb_behind_a_shell_keyword_is_still_refused(
    command: str, registry: Path, policy: Policy
) -> None:
    """AC3: the keyword belongs to the compound command, not to the git call."""
    decision = evaluate_bash_command(
        command, policy, cwd=registry, registry_root=registry
    )
    assert decision.blocked, command
    assert "OMN-18798" in decision.reason, command


def test_keyword_wrapped_refusals_are_the_policy_speaking(
    tmp_path: Path, registry: Path
) -> None:
    """Operating Rule 16 control for the set above: prove the zero.

    With no refused vocabulary the same commands are admitted, so the
    refusals above come from the policy rather than from a guard that
    refuses every compound command it cannot read.
    """
    raw = json.loads(POLICY_PATH.read_text())
    raw["refused_subcommands"] = ["a-verb-nobody-types"]
    raw["unconditional_subcommands"] = ["a-verb-nobody-types"]
    noop_path = tmp_path / "noop-omn18927.json"
    noop_path.write_text(json.dumps(raw))
    noop = load_policy(noop_path)
    for command in KEYWORD_WRAPPED_REFUSED:
        decision = evaluate_bash_command(
            command, noop, cwd=registry, registry_root=registry
        )
        assert not decision.blocked, command


def test_segment_operands_never_carry_another_segments_words(policy: Policy) -> None:
    """AC3, read off the segmenter itself rather than off a verdict.

    Two assertions, one per direction of the defect: the words of segment
    N+1 are absent from the invocation computed for segment N, and a
    segment whose first word is a reserved word still yields the git
    invocation it carries (it yielded None before this ticket).
    """
    segments = _segments("git merge --no-edit origin/main\necho hi")
    assert len(segments) == 2
    first, _, _ = _peel_grouping(segments[0])
    invocation = _parse_git(first)
    assert invocation is not None
    assert invocation.subcommand == "merge"
    assert invocation.args == ("--no-edit", "origin/main")
    assert "echo" not in invocation.args
    assert "hi" not in invocation.args

    for command, index in (
        ("if true; then git merge --no-edit origin/main; fi", 1),
        ("if git merge --no-edit origin/main; then echo ok; fi", 0),
        ("while true; do git merge --no-edit origin/main; done", 1),
    ):
        carried, _, _ = _peel_grouping(_segments(command)[index])
        parsed = _parse_git(carried)
        assert parsed is not None, command
        assert parsed.subcommand == "merge", command
        assert parsed.args == ("--no-edit", "origin/main"), command


def test_heredoc_body_naming_a_refused_verb_is_data_not_a_command(
    registry: Path, policy: Policy
) -> None:
    """AC2: the other guard false-block of 2026-09-20, pinned where it stands.

    The first occurrence that day was a heredoc whose BODY carried
    git-verb-shaped text and was refused as untokenisable. OMN-17427 made the
    body a `HereDoc` token instead of command words, so the shape is admitted
    today and the RED baseline that AC2 asks for no longer exists to
    reproduce; this pins the admission so it cannot regress into a refusal
    again. The two controls keep the pin honest: a command that genuinely
    cannot be tokenised and names a refused verb is still refused, and a real
    refused verb in the same command string as such a body is still read.
    """
    body_only = "cat <<'EOF'\ngit reset --hard origin/main\nEOF"
    decision = evaluate_bash_command(
        body_only, policy, cwd=registry, registry_root=registry
    )
    assert not decision.blocked, decision.reason

    untokenisable = "git reset --hard 'origin/main"
    refused = evaluate_bash_command(
        untokenisable, policy, cwd=registry, registry_root=registry
    )
    assert refused.blocked
    assert "could not be tokenised" in refused.reason

    with_real_command = (
        "cat <<'EOF'\ngit reset --hard origin/main\nEOF\n"
        "if true; then git reset --hard origin/main; fi"
    )
    both = evaluate_bash_command(
        with_real_command, policy, cwd=registry, registry_root=registry
    )
    assert both.blocked, both.reason


# ---------------------------------------------------------------------------
# A worktree made by the same command (OMN-22478)
# ---------------------------------------------------------------------------
# Lanes make a worktree and work in it in ONE Bash call:
#     git worktree add -b x $WT origin/dev; cd $WT && git merge origin/dev
# The worktree is not on disk when the hook runs, so the walk up from its path
# ended at the registry clone above `omni_worktrees` and the merge was refused
# as a mutation of the shared tree. Measured: 16 of the refusals counted under
# "unauthorised shared tree git mutation" in one day.


def test_joined_segments_report_how_each_command_follows_the_last() -> None:
    joined = _joined_segments("a && b; c && d\ne || f | g && h")
    assert [(words[0], joiner) for words, joiner in joined] == [
        ("a", ""),
        ("b", "&&"),
        ("c", ""),
        ("d", "&&"),
        ("e", ""),
        ("f", ""),
        ("g", ""),
        ("h", "&&"),
    ]
    assert _segments("a && b; c") == [["a"], ["b"], ["c"]]


@pytest.fixture
def new_worktree(registry: Path) -> Path:
    """Where a lane is about to make a worktree: under the registry, absent."""
    return registry / "omni_worktrees" / "OMN-22478-new" / "omniclaude"


NEW_WORKTREE_ALLOWED = [
    "git worktree add -q -b lane/x {wt} origin/dev && cd {wt} && git merge origin/dev",
    "git worktree add -q -B lane/x {wt} origin/dev; cd {wt} && git rebase origin/dev",
    "git worktree add -q --detach {wt} origin/dev; git -C {wt} merge --no-edit origin/dev",
    "git -C {code_clone} worktree add -q -b lane/x {wt} origin/dev && git -C {wt} rebase origin/dev",
    "WT={wt}; git worktree add -q -b lane/x $WT origin/dev; cd $WT && git merge origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; cd {wt}/plugins && git merge origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; cd {wt} && git status -s && git merge origin/dev",
]


@pytest.mark.parametrize("command", NEW_WORKTREE_ALLOWED)
def test_a_worktree_made_by_the_same_command_is_not_the_registry(
    command: str, registry: Path, code_clone: Path, new_worktree: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command.format(wt=new_worktree, code_clone=code_clone),
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert not decision.blocked, (command, decision.reason)


NEW_WORKTREE_STILL_REFUSED = [
    # No `worktree add` makes the path: it is just a missing directory, and the
    # walk up from it still ends at the registry clone.
    "cd {wt} && git merge origin/dev",
    "git -C {registry} merge origin/dev",
    # The add names another path.
    "git worktree add -q -b lane/x {other} origin/dev && cd {wt} && git merge origin/dev",
    # `;` after the `cd`: had the add failed, the merge would run where the
    # shell started, which is the registry.
    "git worktree add -q -b lane/x {wt} origin/dev; cd {wt}; git merge origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; cd {wt} && echo hi; git merge origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; cd {wt} || git merge origin/dev",
    # The chain leaves the new worktree for the registry.
    "git worktree add -q -b lane/x {wt} origin/dev && cd {wt} && cd {registry} && git rebase origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; cd {registry} && git rebase origin/dev",
    "git worktree add -q -b lane/x {wt} origin/dev; git -C {registry} reset --hard origin/main",
    # A worktree made in another call is the only thing that made the path
    # trustworthy; an unexpanded variable proves nothing.
    "git worktree add -q -b lane/x $UNSET_WT origin/dev; cd $UNSET_WT && git merge origin/dev",
]


@pytest.mark.parametrize("command", NEW_WORKTREE_STILL_REFUSED)
def test_the_new_worktree_exemption_does_not_open_the_registry(
    command: str, registry: Path, new_worktree: Path, policy: Policy
) -> None:
    decision = evaluate_bash_command(
        command.format(
            wt=new_worktree,
            registry=registry,
            other=registry / "omni_worktrees" / "other",
        ),
        policy,
        cwd=registry,
        registry_root=registry,
    )
    assert decision.blocked, command

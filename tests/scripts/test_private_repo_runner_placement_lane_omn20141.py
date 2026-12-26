# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-20141: the runner-placement hook judges a commit made inside a lane.

A lane has a zero raw GitHub read budget, and no session token can read
organisation Actions variables (HTTP 403). The hook therefore failed at the
VISIBILITY read, before any variable read, with a refusal that named no way
through. These tests run the hook exactly as pre-commit does -- the script as
a subprocess -- against a stub ``gh`` on PATH that answers the visibility read
with the lane refusal text and every Actions-variables read with HTTP 403, so
nothing below the subprocess boundary is replaced.

* AC1: a fresh ``PRRP_VARIABLES_SNAPSHOT`` answers visibility AND the
  variables, and the hook judges the workflow;
* AC2: a private-repo job on a hosted runner is still refused on that path;
* AC3: an input the hook cannot resolve is exit 2, and the output names the
  missing input and how to supply it.

The snapshot stays schema 1: omnimarket's ``onex-prrp-snapshot-publish``
(OMN-19998) runs ``--write-variables-snapshot`` once per registry repository,
refuses any other schema, merges the pieces and copies one file to the lab
hosts. A schema change here would break that publisher and every lab host's
copy at once, so the last test pins the writer's shape.

The test ids carry the names the ticket's falsifiers select with ``-k``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "private_repo_runner_placement_gate.py"

SLUG = "OmniNode-ai/fixture"
OTHER = "OmniNode-ai/fixture-two"
FLEET = '["self-hosted","omnibase-ci"]'
HOSTED = '["ubuntu-latest"]'
LANE_REFUSAL = (
    "REFUSED lane=prrp-fixture raw GitHub read budget=0. Use pr_state_local.py "
    "for PR state and check runs"
)

SEAM_JOB = (
    "name: CI\non:\n  pull_request: {}\njobs:\n"
    "  build:\n    runs-on: >-\n"
    "      ${{ fromJSON(vars.OMNI_TRUSTED_CI_RUNS_ON_JSON || "
    '\'["self-hosted","omnibase-ci"]\') }}\n'
    "    steps:\n      - run: true\n"
)
HOSTED_LITERAL_JOB = (
    "name: CI\non:\n  pull_request: {}\njobs:\n"
    "  build:\n    runs-on: ubuntu-latest\n"
    "    steps:\n      - run: true\n"
)

STUB_GH = """#!/bin/sh
# A lane's gh: the visibility read is refused by the lane read guard and
# every Actions-variables read is HTTP 403. Anything else is unexpected.
echo "$*" >> "$STUB_GH_LOG"
case "$1 $2" in
  "api repos/"*) echo "$STUB_GH_LANE_REFUSAL" >&2; exit 1 ;;
  "api --paginate")
    echo "HTTP 403: Resource not accessible by integration" >&2; exit 1 ;;
  "variable list")
    echo "HTTP 403: Resource not accessible by integration" >&2; exit 1 ;;
esac
echo "stub gh: unexpected call: $*" >&2
exit 1
"""


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _tree(tmp_path: Path, body: str) -> Path:
    workflows = tmp_path / "tree" / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "ci.yml").write_text(body, encoding="utf-8")
    return tmp_path / "tree"


def _snapshot(
    tmp_path: Path,
    *,
    read_at: datetime | None = None,
    org: dict[str, str] | None = None,
    visibility: str = "private",
) -> Path:
    stamp = _stamp(read_at or datetime.now(UTC) - timedelta(hours=1))
    scopes: dict[str, dict[str, str]] = {f"repo:{SLUG}": {}}
    if org is not None:
        scopes["org:OmniNode-ai"] = org
    path = tmp_path / "runner-variables-snapshot.json"
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "captured_at": stamp,
                "visibility": {SLUG: visibility},
                "scopes": scopes,
            }
        ),
        encoding="utf-8",
    )
    return path


LANE_MARKERS = (
    "ONEX_LANE",
    "ONEX_LANE_ID",
    "ONEX_AGENT_NAME",
    "CLAUDE_AGENT_NAME",
    "CLAUDE_SUBAGENT_NAME",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "CODEX_SANDBOX_NETWORK_DISABLED",
    "CODEX_MANAGED_BY_NPM",
)


def _run_hook(
    tmp_path: Path,
    tree: Path,
    snapshot: Path | None,
    *,
    lane: str | None = None,
    marker: str = "ONEX_LANE",
) -> subprocess.CompletedProcess[str]:
    """The hook as pre-commit runs it, with a stub gh on PATH.

    ``lane`` sets ``ONEX_LANE``; without it every lane marker is stripped, so
    the run models a host whose gh refuses but which is not a declared lane.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(STUB_GH, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GITHUB_ACTIONS", "PRRP_VARIABLES_SNAPSHOT", "GITHUB_REPOSITORY"}
        and key not in LANE_MARKERS
        and not key.endswith("LEDGER_PATH")
    }
    if lane is not None:
        env[marker] = lane
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    # The host's own published snapshot (~/.omninode/prrp/) is read when no
    # path is set (OMN-20074), so HOME is the test's directory, which holds none.
    env["HOME"] = str(tmp_path / "home")
    env["STUB_GH_LOG"] = str(tmp_path / "gh-calls.log")
    env["STUB_GH_LANE_REFUSAL"] = LANE_REFUSAL
    env["GH_TOKEN"] = "stub-session-token"
    if snapshot is not None:
        env["PRRP_VARIABLES_SNAPSHOT"] = str(snapshot)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(tree), "--repo", SLUG],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=tmp_path,
    )


def _gh_calls(tmp_path: Path) -> str:
    log = tmp_path / "gh-calls.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


# --- AC1 ---------------------------------------------------------------------


def test_runner_placement_hook_without_org_variables_read(tmp_path: Path) -> None:
    """Visibility refused, org variables 403: a fresh snapshot answers both."""
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET}),
    )
    assert result.returncode == 0, result.stderr
    assert "OK: every job in" in result.stdout
    assert f"visibility of {SLUG} is private, read from snapshot" in result.stderr
    assert "org:OmniNode-ai variables read from snapshot" in result.stderr
    calls = _gh_calls(tmp_path)
    assert f"api repos/{SLUG}" in calls, "the live read must be tried first"
    assert f"api --paginate repos/{SLUG}/actions/organization-variables" in calls
    assert "variable list --org" not in calls


# --- AC2 ---------------------------------------------------------------------


def test_runner_placement_hook_hosted_runner_still_refused(tmp_path: Path) -> None:
    """The snapshot path judges: a hosted organisation value fails the hook."""
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": HOSTED}),
    )
    assert result.returncode == 1, result.stderr
    assert "ubuntu-latest" in result.stdout + result.stderr


def test_runner_placement_hook_hosted_runner_still_refused_as_a_literal(
    tmp_path: Path,
) -> None:
    """A literal hosted pin in a private repository, visibility from the snapshot."""
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, HOSTED_LITERAL_JOB),
        _snapshot(tmp_path, org={}),
    )
    assert result.returncode == 1, result.stderr
    assert "ubuntu-latest" in result.stdout + result.stderr


# --- AC3 ---------------------------------------------------------------------


def _assert_names_remedy(output: str) -> None:
    assert "THE GATE DID NOT RUN" in output
    assert "--write-variables-snapshot" in output
    assert "onex-prrp-snapshot-publish" in output
    assert "PRRP_VARIABLES_SNAPSHOT" in output


def test_runner_placement_hook_refusal_names_remedy(tmp_path: Path) -> None:
    """No snapshot: the visibility refusal names the input and the remedy."""
    result = _run_hook(tmp_path, _tree(tmp_path, SEAM_JOB), None)
    assert result.returncode == 2
    assert f"Missing input: the visibility of {SLUG}" in result.stderr
    assert LANE_REFUSAL[:40] in result.stderr
    _assert_names_remedy(result.stderr)


def test_runner_placement_hook_refusal_names_remedy_for_a_variable(
    tmp_path: Path,
) -> None:
    """Visibility recorded, organisation scope not: the variable is named."""
    result = _run_hook(tmp_path, _tree(tmp_path, SEAM_JOB), _snapshot(tmp_path))
    assert result.returncode == 2
    assert "Missing input: OMNI_TRUSTED_CI_RUNS_ON_JSON" in result.stderr
    _assert_names_remedy(result.stderr)


def test_runner_placement_hook_refusal_names_remedy_on_a_stale_snapshot(
    tmp_path: Path,
) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(
            tmp_path,
            read_at=datetime.now(UTC) - timedelta(hours=25),
            org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET},
        ),
    )
    assert result.returncode == 2
    assert "stale" in result.stderr
    _assert_names_remedy(result.stderr)


# --- the publisher's file format --------------------------------------------


def _module():
    if "placement_gate" in sys.modules:
        return sys.modules["placement_gate"]
    spec = importlib.util.spec_from_file_location("placement_gate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["placement_gate"] = module
    spec.loader.exec_module(module)
    return module


def test_the_writer_keeps_the_shape_the_snapshot_publisher_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """onex-prrp-snapshot-publish refuses any schema but 1 and merges flat maps."""
    module = _module()

    def live(args: list[str], env_name: str = "GH_TOKEN"):
        if "--paginate" not in args and args[0] == "api":
            return subprocess.CompletedProcess(args, 0, "private\n", "")
        if "--paginate" in args:
            assert args[2] == f"repos/{SLUG}/actions/organization-variables"
            row = {"name": "OMNI_TRUSTED_CI_RUNS_ON_JSON", "value": FLEET}
            return subprocess.CompletedProcess(args, 0, json.dumps(row) + "\n", "")
        return subprocess.CompletedProcess(args, 0, "[]", "")

    monkeypatch.setattr(module, "_gh", live)
    monkeypatch.setattr(
        module, "_utcnow", lambda: datetime(2026, 10, 22, 1, 0, 0, tzinfo=UTC)
    )
    out = tmp_path / "snapshot.json"
    module.write_snapshot(SLUG, out)
    assert json.loads(out.read_text(encoding="utf-8")) == {
        "schema": 1,
        "captured_at": "2026-10-22T01:00:00Z",
        "visibility": {SLUG: "private"},
        "scopes": {
            "org:OmniNode-ai": {"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET},
            f"repo:{SLUG}": {},
        },
    }


def test_the_ci_step_and_the_paired_hook_collect_this_file() -> None:
    """AC4: the hook's tests and its CI half cannot drift apart."""
    name = Path(__file__).name
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    hooks = (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    step = next(
        line
        for line in ci.splitlines()
        if "test_private_repo_runner_placement_gate.py" in line
    )
    entry = next(
        line
        for line in hooks.splitlines()
        if "test_private_repo_runner_placement_gate.py" in line
    )
    assert name in step
    assert name in entry


# --- OMN-19998: a lane's commit consumes the snapshot with no live read ------
# Recorded case (friction class 174): the pre-commit hook read visibility and
# Actions variables from GitHub at commit time inside a lane, and the lane
# GitHub read guard refused each read. With a snapshot supplied, a lane now
# makes no gh call; freshness, coverage and placement refusals are unchanged.


def test_lane_commit_reads_snapshot_with_no_gh_call(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET}),
        lane="cloud-pfix-174",
    )
    assert result.returncode == 0, result.stderr
    assert "OK: every job in" in result.stdout
    assert f"visibility of {SLUG} is private, read from snapshot" in result.stderr
    assert "org:OmniNode-ai variables read from snapshot" in result.stderr
    assert _gh_calls(tmp_path) == "", "a lane must not attempt a GitHub read"


def test_lane_commit_hosted_value_in_snapshot_still_refused(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": HOSTED}),
        lane="cloud-pfix-174",
    )
    assert result.returncode == 1, result.stderr
    assert "ubuntu-latest" in result.stdout + result.stderr
    assert _gh_calls(tmp_path) == ""


def test_lane_commit_stale_snapshot_still_refused(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(
            tmp_path,
            read_at=datetime.now(UTC) - timedelta(hours=30),
            org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET},
        ),
        lane="cloud-pfix-174",
    )
    assert result.returncode == 2, result.stdout
    assert "is stale" in result.stderr
    assert "THE GATE DID NOT RUN" in result.stderr
    assert _gh_calls(tmp_path) == ""


def test_lane_commit_snapshot_missing_scope_still_refused(tmp_path: Path) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org=None),
        lane="cloud-pfix-174",
    )
    assert result.returncode == 2, result.stdout
    assert "does not record scope org:OmniNode-ai" in result.stderr
    assert _gh_calls(tmp_path) == ""


def test_lane_commit_without_snapshot_still_tries_live(tmp_path: Path) -> None:
    result = _run_hook(tmp_path, _tree(tmp_path, SEAM_JOB), None, lane="cloud-pfix-174")
    assert result.returncode == 2, result.stdout
    assert f"api repos/{SLUG}" in _gh_calls(tmp_path)


@pytest.mark.parametrize("marker", LANE_MARKERS)
def test_every_lane_marker_reads_snapshot_without_gh(
    tmp_path: Path, marker: str
) -> None:
    result = _run_hook(
        tmp_path,
        _tree(tmp_path, SEAM_JOB),
        _snapshot(tmp_path, org={"OMNI_TRUSTED_CI_RUNS_ON_JSON": FLEET}),
        lane="snapshot-fixture",
        marker=marker,
    )
    assert result.returncode == 0, result.stderr
    assert "OK: every job in" in result.stdout
    assert _gh_calls(tmp_path) == ""


def test_snapshot_source_policy_keeps_actions_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _module()
    monkeypatch.setenv("ONEX_LANE", "snapshot-fixture")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    calls = []

    def live(args, env_name="GH_TOKEN"):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "private\n", "")

    monkeypatch.setattr(module, "_gh", live)
    assert module.resolve_visibility(SLUG, object()) == "private"
    assert calls == [["api", f"repos/{SLUG}", "--jq", ".visibility"]]


def test_snapshot_source_policy_is_wired_to_existing_node() -> None:
    import yaml

    from omniclaude.nodes.node_lane_github_read_guard_effect.handlers.handler_lane_github_read_guard import (
        LANE_ENV_MARKERS as GUARD_MARKERS,
    )
    from omniclaude.nodes.node_lane_github_read_guard_effect.handlers.handler_runner_placement_snapshot_policy import (
        handle,
    )

    module = _module()
    assert GUARD_MARKERS == module.LANE_ENV_MARKERS
    contract = yaml.safe_load(
        (
            REPO_ROOT
            / "src/omniclaude/nodes/node_lane_github_read_guard_effect/contract.yaml"
        ).read_text()
    )
    route = next(
        entry
        for entry in contract["handler_routing"]["handlers"]
        if entry["handler"]["name"] == handle.__name__
    )
    assert route["event_model"] == {
        "name": "ModelRunnerPlacementSnapshotRequest",
        "module": "omniclaude.models.model_runner_placement_snapshot_request",
    }
    assert (
        "onex.cmd.omniclaude.runner-placement-snapshot-check.v1"
        in contract["event_bus"]["subscribe_topics"]
    )
    assert (
        "onex.evt.omniclaude.runner-placement-snapshot-checked.v1"
        in contract["event_bus"]["publish_topics"]
    )


# --- OMN-25070: the organisation variables come through the repository scope --
# GitHub has no read-only permission for organisation Actions variables, so a
# collaborator's token holds repository Variables read only. The recorded
# responses below are that permission level's: the org endpoint and
# `gh variable list --org` answer 403, the repository-scoped endpoint answers
# the shared variables. The live check under a real read-only token is the
# orchestrator's; this lane holds no such token and minted none.

REPO_VARIABLES_READ_ONLY_GH = """#!/bin/sh
echo "$*" >> "$STUB_GH_LOG"
case "$*" in
  "api repos/OmniNode-ai/fixture --jq .visibility") echo private; exit 0 ;;
  "api --paginate repos/OmniNode-ai/fixture/actions/organization-variables --jq"*)
    # Two pages, one JSON object per variable, as `gh api --paginate --jq` prints.
    printf '%s\n' "$STUB_ORG_VARIABLE_PAGE_1" "$STUB_ORG_VARIABLE_PAGE_2"
    exit 0 ;;
  "variable list --repo"*) echo "[]"; exit 0 ;;
  "variable list --org"*|"api orgs/"*|"api --paginate orgs/"*)
    echo "HTTP 403: Resource not accessible by personal access token" >&2
    exit 1 ;;
esac
echo "stub gh: unexpected call: $*" >&2
exit 1
"""


def _read_only_run(tmp_path: Path, fleet: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(REPO_VARIABLES_READ_ONLY_GH, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"GITHUB_ACTIONS", "PRRP_VARIABLES_SNAPSHOT", "GITHUB_REPOSITORY"}
        and key not in LANE_MARKERS
        and not key.endswith("LEDGER_PATH")
    }
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["HOME"] = str(tmp_path / "home")
    env["STUB_GH_LOG"] = str(tmp_path / "gh-calls.log")
    env["GH_TOKEN"] = "stub-session-token"
    env["GH_TOKEN_VARIABLES"] = "stub-repository-variables-read-only"
    env["STUB_ORG_VARIABLE_PAGE_1"] = json.dumps(
        {"name": "UNRELATED_VARIABLE", "value": "x"}
    )
    env["STUB_ORG_VARIABLE_PAGE_2"] = json.dumps(
        {"name": "OMNI_TRUSTED_CI_RUNS_ON_JSON", "value": fleet}
    )
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo-root",
            str(_tree(tmp_path, SEAM_JOB)),
            "--repo",
            SLUG,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        cwd=tmp_path,
    )


def test_org_variables_read_through_the_repository_scoped_endpoint(
    tmp_path: Path,
) -> None:
    """A repository-Variables-read-only token resolves the org seam, no snapshot."""
    result = _read_only_run(tmp_path, FLEET)
    calls = _gh_calls(tmp_path)
    assert f"api --paginate repos/{SLUG}/actions/organization-variables" in calls, calls
    assert "orgs/" not in calls and "variable list --org" not in calls, calls
    assert "variables read from snapshot" not in result.stderr, result.stderr
    assert "THE GATE DID NOT RUN" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr


def test_org_variables_repository_scope_still_refuses_a_hosted_value(
    tmp_path: Path,
) -> None:
    """Positive control: the value read through that endpoint is judged."""
    result = _read_only_run(tmp_path, '{"runs_on": ["ubuntu-latest"]}')
    assert result.returncode != 0, result.stdout

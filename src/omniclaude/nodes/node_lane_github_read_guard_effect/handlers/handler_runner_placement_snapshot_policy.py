# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Select the placement gate's read source inside a lane (OMN-19998).

The exported hook calls the same typed handler as the node's payload routing.
This module uses only the standard library and PyYAML because the exported gate
installs nothing else. It selects a source and runs the gate's `gh` reads within
the bounds the node contract declares; the placement gate validates and judges.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from importlib.resources.abc import Traversable
from pathlib import Path

import yaml

from omniclaude.models.model_runner_placement_snapshot_decision import (
    ModelRunnerPlacementSnapshotDecision,
)
from omniclaude.models.model_runner_placement_snapshot_request import (
    ModelRunnerPlacementSnapshotRequest,
)

# Kept in step with the lane GitHub-read guard and the gh shim.
LANE_ENV_MARKERS: tuple[str, ...] = (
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
LANE_SKIPPED_LIVE = (
    "live read not attempted: this is a lane, whose GitHub reads are refused"
)
PUBLISHED_SNAPSHOT_RELPATH = Path(".omninode") / "prrp" / "variables-snapshot.json"


def handle(
    request: ModelRunnerPlacementSnapshotRequest,
) -> ModelRunnerPlacementSnapshotDecision:
    """Choose the snapshot only for a lane outside Actions with one supplied."""
    return ModelRunnerPlacementSnapshotDecision(
        snapshot_only=(
            request.snapshot_supplied
            and not request.github_actions
            and any(marker in LANE_ENV_MARKERS for marker in request.lane_markers)
        )
    )


def lane_reads_snapshot_only(snapshot: object | None) -> bool:
    """Adapt process facts to the node handler without carrying environment values."""
    return handle(
        ModelRunnerPlacementSnapshotRequest(
            snapshot_supplied=snapshot is not None,
            github_actions=os.environ.get("GITHUB_ACTIONS") == "true",
            lane_markers=tuple(
                name for name in LANE_ENV_MARKERS if os.environ.get(name)
            ),
        )
    ).snapshot_only


def published_snapshot_path() -> Path | None:
    """Find the publisher's host copy outside Actions, without validating its contents."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return None
    candidate = Path.home() / PUBLISHED_SNAPSHOT_RELPATH
    return candidate if candidate.is_file() else None


def run_gh_read(
    args: list[str], env: dict[str, str], contract: Traversable
) -> subprocess.CompletedProcess[str]:
    """Run one `gh` read, reading again on a timeout (OMN-23400).

    `subprocess.run` reports a timeout by raising, which no caller's
    return-code path sees. When every attempt times out this returns a failed
    result naming the read, so each caller takes its own failed-read path:
    a snapshot or clone answer where one holds, otherwise its refusal. `contract`
    is the node contract the caller names; its `gh_read` block holds the bounds.
    """
    bounds = yaml.safe_load(contract.read_text(encoding="utf-8"))["gh_read"]
    command = ["gh", *args]
    for _attempt in range(bounds["attempts"]):
        try:
            return subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=bounds["timeout_s"],
                env=env,
            )
        except subprocess.TimeoutExpired:
            continue
    refusal = (
        f"GH_READ_TIMEOUT: `{' '.join(command)}` timed out on each of "
        f"{bounds['attempts']} attempts of {bounds['timeout_s']}s"
    )
    sys.stderr.write(f"{refusal}\n")
    return subprocess.CompletedProcess(command, 124, "", refusal)


def variables_read_command(flag: str, target: str) -> list[str]:
    """The `gh` arguments that read one Actions-variables scope (OMN-25070).

    `target` is `<owner>/<name>` for both scopes. `--org` reads the organisation
    variables through the REPOSITORY-scoped endpoint
    `repos/<owner>/<name>/actions/organization-variables`, which lists the org
    variables shared with that repository to a token holding repository
    Variables read. GitHub has no read-only permission for the organisation
    endpoint (its fine-grained permission is write-only, and the ci_cd_admin
    role also writes secrets), so `gh variable list --org` would need a role
    that can change them.
    """
    if flag == "--org":
        return [
            "api",
            "--paginate",
            f"repos/{target}/actions/organization-variables",
            "--jq",
            ".variables[] | {name, value}",
        ]
    return ["variable", "list", flag, target, "--json", "name,value"]


def parse_variables(flag: str, stdout: str) -> dict[str, str]:
    """Name to value from `variables_read_command`'s output.

    The org read prints one JSON object per variable (`--paginate --jq`); the
    repo read prints one JSON list.
    """
    if flag == "--org":
        items = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    else:
        items = json.loads(stdout or "[]")
    return {item["name"]: item["value"] for item in items}

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The direct-model-call gate passes on this tree and refuses the three bypasses."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from omnibase_core.validators.no_unguarded_git_subprocess import (
    scrub_git_location_env,
)

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
BASELINE = REPO / ".onex_ratchets/direct_model_call_baseline.yaml"
RUNTIME = (
    "omnibase_core.nodes.node_direct_model_call_check_effect.runtime_direct_model_call"
)
PLANTED = (
    "import httpx\n\n\n"
    "def ask(url: str) -> None:\n"
    '    httpx.post(f"{url}/v1/chat/completions", json={"messages": []})\n'
)


def _gate(repo: Path, baseline: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            RUNTIME,
            "--repo",
            "omniclaude",
            "--repo-root",
            str(repo),
            "--baseline",
            str(baseline),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=scrub_git_location_env(os.environ),
    )


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    (tree / "src/omniclaude").mkdir(parents=True)
    subprocess.run(
        ["git", "init", "-q", str(tree)],
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    return tree


def test_no_baseline_entry_is_expired() -> None:
    entries = yaml.safe_load(BASELINE.read_text(encoding="utf-8"))["entries"] or []
    today = dt.datetime.now(dt.UTC).date()
    assert [
        e for e in entries if dt.date.fromisoformat(str(e["expires"])) < today
    ] == []


def test_the_gate_passes_on_this_tree() -> None:
    # A removed script or module, or a moved call, that is put back as a direct
    # call is a finding in the real tree, so this test fails.
    result = _gate(REPO, BASELINE)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("planted", [True, False])
def test_the_gate_refuses_a_planted_direct_call(tmp_path: Path, planted: bool) -> None:
    tree = _tree(tmp_path)
    (tree / "src/omniclaude/x.py").write_text(
        PLANTED if planted else "X = 1\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-C", str(tree), "add", "-A"],
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    empty = tmp_path / "baseline.yaml"
    empty.write_text("schema_version: 1\nentries: []\n", encoding="utf-8")
    result = _gate(tree, empty)
    assert result.returncode == (1 if planted else 0), result.stdout + result.stderr


def test_the_gate_refuses_an_expired_entry(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    (tree / "src/omniclaude/x.py").write_text(PLANTED, encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tree), "add", "-A"],
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    baseline = tmp_path / "baseline.yaml"
    baseline.write_text(
        "schema_version: 1\nentries:\n"
        "  - path: src/omniclaude/x.py\n    kind: http\n    symbol: ask\n"
        "    target: http\n    ticket: OMN-20295\n    expires: '2000-01-01'\n",
        encoding="utf-8",
    )
    result = _gate(tree, baseline)
    assert result.returncode == 1
    assert "expired" in result.stdout + result.stderr


def test_the_gate_refuses_a_later_expiry_than_the_base_carries(tmp_path: Path) -> None:
    tree = _tree(tmp_path)
    (tree / "src/omniclaude/x.py").write_text(PLANTED, encoding="utf-8")
    baseline = tree / "baseline.yaml"
    entry = (
        "schema_version: 1\nentries:\n"
        "  - path: src/omniclaude/x.py\n    kind: http\n    symbol: ask\n"
        "    target: http\n    ticket: OMN-20295\n    expires: '{}'\n"
    )
    git = [
        "git",
        "-C",
        str(tree),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
    ]
    baseline.write_text(entry.format("2999-01-01"), encoding="utf-8")
    subprocess.run(
        [*git, "add", "-A"], check=True, env=scrub_git_location_env(os.environ)
    )
    subprocess.run(
        [*git, "commit", "-q", "--no-gpg-sign", "-m", "base"],
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    baseline.write_text(entry.format("2999-12-31"), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            RUNTIME,
            "--repo",
            "omniclaude",
            "--repo-root",
            str(tree),
            "--baseline",
            "baseline.yaml",
            "--base",
            "HEAD",
        ],
        cwd=tree,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        env=scrub_git_location_env(os.environ),
    )
    assert result.returncode == 1, result.stdout + result.stderr


def test_the_hook_runs_the_locked_core() -> None:
    # The policy ships with omnibase_core: the hook must judge with the locked
    # package, the one these tests import, and not with its repo block's rev.
    config = yaml.safe_load(
        (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    entries = [
        hook["entry"]
        for repo in config["repos"]
        for hook in repo.get("hooks", [])
        if hook.get("id") == "check-direct-model-call"
    ]
    assert len(entries) == 1
    assert f"uv-run-worktree-safe.sh python -m {RUNTIME}" in entries[0]


@pytest.mark.parametrize(
    ("relative", "source"),
    [
        (
            "src/omniclaude/nodes/node_local_llm_inference_effect/backends/backend_vllm.py",
            PLANTED,
        ),
        ("plugins/onex/hooks/lib/route_via_events_wrapper.py", PLANTED),
        (
            "plugins/onex/skills/_bin/lab-onboarding.sh",
            '#!/usr/bin/env bash\nclaude -p "answer"\n',
        ),
        ("scripts/headless-merge-sweep.sh", '#!/usr/bin/env bash\nclaude -p "x"\n'),
    ],
)
def test_a_direct_call_in_a_product_or_moved_file_is_refused(
    tmp_path: Path, relative: str, source: str
) -> None:
    # A moved place, and a file that holds a named single-site read exemption:
    # neither file is exempt, so a model call planted there is refused.
    tree = _tree(tmp_path)
    (tree / relative).parent.mkdir(parents=True, exist_ok=True)
    (tree / relative).write_text(source, encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tree), "add", "-A"],
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    empty = tmp_path / "baseline.yaml"
    empty.write_text("schema_version: 1\nentries: []\n", encoding="utf-8")
    result = _gate(tree, empty)
    assert result.returncode == 1, result.stdout + result.stderr
    assert relative in result.stdout + result.stderr

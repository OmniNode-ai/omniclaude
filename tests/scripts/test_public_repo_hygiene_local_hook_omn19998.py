# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""omniclaude runs its own enforced hygiene classes locally (OMN-19998).

omniclaude ships the public-repo hygiene gate (OMN-18014) and is governed by
it like every other shipped repository: the required CI context
``public-repo-hygiene / public-repo-hygiene`` comes from the reusable workflow
in this checkout, and the local twin is declared in ``.pre-commit-config.yaml``.
The local hook must run the exported command without overriding the repository's
enforced classes or scope, or the local and CI verdicts diverge.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

import yaml
from omnibase_core.validators.no_unguarded_git_subprocess import (
    scrub_git_location_env,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPORTED = REPO_ROOT / ".pre-commit-hooks.yaml"
LOCAL = REPO_ROOT / ".pre-commit-config.yaml"
CALLER = REPO_ROOT / ".github" / "workflows" / "public-repo-hygiene.yml"
POLICY = REPO_ROOT / ".public-repo-hygiene.yaml"


def _exported_hook() -> dict[str, Any]:
    hooks = yaml.safe_load(EXPORTED.read_text(encoding="utf-8"))
    return next(h for h in hooks if h["id"] == "public-repo-hygiene")


def _local_hooks() -> list[dict[str, Any]]:
    config = yaml.safe_load(LOCAL.read_text(encoding="utf-8"))
    return [
        hook
        for repo in config["repos"]
        if repo.get("repo") == "local"
        for hook in repo.get("hooks", [])
        if hook.get("id") == "public-repo-hygiene"
    ]


def _gate_command(entry: str) -> str:
    """The gate command the local entry runs, after its guards."""
    script = shlex.split(entry)[2]
    return script.rsplit("; python3 ", 1)[1].split("; rc=")[0]


def test_local_hook_runs_the_exported_hooks_command() -> None:
    local = _local_hooks()
    assert len(local) == 1, "exactly one local public-repo-hygiene hook is declared"
    exported = _exported_hook()["entry"]
    handler = "src/omniclaude/nodes/node_validate_skills_compute/handlers/handler_public_repo_hygiene_local_hook.py"
    assert exported.startswith(handler + " ")
    gate = "scripts/public_repo_hygiene_gate.py "
    assert _gate_command(local[0]["entry"]).removeprefix(gate) == exported.removeprefix(
        handler + " "
    )


def test_local_hook_skips_only_an_empty_index_without_a_vocabulary() -> None:
    entry = _local_hooks()[0]["entry"]
    assert entry.startswith("bash -c ")
    script = shlex.split(entry)[2]
    guard, _, rest = script.partition("; then exit 0; fi; ")
    assert guard == (
        'if [ -z "${OMNI_HYGIENE_VOCAB_PATH:-}" ] && git diff --cached --quiet'
    )
    assert (
        "python3 scripts/public_repo_hygiene_gate.py --repo-root . --diff-staged"
        in rest
    )
    assert rest.endswith('; rc=$?; rm -rf "${d:-}"; exit $rc')


def test_local_hook_is_not_narrowed() -> None:
    hook = _local_hooks()[0]
    assert hook["always_run"] is True
    assert hook["pass_filenames"] is False
    assert "files" not in hook
    assert "exclude" not in hook
    assert "pre-commit" in hook["stages"]


def test_local_hook_leaves_the_verdict_to_repository_policy() -> None:
    arguments = {
        arg.split("=", 1)[0]
        for arg in shlex.split(_gate_command(_local_hooks()[0]["entry"]))
    }
    assert "--mode" not in arguments
    assert "--only-classes" not in arguments
    assert "--enforce-scope" not in arguments


def test_repository_policy_enforces_private_repo_names_on_added_lines() -> None:
    policy = yaml.safe_load(POLICY.read_text(encoding="utf-8"))
    assert policy["enforce_scope"] == "added-lines"
    assert isinstance(policy["enforce_classes"], list)
    assert policy["enforce_classes"]
    assert "private-repo-name" in policy["enforce_classes"]


def test_caller_runs_the_reusable_in_this_checkout_so_the_context_is_produced() -> None:
    caller = yaml.safe_load(CALLER.read_text(encoding="utf-8"))
    job = caller["jobs"]["public-repo-hygiene"]
    assert job["uses"] == "./.github/workflows/public-repo-hygiene-reusable.yml"


# ---------------------------------------------------------------------------
# No private vocabulary (an outside contributor). Run the real entry.
# ---------------------------------------------------------------------------

POLICY_TEXT = """
mode: enforce
enforce_classes:
  - "private-repo-name"
  - "lab-config"
  - "person-name"
  - "private-network"
enforce_scope: added-lines
allowed_top_level:
  - "src"
  - ".public-repo-hygiene.yaml"
  - ".public-repo-hygiene-suppressions.yaml"
"""
# Synthetic vocabulary: no real name anywhere.
SYNTHETIC_VOCAB = """
schema_version: 1
private_repo_names_resolved_at: 2999-01-01T00:00:00Z
private_repo_cache_max_age_days: 3650
private_repo_names:
  - "synthetic_private_repo"
internal_kb_prose:
  - "synthetic\\s+internal\\s+prose"
host_nicknames:
  - "synthetic-host-nick"
machine_path_patterns:
  - "synthetic_worktrees/"
person_names:
  - "syntheticpersonhandle"
"""
SYNTHETIC_LAB = 'schema_version: 1\nlab_lane_ids:\n  - "synthetic-lane-id"\n'
LAN_ADDRESS = "192." + "168.1.5"


def _contributor_repo(tmp_path: Path, content: str) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    (root / ".public-repo-hygiene.yaml").write_text(POLICY_TEXT, encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "x.txt").write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q"],
        cwd=root,
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    subprocess.run(
        ["git", "add", "-A", "-f"],
        cwd=root,
        check=True,
        env=scrub_git_location_env(os.environ),
    )
    return root


def _run_entry(root: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env = scrub_git_location_env(os.environ)
    for key in ("OMNI_HYGIENE_VOCAB_PATH", "CI", "GITHUB_ACTIONS"):
        env.pop(key, None)
    env.update(extra)
    script = shlex.split(_local_hooks()[0]["entry"])[2]
    # The gate is run from this checkout: copying it into the fixture would make
    # the fixture tree scan the gate's own detector literals.
    script = script.replace(
        "python3 scripts/public_repo_hygiene_gate.py",
        f"python3 {REPO_ROOT / 'scripts' / 'public_repo_hygiene_gate.py'}",
    )
    return subprocess.run(
        ["bash", "-c", script],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_local_hook_without_vocabulary_passes_a_clean_change_with_a_notice(
    tmp_path: Path,
) -> None:
    result = _run_entry(_contributor_repo(tmp_path, "hello\n"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CI runs them" in result.stderr


def test_local_hook_without_vocabulary_still_runs_the_shape_classes(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, f"HOST = '{LAN_ADDRESS}'\n")
    result = _run_entry(root)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "private-network" in result.stdout


def test_ci_environment_without_vocabulary_still_fails_closed(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, "hello\n")
    for marker in ("CI", "GITHUB_ACTIONS"):
        result = _run_entry(root, **{marker: "true"})
        assert result.returncode == 2, result.stdout + result.stderr
        assert "THE GATE DID NOT RUN" in result.stderr


def test_the_gate_itself_without_vocabulary_still_fails_closed(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, "hello\n")
    env = scrub_git_location_env(os.environ)
    for key in ("OMNI_HYGIENE_VOCAB_PATH", "CI", "GITHUB_ACTIONS"):
        env.pop(key, None)
    result = subprocess.run(
        [
            "python3",
            str(REPO_ROOT / "scripts" / "public_repo_hygiene_gate.py"),
            "--repo-root",
            ".",
            "--diff-staged",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 2, result.stdout + result.stderr


def test_local_hook_with_a_vocabulary_still_refuses_a_private_name(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, "contact syntheticpersonhandle\n")
    vocab_dir = tmp_path / "vocab"
    vocab_dir.mkdir()
    (vocab_dir / "public_repo_hygiene_vocabulary.yaml").write_text(
        SYNTHETIC_VOCAB, encoding="utf-8"
    )
    (vocab_dir / "public_repo_hygiene_lab_vocabulary.yaml").write_text(
        SYNTHETIC_LAB, encoding="utf-8"
    )
    result = _run_entry(
        root,
        OMNI_HYGIENE_VOCAB_PATH=str(vocab_dir / "public_repo_hygiene_vocabulary.yaml"),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "person-name" in result.stdout
    assert "CI runs them" not in result.stderr


# ---------------------------------------------------------------------------
# The exported hook, run the way pre-commit runs a ``language: script`` hook
# from a consumer repository: the entry's script resolves inside the hook
# repository, the working directory is the consumer's root.
# ---------------------------------------------------------------------------


def _run_exported(root: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    hook = _exported_hook()
    assert hook["language"] == "script"
    command = shlex.split(hook["entry"])
    command[0] = str(REPO_ROOT / command[0])
    env = scrub_git_location_env(os.environ)
    for key in ("OMNI_HYGIENE_VOCAB_PATH", "CI", "GITHUB_ACTIONS"):
        env.pop(key, None)
    env.update(extra)
    return subprocess.run(
        command, cwd=root, env=env, capture_output=True, text=True, check=False
    )


def test_exported_hook_without_vocabulary_passes_a_clean_change_with_a_notice(
    tmp_path: Path,
) -> None:
    result = _run_exported(_contributor_repo(tmp_path, "hello\n"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CI runs them" in result.stderr


def test_exported_hook_without_vocabulary_still_runs_the_shape_classes(
    tmp_path: Path,
) -> None:
    result = _run_exported(_contributor_repo(tmp_path, f"HOST = '{LAN_ADDRESS}'\n"))
    assert result.returncode == 1, result.stdout + result.stderr
    assert "private-network" in result.stdout


def test_exported_hook_in_ci_without_vocabulary_still_fails_closed(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, "hello\n")
    for marker in ("CI", "GITHUB_ACTIONS"):
        result = _run_exported(root, **{marker: "true"})
        assert result.returncode == 2, result.stdout + result.stderr
        assert "THE GATE DID NOT RUN" in result.stderr


def test_exported_hook_with_a_vocabulary_still_refuses_a_private_name(
    tmp_path: Path,
) -> None:
    root = _contributor_repo(tmp_path, "contact syntheticpersonhandle\n")
    vocab_dir = tmp_path / "vocab"
    vocab_dir.mkdir()
    (vocab_dir / "public_repo_hygiene_vocabulary.yaml").write_text(
        SYNTHETIC_VOCAB, encoding="utf-8"
    )
    (vocab_dir / "public_repo_hygiene_lab_vocabulary.yaml").write_text(
        SYNTHETIC_LAB, encoding="utf-8"
    )
    result = _run_exported(
        root,
        OMNI_HYGIENE_VOCAB_PATH=str(vocab_dir / "public_repo_hygiene_vocabulary.yaml"),
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "person-name" in result.stdout
    assert "CI runs them" not in result.stderr

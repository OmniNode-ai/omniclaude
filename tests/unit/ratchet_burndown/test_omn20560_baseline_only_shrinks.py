# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""No baseline under ``.onex_ratchets`` gains entries over its parent (OMN-20560 AC3).

The base is ``ONEX_BASELINE_BASE`` when set. CI sets ``HEAD^1``, which on a pull
request, a merge group and a push is the commit the change lands on, so the
comparison is the merge commit against its parent. The pre-commit hook sets
``HEAD``, which compares the change being committed. A set base that does not
resolve fails. Unset, the base is ``HEAD^1``, or ``HEAD`` in a depth-1 clone,
where only uncommitted growth can be seen; the CI step is the blocking read.

A baseline with no copy on the base is a new ratchet and has nothing to grow
from. A deleted baseline has shrunk to nothing.
"""

from __future__ import annotations

import os
import pathlib
import subprocess

import pytest
import yaml
from omnibase_core.validators.no_unguarded_git_subprocess import scrub_git_location_env

pytestmark = pytest.mark.unit

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
RATCHET_DIR = ".onex_ratchets"


def _git(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    # A hook exports GIT_DIR and friends, which would override ``-C``.
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
        env=scrub_git_location_env(os.environ),
    )


def _resolves(root: pathlib.Path, ref: str) -> bool:
    return (
        _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode
        == 0
    )


def _entry_count(name: str, text: str) -> int:
    if name.endswith(".txt"):
        return sum(
            1
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    if name.endswith((".yaml", ".yml")):
        data = yaml.safe_load(text) or {}
        assert isinstance(data, dict), f"{name}: baseline is not a mapping"
        nested = [key for key, value in data.items() if isinstance(value, dict)]
        assert not nested, f"{name}: cannot count entries under {nested}"
        return sum(len(value) for value in data.values() if isinstance(value, list))
    raise AssertionError(f"{name}: unknown baseline format, cannot count entries")


def grown_baselines(root: pathlib.Path, base: str) -> list[str]:
    """One line per baseline holding more entries than its copy at ``base``."""
    assert _resolves(root, base), f"base {base!r} does not resolve in {root}"
    grown = []
    for path in sorted((root / RATCHET_DIR).iterdir()):
        rel = f"{RATCHET_DIR}/{path.name}"
        if _git(root, "cat-file", "-e", f"{base}:{rel}").returncode != 0:
            continue
        before_text = _git(root, "show", f"{base}:{rel}")
        assert before_text.returncode == 0, before_text.stderr
        before = _entry_count(path.name, before_text.stdout)
        after = _entry_count(path.name, path.read_text(encoding="utf-8"))
        if after > before:
            grown.append(f"{rel}: {before} -> {after} entries")
    return grown


def test_repo_baseline_only_shrinks() -> None:
    base = os.environ.get("ONEX_BASELINE_BASE") or (
        "HEAD^1" if _resolves(REPO_ROOT, "HEAD^1") else "HEAD"
    )
    assert grown_baselines(REPO_ROOT, base) == []


def _repo(root: pathlib.Path, files: dict[str, str]) -> None:
    (root / RATCHET_DIR).mkdir()
    for name, text in files.items():
        (root / RATCHET_DIR / name).write_text(text, encoding="utf-8")
    for args in (
        ("init", "-q"),
        ("add", "-A"),
        (
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "base",
        ),
    ):
        done = _git(root, *args)
        assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(
    ("name", "before", "after"),
    [
        ("planted.txt", "# h\na\n", "# h\na\nb\n"),
        ("planted.yaml", "allowlist:\n  - a\n", "allowlist:\n  - a\n  - b\n"),
    ],
)
def test_baseline_only_shrinks_refuses_planted_growth(
    tmp_path: pathlib.Path, name: str, before: str, after: str
) -> None:
    _repo(tmp_path, {name: before})
    (tmp_path / RATCHET_DIR / name).write_text(after, encoding="utf-8")
    assert grown_baselines(tmp_path, "HEAD") == [
        f"{RATCHET_DIR}/{name}: 1 -> 2 entries"
    ]


def test_baseline_only_shrinks_accepts_shrink_deletion_and_new_file(
    tmp_path: pathlib.Path,
) -> None:
    _repo(tmp_path, {"kept.txt": "a\nb\n", "gone.txt": "a\n"})
    (tmp_path / RATCHET_DIR / "kept.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / RATCHET_DIR / "gone.txt").unlink()
    (tmp_path / RATCHET_DIR / "new.txt").write_text("a\n", encoding="utf-8")
    assert grown_baselines(tmp_path, "HEAD") == []


def test_baseline_only_shrinks_fails_on_an_unresolvable_base(
    tmp_path: pathlib.Path,
) -> None:
    _repo(tmp_path, {"kept.txt": "a\n"})
    with pytest.raises(AssertionError, match="does not resolve"):
        grown_baselines(tmp_path, "HEAD^1")


def test_ci_and_pre_commit_run_the_baseline_check() -> None:
    """The check refuses nothing unless CI and the commit hook run it."""
    this_file = pathlib.Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
    workflow = yaml.safe_load(
        (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    ci_steps = [
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", [])
        if this_file in step.get("run", "")
    ]
    assert [step["env"]["ONEX_BASELINE_BASE"] for step in ci_steps] == ["HEAD^1"]

    config = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hooks = [
        hook
        for repo in config["repos"]
        for hook in repo["hooks"]
        if this_file in hook.get("entry", "")
    ]
    assert len(hooks) == 1
    assert "ONEX_BASELINE_BASE=HEAD " in hooks[0]["entry"]

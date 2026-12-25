# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The repaired check commands run their checker and keep its exit code (OMN-28355)."""

import ast
import importlib.util
import os
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_claude_steps_run_hook_target() -> None:
    config: dict[str, Any] = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    hook_entry: str | None = None
    for repo in config.get("repos", []):
        for hook in repo.get("hooks", []):
            if hook.get("id") == "normalization-symmetry":
                hook_entry = hook.get("entry", "")
                break
        if hook_entry is not None:
            break

    assert hook_entry is not None, (
        "Hook 'normalization-symmetry' not found in .pre-commit-config.yaml"
    )

    tokens = shlex.split(hook_entry)

    module_name: str | None = None
    for i, token in enumerate(tokens):
        if token == "-m" and i + 1 < len(tokens):
            module_name = tokens[i + 1]
            break

    assert module_name is not None, "No '-m' flag found in hook entry"

    spec = importlib.util.find_spec(module_name)
    assert spec is not None, (
        f"Module '{module_name}' not found via importlib.util.find_spec"
    )
    assert spec.origin is not None, f"Module '{module_name}' has no origin"

    source = Path(spec.origin).read_text(encoding="utf-8")
    tree = ast.parse(source)

    has_main_guard = False
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.If):
            test = node.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "__main__"
            ):
                has_main_guard = True
                break

    assert has_main_guard, (
        f"Module '{module_name}' does not have a top-level "
        f'if __name__ == "__main__": block'
    )
    assert "src" in tokens, f"'src' not found in hook entry tokens: {tokens}"


@pytest.mark.unit
def test_claude_steps_run_type_check_keeps_exit_code(tmp_path: Path) -> None:
    workflow: dict[str, Any] = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )

    run_script: str | None = None
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            if step.get("name") == "Mypy type checking":
                run_script = step.get("run", "")
                break
        if run_script is not None:
            break

    assert run_script is not None, "Step 'Mypy type checking' not found in ci.yml"

    # Create stub uv executable
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub_uv = bin_dir / "uv"
    stub_uv.write_text(
        '#!/usr/bin/env bash\necho "${STUB_OUTPUT}"\nexit ${STUB_EXIT}\n'
    )
    stub_uv.chmod(stub_uv.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Write the run script to a file
    script_file = tmp_path / "run_script.sh"
    script_file.write_text(run_script)

    def run_step(output: str, exit_code: int) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "STUB_OUTPUT": output,
            "STUB_EXIT": str(exit_code),
        }
        return subprocess.run(
            ["bash", "-e", str(script_file)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    died = run_step("", 2)
    assert died.returncode == 2, (died.stdout, died.stderr)

    clean = run_step("Success: no issues found", 0)
    assert clean.returncode == 0, (clean.stdout, clean.stderr)
    assert "MyPy Summary: 0 type errors found" in clean.stdout
    assert clean.stderr == ""

    reported = run_step("a.py:1: error: bad", 0)
    assert reported.returncode != 0, (reported.stdout, reported.stderr)

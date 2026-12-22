# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-23400: a timed-out gh read is retried and then ends in a typed refusal."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "private_repo_runner_placement_gate.py"
SLUG = "OmniNode-ai/fixture"
USES = f"{SLUG}/.github/workflows/x.yml@{'a' * 40}"


def _load() -> Any:
    name = "placement_gate_read_timeout_module"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


GATE = _load()


class _Gh:
    """Times out `failures` times, then answers `public`."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def __call__(
        self, argv: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        assert argv[0] == "gh"
        self.calls += 1
        if self.calls <= self.failures:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, "public\n", "")


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> _Gh:
    for name in GATE.LANE_ENV_MARKERS:
        monkeypatch.delenv(name, raising=False)
    fake = _Gh(failures=10**6)
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def test_a_read_that_times_out_once_is_read_again(gh: _Gh) -> None:
    gh.failures = 1
    assert GATE.resolve_visibility(SLUG) == "public"
    assert gh.calls == 2


def test_visibility_ends_in_a_refusal_naming_the_read(gh: _Gh) -> None:
    with pytest.raises(GATE.GateError) as refusal:
        GATE.resolve_visibility(SLUG)
    assert gh.calls == 3
    assert "GH_READ_TIMEOUT" in str(refusal.value)
    assert f"gh api repos/{SLUG}" in str(refusal.value)


def test_variables_end_in_a_refusal_naming_the_read(gh: _Gh) -> None:
    with pytest.raises(GATE.GateError) as refusal:
        GATE.Variables(SLUG).get("SOME_VARIABLE")
    assert gh.calls == 3
    assert "GH_READ_TIMEOUT" in str(refusal.value)
    assert "gh variable list" in str(refusal.value)


def test_called_workflow_ends_in_a_refusal_naming_the_read(
    gh: _Gh, tmp_path: Path
) -> None:
    with pytest.raises(GATE.GateError) as refusal:
        GATE.CalledWorkflows(tmp_path, clone_roots=[]).source(USES)
    assert gh.calls == 3
    assert "GH_READ_TIMEOUT" in str(refusal.value)


def test_branch_list_stays_pessimistic_and_says_why(
    gh: _Gh, capsys: pytest.CaptureFixture[str]
) -> None:
    assert GATE.RefNames(SLUG).could_match({"dev"}) is True
    assert gh.calls == 3
    assert f"repos/{SLUG}/branches" in capsys.readouterr().err

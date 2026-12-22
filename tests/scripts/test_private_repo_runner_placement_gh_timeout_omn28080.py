# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-28080: a stalled `gh` read must not crash the placement gate.

`_gh` gave one GitHub read 30 seconds and let `subprocess.TimeoutExpired`
escape, so a single slow read turned a required check red with a traceback that
carries no verdict. The read is retried a bounded number of times; a read that
still stalls is returned as a FAILED read, so every caller's existing
fail-closed handling applies and nothing passes that did not before.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "private_repo_runner_placement_gate.py"


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    name = "placement_gate_omn28080"
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _runner(stalls: int, calls: list[list[str]]) -> object:
    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if len(calls) <= stalls:
            raise subprocess.TimeoutExpired(cmd, 30)
        return subprocess.CompletedProcess(cmd, 0, "private\n", "")

    return run


@pytest.mark.unit
def test_one_stalled_read_is_retried(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(gate.subprocess, "run", _runner(1, calls))

    result = gate._gh(["api", "repos/o/r"])

    assert result.returncode == 0
    assert result.stdout == "private\n"
    assert len(calls) == 2


@pytest.mark.unit
def test_a_read_that_keeps_stalling_is_a_failed_read(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(gate.subprocess, "run", _runner(99, calls))

    result = gate._gh(["api", "repos/o/r"])

    assert result.returncode != 0
    assert "timed out" in result.stderr
    assert len(calls) == 3


@pytest.mark.unit
def test_a_stalled_visibility_read_refuses_instead_of_passing(
    gate: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate.subprocess, "run", _runner(99, []))
    monkeypatch.setattr(gate, "lane_reads_snapshot_only", lambda _snapshot: False)

    with pytest.raises(gate.GateError, match="THE GATE DID NOT RUN"):
        gate.resolve_visibility("o/r")

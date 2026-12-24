# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The additive rows of the pinned release, with an empty list and a timeout (OMN-22016).

AC3 and AC5, driven through the ``onex-claude-code-hook`` entry of the omnimarket release
this repository pins, which is the one a session's hooks run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from omnimarket.nodes.node_claude_code_hook_adapter_effect.models import (
    ModelReceiptEvent,
)

from tests.hooks.additive_rows_support_omn22016 import (
    BUDGETS_MS,
    ROWS,
    OrchestratorClient,
    enabled_orchestrator,
    journal_records,
    run_hook,
    write_routing,
)

pytestmark = pytest.mark.unit

SENTINEL = "SENTINEL-TC11-unit-package-text"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A session directory inside a workspace registry, and the miss journal."""
    cwd = tmp_path / "workspace" / "omniclaude"
    cwd.mkdir(parents=True)
    journal = tmp_path / "journal"
    write_routing(tmp_path / "routing.yaml")
    monkeypatch.setenv("OMNI_HOME", str(cwd.parent))
    monkeypatch.setenv("ONEX_HOOK_EMIT_JOURNAL_DIR", str(journal))
    monkeypatch.setenv("TASK_CLASS_CONTRACT_PATH", str(tmp_path / "routing.yaml"))
    return cwd, journal


@pytest.mark.parametrize("row", ROWS)
def test_additive_list_empty_prints_nothing(row: str, world: tuple[Path, Path]) -> None:
    cwd, journal = world
    client = OrchestratorClient(enabled_orchestrator(SENTINEL))

    code, out, _ = run_hook(row, client, cwd)

    assert (code, out) == (0, "")
    assert "additionalContext" not in out
    assert len(client.deadlines_ms) == 1  # the call was made and answered none
    assert journal_records(journal) == []  # none is not a miss


def test_additive_list_empty_control_a_named_profile_prints(
    world: tuple[Path, Path],
) -> None:
    cwd, _ = world
    client = OrchestratorClient(enabled_orchestrator(SENTINEL, "session_start"))

    code, out, _ = run_hook("session_start", client, cwd)

    assert code == 0
    assert "additionalContext" in out
    assert SENTINEL in out


class _PartialThenSilent:
    """Returns one chunk of a two-chunk package and nothing else before the deadline."""

    def __init__(self) -> None:
        self.deadlines_ms: list[int] = []

    def publish_and_await(self, **kwargs: Any) -> tuple[Any, ...]:
        self.deadlines_ms.append(kwargs["deadline_ms"])
        chunk = {"record_id": "r1", "chunk_index": 0, "chunk_total": 2}
        return (ModelReceiptEvent(topic="t", payload=chunk | {"data": SENTINEL}),)


@pytest.mark.parametrize("row", ROWS)
def test_additive_forced_timeout_prints_nothing_and_journals_one_miss(
    row: str, world: tuple[Path, Path]
) -> None:
    cwd, journal = world
    client = _PartialThenSilent()

    code, out, _ = run_hook(row, client, cwd)

    assert (code, out) == (0, "")
    # The wait handed to the bus is what bounds the exit: never more than the budget.
    (deadline_ms,) = client.deadlines_ms
    assert 0 < deadline_ms <= BUDGETS_MS[row]
    (record,) = journal_records(journal)
    assert record["event_type"] == "additive.miss"
    assert set(record["payload"]) == {"profile", "reason", "elapsed_ms"}
    assert record["payload"]["profile"] == row
    assert record["payload"]["reason"] == "timeout"

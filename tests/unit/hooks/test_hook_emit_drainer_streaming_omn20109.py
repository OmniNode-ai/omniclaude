# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The drainer's legacy-journal migration streams the journal (OMN-20109).

Measured 2026-12-02: a 603k-record journal made ``migrate_legacy_journal``
parse every file before the first publish (16 minutes, 4.5 GB RSS). It must
hold one record at a time, and the drain loop must only look at the head it is
about to publish.
"""

from __future__ import annotations

import importlib
import sys
import tracemalloc
from pathlib import Path

import pytest

_LIB_DIR = Path(__file__).resolve().parents[3] / "plugins/onex/hooks/lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

drainer = importlib.import_module("hook_emit_drainer")
journal = importlib.import_module("hook_emit_journal")
legacy_migration = importlib.import_module(
    "omniclaude.nodes.node_hook_refusal_record_effect.handlers.handler_journal_legacy_migration"
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("hook_lane_overlay")]

LEGACY = "onex.evt.omniclaude.tool-executed.v1"
ENTRIES = 3000
PAYLOAD_BYTES = 4000


def _seed(jdir: Path, count: int) -> None:
    blob = "x" * PAYLOAD_BYTES
    for i in range(count):
        journal.append(
            jdir,
            event_type="tool.executed" if i % 2 else LEGACY,
            payload={"blob": blob, "i": i},
            correlation_id="s",
        )


def test_migration_memory_is_flat_over_a_large_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jdir = tmp_path / "journal"
    jdir.mkdir()
    _seed(jdir, ENTRIES)
    monkeypatch.setattr(
        drainer, "_legacy_topic_to_semantic_event", lambda: {LEGACY: "tool.executed"}
    )

    tracemalloc.start()
    try:
        migrated, quarantined = drainer.migrate_legacy_journal(jdir)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (migrated, quarantined) == (ENTRIES // 2, 0)
    # Parsing the whole journal holds ENTRIES * PAYLOAD_BYTES (~12 MB) at once.
    assert peak < 2_000_000, f"peak {peak} bytes: the journal is not streamed"


def test_head_window_migrates_only_the_oldest_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jdir = tmp_path / "journal"
    jdir.mkdir()
    for _ in range(50):
        journal.append(jdir, event_type=LEGACY, payload={}, correlation_id="s")
    monkeypatch.setattr(
        drainer, "_legacy_topic_to_semantic_event", lambda: {LEGACY: "tool.executed"}
    )

    assert drainer.migrate_legacy_journal(jdir, limit=10) == (10, 0)
    pending = journal.list_pending(jdir)
    assert [e.record.event_type for e in pending[:10]] == ["tool.executed"] * 10
    assert {e.record.event_type for e in pending[10:]} == {LEGACY}


def test_head_migration_refills_the_window_after_a_quarantine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jdir = tmp_path / "journal"
    jdir.mkdir()
    for _ in range(3):
        journal.append(
            jdir, event_type="onex.evt.retired.v1", payload={}, correlation_id="s"
        )
    for _ in range(5):
        journal.append(jdir, event_type=LEGACY, payload={}, correlation_id="s")
    monkeypatch.setattr(
        drainer, "_legacy_topic_to_semantic_event", lambda: {LEGACY: "tool.executed"}
    )

    assert legacy_migration.migrate_head(drainer.migrate_legacy_journal, jdir, 4) == (
        4,
        3,
    )
    head = journal.list_pending(jdir, limit=4)
    assert [e.record.event_type for e in head] == ["tool.executed"] * 4

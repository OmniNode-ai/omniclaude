# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A broker ACL refusal is dead-lettered and alarmed once (OMN-23976 AC4).

The publish handler reports an ACL refusal as ``published=False`` with
``quarantined_count`` above zero; an unreachable broker reports zero. These
tests drive the real ``_Emitter`` with that handler result, so the drainer is
judged on what it does with the verdict and not on a stand-in's boolean.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("hook_lane_overlay")]

_LIB_DIR = Path(__file__).resolve().parents[3] / "plugins" / "onex" / "hooks" / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

drainer = importlib.import_module("hook_emit_drainer")
journal = importlib.import_module("hook_emit_journal")

_REFUSED = "pr.state.observed"


class _Request:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)


class _Handler:
    """Refuses the ``refused`` classes by ACL, or every class by being unreachable."""

    def __init__(self, *refused: str, unreachable: bool = False) -> None:
        self.refused = set(refused)
        self.unreachable = unreachable
        self.published: list[str] = []

    def handle(self, request: _Request) -> SimpleNamespace:
        event_type = str(request.__dict__["event_type"])
        if self.unreachable:
            return SimpleNamespace(published=False, quarantined_count=0)
        if event_type in self.refused:
            return SimpleNamespace(published=False, quarantined_count=1)
        self.published.append(event_type)
        return SimpleNamespace(published=True, quarantined_count=0)


def _emitter(handler: _Handler) -> Any:
    emitter = drainer._Emitter()
    emitter._handler = handler
    emitter._request_cls = _Request
    return emitter


@pytest.fixture
def alarms(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each alarm that opens an episode, without reaching any channel."""
    raised: list[str] = []

    def _raise(category: str, text: str, marker: Path) -> bool:
        if marker.exists():
            return False
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(text, encoding="utf-8")
        raised.append(f"{category}|{text}")
        return True

    monkeypatch.setattr(drainer.bounded, "raise_alarm_once", _raise)
    return raised


@pytest.fixture
def jdir(tmp_path: Path) -> Path:
    directory = tmp_path / "journal"
    directory.mkdir()
    return directory


def _seed(jdir: Path, *event_types: str) -> None:
    for event_type in event_types:
        journal.append(jdir, event_type=event_type, payload={}, correlation_id=None)


def _pending(jdir: Path) -> list[str]:
    return [entry.record.event_type for entry in journal.list_pending(jdir)]


def test_drainer_acl_refusal_behind_a_full_batch_publishes_the_later_record(
    jdir: Path, alarms: list[str]
) -> None:
    """The refused run is longer than the batch, so no probe in it can succeed."""
    _seed(jdir, _REFUSED, _REFUSED, _REFUSED, _REFUSED, "hook.event")
    handler = _Handler(_REFUSED)
    emitter = _emitter(handler)
    counts: dict[str, int] = {}
    refused: dict[str, str] = {}

    for _ in range(2):
        drainer.drain_once(
            jdir,
            emitter,
            batch_limit=3,
            failure_counts=counts,
            refused_event_types=refused,
        )

    assert handler.published == ["hook.event"]
    assert _pending(jdir) == []
    reasons = sorted((jdir / "quarantine").glob("*.reason.json"))
    assert len(reasons) == 4
    reason = json.loads(reasons[0].read_text(encoding="utf-8"))
    assert reason["reason_code"] == "broker_refused"
    assert list(refused) == [_REFUSED]


def test_drainer_acl_refusal_alarms_once_per_class(
    jdir: Path, alarms: list[str]
) -> None:
    _seed(jdir, _REFUSED, _REFUSED, "content.captured", _REFUSED)
    emitter = _emitter(_Handler(_REFUSED, "content.captured"))

    drainer.drain_once(jdir, emitter)
    _seed(jdir, _REFUSED)
    drainer.drain_once(jdir, emitter)

    assert len(alarms) == 2
    assert _REFUSED in alarms[0]
    assert "content.captured" in alarms[1]


def test_drainer_acl_refusal_alarms_again_after_the_class_publishes(
    jdir: Path, alarms: list[str]
) -> None:
    handler = _Handler(_REFUSED)
    emitter = _emitter(handler)
    _seed(jdir, _REFUSED)
    drainer.drain_once(jdir, emitter)

    handler.refused.clear()
    _seed(jdir, _REFUSED)
    drainer.drain_once(jdir, emitter)
    handler.refused.add(_REFUSED)
    _seed(jdir, _REFUSED)
    drainer.drain_once(jdir, emitter)

    assert len(alarms) == 2


def test_drainer_acl_refusal_control_unreachable_broker_moves_nothing(
    jdir: Path, alarms: list[str]
) -> None:
    _seed(jdir, _REFUSED, "hook.event")
    emitter = _emitter(_Handler(unreachable=True))
    counts: dict[str, int] = {}

    for _ in range(8):
        drainer.drain_once(jdir, emitter, failure_counts=counts)

    assert _pending(jdir) == [_REFUSED, "hook.event"]
    assert not (jdir / "quarantine").exists()
    assert alarms == []


def test_drainer_acl_refusal_node_handler_moves_a_named_record(jdir: Path) -> None:
    from omniclaude.nodes.node_hook_refusal_record_effect.handlers.handler_journal_dead_letter import (
        HandlerJournalDeadLetter,
    )
    from omniclaude.nodes.node_hook_refusal_record_effect.models import (
        ModelJournalDeadLetterRequest,
    )

    _seed(jdir, _REFUSED)
    name = journal.list_pending(jdir)[0].path.name

    result = HandlerJournalDeadLetter(journal=journal).handle(
        ModelJournalDeadLetterRequest(
            journal_dir=str(jdir), journal_file=name, failures=1
        )
    )

    assert result.dead_letter_path == str(jdir / "quarantine" / name)
    assert _pending(jdir) == []

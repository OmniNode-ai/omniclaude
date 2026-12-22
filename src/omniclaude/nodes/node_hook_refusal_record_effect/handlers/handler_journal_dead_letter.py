# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Dead-letter one unpublishable hook-emit journal record (OMN-19074, OMN-23976).

Moved out of the drainer script, which calls :func:`dead_letter`. Two proofs
reach here. ``broker_refused``: the publish node reported that the broker refused
the record itself (a topic ACL), so nothing else has to publish to show that the
broker answers. The other two kinds are the drainer's probe: the record failed
at the head while a record behind it published.

The journal module (``hook_emit_journal``) lives in the hook lib directory, so
the caller passes it in rather than this package importing it.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from omniclaude.nodes.node_hook_refusal_record_effect.models import (
        ModelJournalDeadLetterRequest,
        ModelJournalDeadLetterResult,
    )

logger = logging.getLogger("hook_emit_drainer")

BROKER_REFUSED = "broker_refused"
QUARANTINE_DIRNAME = "quarantine"

#: The reason file uses node_event_emit_effect's ModelQuarantineReason field
#: names, so one reconcile can read both dead-letters.
_REASON_SCHEMA_VERSION = 1


class _Record(Protocol):
    """The fields of ``hook_emit_journal.JournalRecord`` this module reads."""

    @property
    def event_id(self) -> str: ...
    @property
    def event_type(self) -> str: ...
    @property
    def queued_at(self) -> datetime: ...


class _Entry(Protocol):
    @property
    def path(self) -> Path: ...
    @property
    def record(self) -> _Record: ...


def refusal_alarm_marker(episode_marker: Path, event_type: str) -> Path:
    """One alarm episode per refused event class, beside the drop episode marker."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", event_type)
    return episode_marker.with_name(f"hook_emit_broker_refused_{safe}")


def _overtaken_by_phrase(overtaken_by: _Entry | None) -> str:
    """Name the record that published first, or say plainly that it is unknown."""
    if overtaken_by is None:
        return "a record queued behind this one (its id was not recorded)"
    return (
        f"record {overtaken_by.record.event_id} "
        f"({overtaken_by.record.event_type}), which was queued behind this one,"
    )


def _detail(
    reason_kind: str, failures: int, overtaken_by: _Entry | None, proven_by: str | None
) -> str:
    replay = "To replay: provision the grant, then move this file back into the journal directory. "
    if reason_kind == BROKER_REFUSED:
        return (
            "the broker refused this record on a verdict a retry cannot change "
            "(a topic ACL with no WRITE grant, or a payload over the size limit). "
            + replay
            + "REPLAY DOES NOT "
            "PRESERVE ORDER -- records behind it publish without waiting for it."
        )
    proven = (
        f" of an event class already proven refused by {proven_by}"
        if proven_by is not None
        else ""
    )
    return (
        f"{failures} consecutive publish failures at the journal head{proven}, and "
        "the record behind it published on the same cycle, so the broker is "
        f"reachable and this record is not. {replay}REPLAY DOES NOT PRESERVE ORDER "
        f"-- {_overtaken_by_phrase(overtaken_by)} already published, so on replay "
        "downstream receives this record after it, not before."
    )


def dead_letter(
    journal_dir: Path,
    entry: _Entry,
    journal: ModuleType,
    *,
    failures: int,
    reason_kind: str,
    overtaken_by: _Entry | None = None,
    proven_by: str | None = None,
) -> Path | None:
    """Move one record into the journal's dead-letter. A MOVE, never a delete.

    The reason is written FIRST and the record moved second, so a crash between
    the two leaves an inert reason beside a still-pending record. Returns None,
    leaving the record queued, when the move fails.
    """
    quarantine = journal_dir / QUARANTINE_DIRNAME
    refused = reason_kind == BROKER_REFUSED
    reason: dict[str, object] = {
        "schema_version": _REASON_SCHEMA_VERSION,
        "quarantined_at": datetime.now(UTC).isoformat(),
        "reason_code": BROKER_REFUSED if refused else "publish_failed_repeatedly",
        "reason_kind": reason_kind,
        "detail": _detail(reason_kind, failures, overtaken_by, proven_by),
        "overtaken_by_event_id": (
            None if overtaken_by is None else overtaken_by.record.event_id
        ),
        "overtaken_by_event_type": (
            None if overtaken_by is None else overtaken_by.record.event_type
        ),
        "event_id": entry.record.event_id,
        "event_type": entry.record.event_type,
        "queued_at": entry.record.queued_at.isoformat(),
        "consecutive_failures": failures,
    }
    if proven_by is not None:
        reason["proven_by"] = proven_by
    try:
        quarantine.mkdir(parents=True, exist_ok=True)
        reason_path = quarantine / f"{entry.path.stem}.reason.json"
        tmp = reason_path.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(reason, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(reason_path)
        target: Path = quarantine / entry.path.name
        entry.path.replace(target)
    except OSError as exc:
        logger.error("cannot quarantine journal record %s: %s", entry.path, exc)
        return None
    journal.record_loss(
        journal_dir,
        disposition="dead-lettered",
        record=entry.record,
        journal_file=target.name,
        detail=f"{reason_kind}: {failures} publish failure(s)",
    )
    logger.warning(
        "dead-lettered journal record %s (%s), %s, after %d failure(s); it is "
        "MOVED, not deleted -- provision the grant and move it back to replay it, "
        "but note REPLAY DOES NOT PRESERVE ORDER: %s",
        entry.record.event_id,
        entry.record.event_type,
        reason_kind,
        failures,
        "records behind it publish without it"
        if refused
        else f"{_overtaken_by_phrase(overtaken_by)} already published",
    )
    return target


def alarm_refused_class(
    event_type: str,
    journal_dir: Path,
    episode_marker: Path,
    raise_alarm: Callable[[str, str, Path], bool],
) -> None:
    """Alarm the operator once per refused event class."""
    text = (
        f"[{os.uname().nodename}] The broker refuses the hook emit drainer's "
        f"{event_type} events (no WRITE grant on the topic, or a payload over the size "
        "limit; the drainer log names which). They are dead-lettered in "
        f"{journal_dir / QUARANTINE_DIRNAME} and the records behind them publish. "
        "Fix the refusal and replay them (ticket OMN-23976)."
    )
    raise_alarm(
        "hook_emit_broker_refused",
        text,
        refusal_alarm_marker(episode_marker, event_type),
    )


class HandlerJournalDeadLetter:
    """Dead-letter one named journal record, with the journal module injected."""

    def __init__(self, *, journal: ModuleType) -> None:
        self._journal = journal

    def handle(
        self, request: ModelJournalDeadLetterRequest
    ) -> ModelJournalDeadLetterResult:
        # Imported at call time, as the sibling handlers do.
        from omniclaude.nodes.node_hook_refusal_record_effect.models import (
            ModelJournalDeadLetterResult,
        )

        path = Path(request.journal_dir) / request.journal_file
        entry = self._journal.JournalEntry(
            path=path,
            record=self._journal.JournalRecord.from_json(
                path.read_text(encoding="utf-8")
            ),
        )
        target = dead_letter(
            Path(request.journal_dir),
            entry,
            self._journal,
            failures=request.failures,
            reason_kind=request.reason_kind,
        )
        return ModelJournalDeadLetterResult(
            dead_letter_path=None if target is None else str(target)
        )

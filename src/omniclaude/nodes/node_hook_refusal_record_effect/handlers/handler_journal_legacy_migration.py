# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Streamed legacy-topic migration of the hook-emit journal (OMN-20109).

The journal used to store a fully-qualified fan-out topic in ``event_type``. The
drainer converts a record whose topic has one declared semantic owner and
quarantines the rest, byte for byte. A record that is empty or does not parse is
quarantined too, as one loss and one alarm per episode (OMN-23976). Before OMN-20109 the pass parsed the whole
journal, so a 603k-record backlog cost 16 minutes and 4.5 GB before the first
publish. This handler reads one record at a time, and with ``limit`` examines
only the oldest ``limit`` names, the head the drainer publishes next.

The journal module (``hook_emit_journal``) lives in the hook lib directory, so
the caller passes it in rather than this package importing it.
"""

from __future__ import annotations

import errno
import heapq
import logging
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omniclaude.nodes.node_hook_refusal_record_effect.models import (
        ModelJournalLegacyMigrationRequest,
        ModelJournalLegacyMigrationResult,
    )

logger = logging.getLogger(__name__)

# Shape of a fully-qualified legacy topic: namespace, kind, producer and event, version.
# A semantic event type ("tool.executed") has no kind segment, so it never matches.
_LEGACY_TOPIC_SHAPE = re.compile(r"[a-z0-9-]+\.(?:evt|cmd)\.[a-z0-9.-]+\.v\d+")


def oldest_record_names(journal_dir: Path, limit: int | None) -> Iterator[str]:
    """Yield record file names without holding the whole journal in memory.

    ``limit=None`` streams the scan one name at a time. With a limit, a bounded
    heap over the same single scan keeps only the ``limit`` oldest names.
    """
    try:
        scan = os.scandir(journal_dir)
    except FileNotFoundError:
        return
    with scan:
        names = (e.name for e in scan if e.name.endswith(".json") and e.is_file())
        if limit is None:
            yield from names
        else:
            yield from heapq.nsmallest(limit, names)


def alarm_unreadable(journal_dir: Path, names: list[str], bounded: ModuleType) -> None:
    """One alarm per episode; a pass that sets nothing aside closes it."""
    marker = journal_dir.parent / "hooks" / "hook_emit_record_unreadable"
    if not names:
        bounded.close_episode(marker)
        return
    text = (
        f"[{os.uname().nodename}] The hook emit drainer could not read {len(names)} "
        f"journal record(s), the first {names[0]}. Their events are lost. The files "
        f"are kept in {journal_dir / 'quarantine'} (ticket OMN-23976)."
    )
    bounded.raise_alarm_once("hook_emit_record_unreadable", text, marker)


def _set_aside_unreadable(
    journal_dir: Path,
    name: str,
    why: Exception,
    journal: ModuleType,
    quarantine_dirname: str,
) -> bool:
    """Move an unreadable record to the quarantine and record it as one loss."""
    target = journal_dir / quarantine_dirname / name
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        (journal_dir / name).replace(target)
    except OSError as exc:
        logger.error("cannot quarantine unreadable journal record %s: %s", name, exc)
        return False
    journal.record_loss(
        journal_dir,
        disposition="dead-lettered",
        record=None,
        journal_file=name,
        detail=f"unreadable journal record: {type(why).__name__}",
    )
    logger.error("quarantined unreadable journal record %s: %s", name, why)
    return True


def migrate_pass(
    journal_dir: Path,
    *,
    limit: int | None,
    journal: ModuleType,
    resolve_topics: Callable[[], dict[str, str] | None],
    quarantine_dirname: str,
    unreadable: list[str],
) -> tuple[int, int]:
    """Convert known FQ records and quarantine the rest. Returns (migrated, quarantined).

    ``unreadable`` collects the names set aside because they could not be read;
    they count as quarantined. A read error that says nothing about the file
    (too many open files, a concurrent ack) leaves it in place.

    Conversion is atomic per file and keeps the payload, correlation ID, event ID
    and queue time. A record whose topic is no longer contract-declared is never
    acked or sent: it moves byte-for-byte into the quarantine directory.
    """
    topics: dict[str, str] | None = None
    loaded = False
    migrated = quarantined = 0
    for name in oldest_record_names(journal_dir, limit):
        path = journal_dir / name
        try:
            record = journal.JournalRecord.from_json(path.read_text())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, OSError) and exc.errno != errno.EIO:
                continue
            if _set_aside_unreadable(
                journal_dir, name, exc, journal, quarantine_dirname
            ):
                unreadable.append(name)
                quarantined += 1
            continue
        legacy_topic = record.event_type
        if _LEGACY_TOPIC_SHAPE.fullmatch(legacy_topic) is None:
            continue
        if not loaded:
            topics, loaded = resolve_topics(), True
        if topics is None:
            return migrated, quarantined
        semantic_event = topics.get(legacy_topic)
        if semantic_event is not None:
            tmp = path.with_name(f".{name}.migration.tmp")
            try:
                tmp.write_text(
                    replace(record, event_type=semantic_event).to_json(),
                    encoding="utf-8",
                )
                tmp.replace(path)
                migrated += 1
            except OSError as exc:
                logger.error("cannot migrate legacy journal record %s: %s", path, exc)
                tmp.unlink(missing_ok=True)
            continue
        target = journal_dir / quarantine_dirname / name
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            path.replace(target)
            quarantined += 1
            journal.record_loss(
                journal_dir,
                disposition="dead-lettered",
                record=record,
                journal_file=name,
                detail=f"unclassified legacy topic {legacy_topic}",
            )
            logger.error(
                "quarantined unclassified legacy journal record %s (%s)",
                record.event_id,
                legacy_topic,
            )
        except OSError as exc:
            logger.error("cannot quarantine legacy journal record %s: %s", path, exc)
    return migrated, quarantined


def migrate(
    journal_dir: Path,
    limit: int | None,
    journal: ModuleType,
    resolve_topics: Callable[[], dict[str, str] | None],
    quarantine_dirname: str = "quarantine",
    bounded: ModuleType | None = None,
) -> tuple[int, int]:
    """One pass, or with ``limit`` the oldest ``limit`` records made clean.

    A quarantined record leaves the head, so the next-oldest moves into the
    window unexamined; repeat until a pass quarantines nothing. Returns the
    (migrated, quarantined) totals.
    """
    migrated = quarantined = 0
    unreadable: list[str] = []
    while True:
        m, q = migrate_pass(
            journal_dir,
            limit=limit,
            journal=journal,
            resolve_topics=resolve_topics,
            quarantine_dirname=quarantine_dirname,
            unreadable=unreadable,
        )
        migrated += m
        quarantined += q
        if limit is None or not q:
            break
    if bounded is not None:
        alarm_unreadable(journal_dir, unreadable, bounded)
    return migrated, quarantined


class HandlerJournalLegacyMigration:
    """One migration pass over the journal, with the journal module and registry injected."""

    def __init__(
        self,
        *,
        journal: ModuleType,
        resolve_topics: Callable[[], dict[str, str] | None],
    ) -> None:
        self._journal = journal
        self._resolve_topics = resolve_topics

    def handle(
        self, request: ModelJournalLegacyMigrationRequest
    ) -> ModelJournalLegacyMigrationResult:
        # Imported at call time, as the sibling handlers do: the hook lib runs
        # under interpreters that may not have loaded the package yet.
        from omniclaude.nodes.node_hook_refusal_record_effect.models import (
            ModelJournalLegacyMigrationResult,
        )

        migrated, quarantined = migrate(
            Path(request.journal_dir),
            request.limit,
            self._journal,
            self._resolve_topics,
            request.quarantine_dirname,
        )
        return ModelJournalLegacyMigrationResult(
            migrated=migrated, quarantined=quarantined
        )

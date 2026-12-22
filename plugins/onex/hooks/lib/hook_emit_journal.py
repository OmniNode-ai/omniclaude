# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Stdlib-only hook-emit journal: the fast half of the OMN-17224 split.

Why this module exists
----------------------
Before OMN-17224 every Claude Code tool call backgrounded a Python process
that called ``HandlerEventEmitEffect.handle()``. That handler lazily imports
``omnibase_infra.event_bus`` inside ``_build_default_adapter()``, which drags
in ``omnibase_infra.models`` -> ``rrh`` -> ``nodes`` -> ``dispatch`` and
builds ~2,497 Pydantic model classes. Profiled cost: **31.08s of a 31.65s
handle(), of which the actual Kafka publish was ~0.8s.**

At the operator's tool-call rate (peak 2,407/hr) that produced 14 concurrent
emitter processes burning ~270% CPU -- the emitters were themselves a major
cause of the load that then starved them.

The split
---------
* **This module (fast).** Serialize the event and append it to a local
  journal. Stdlib only. No network. Sub-100ms. Runs once per tool call.
* **The drainer (slow, singleton).** ``hook_emit_drainer.py`` pays the ~30s
  import **once**, holds one Kafka connection, and publishes the backlog.

``ONEX_HOOK_EMIT_MAX_IMPORT_DEPTH``-style cleverness is deliberately absent:
the only robust guarantee that this file stays cheap is that it imports
nothing outside the standard library. ``test_append_imports_nothing_heavy``
enforces that mechanically -- do not add a convenience import here, however
small it looks. That is exactly how the original cost got in.

Relationship to the two pre-existing "spools" (read before adding a third)
--------------------------------------------------------------------------
OMN-17050 documents that two unrelated directories are already both called
"the spool":

1. ``$ONEX_STATE_DIR/emit_spool`` -- written by ``receipt_mode.py``, read by
   nothing in the live path (79 stale records as of 2026-08-30).
2. ``$XDG_RUNTIME_DIR/onex/event-emit-effect-spool``, else
   ``/tmp/onex-event-emit-effect-spool`` -- ``node_event_emit_effect``'s own
   post-resolution spool, which its drain *does* read. ``XDG_RUNTIME_DIR`` is
   unset on this Mac, so it lives in ``/tmp``.

This journal is a **third directory, and deliberately so** -- it holds
*pre-resolution* events (an event type plus a raw payload, exactly as the
hook saw them), whereas (2) holds *post-resolution* per-topic records that
have already been through topic fan-out, enrichment and partition-key
derivation. Those are different stages, and collapsing them would mean
duplicating the handler's fan-out logic in this stdlib-only file -- which is
precisely the heavy code this module exists to avoid importing.

It is placed under ``ONEX_STATE_DIR`` (durable) rather than ``/tmp``. Fixing
(2)'s ``/tmp`` durability defect and triaging (1)'s stale records remain
OMN-17050's job; this module does not touch either.

Delivery semantics: **at-least-once**. A record is unlinked only after a
confirmed publish, so a drainer killed mid-publish replays rather than drops
(AC5). Duplicates are acceptable on a telemetry stream; loss is not.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import socket
import sys
import time
import uuid
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

__all__ = [
    "DEFAULT_LOCK_WAIT_S",
    "LOSS_LOG_ENV",
    "LOSS_LOG_FILENAME",
    "AppendOutcome",
    "JournalEntry",
    "JournalLockTimeout",
    "JournalRecord",
    "JournalWriteError",
    "SingletonLock",
    "ack",
    "append",
    "default_journal_dir",
    "default_lock_path",
    "defer",
    "enforce_bound",
    "list_pending",
    "is_ledger_event_type",
    "loss_log_path",
    "record_loss",
    "release_deferred",
]

# OMN-20535 AC2: every journal record the drainer does not publish -- evicted over
# the bound, acked as unpublishable, or moved to the dead-letter -- is one line of
# this file beside the journal directory, carrying the work-ledger ``row_id`` when
# the record is a ``work.ledger.*`` event. The work-ledger parity check reads it to
# classify a row missing from the database as lost in the journal rather than
# unexplained. ``ONEX_HOOK_EMIT_LOSS_LOG`` overrides the path.
LOSS_LOG_FILENAME = "hook_emit_journal_losses.jsonl"
LOSS_LOG_ENV = "ONEX_HOOK_EMIT_LOSS_LOG"
_LEDGER_EVENT_PREFIX = "work.ledger."

# OMN-27000: the cloud spool. The cloud sender (omnimarket node_hook_cloud_send_effect) drains its own
# directory to the cloud dev batch ingest door, independent of the lab drainer. While the sender
# accepts (it keeps an ``.accepting`` marker in the spool as the store setting hook_cloud_route
# says), every ``hook.event`` record :func:`append` journals is hard-linked into the spool: the
# cloud copy is on disk before the hook returns and outlives the drainer's ack of the journal
# record. ``ONEX_HOOK_CLOUD_SPOOL_DIR`` overrides; the default sits beside the journal, on the
# same filesystem, so the link is one syscall. The route itself is the store's, never a file.
CLOUD_SPOOL_ENV = "ONEX_HOOK_CLOUD_SPOOL_DIR"
CLOUD_SPOOL_DIRNAME = "hook_cloud_spool"
CLOUD_SPOOL_ACCEPTING = ".accepting"

# OMN-20735: a ledger row is exempt from the over-bound eviction (it shares the
# journal with high-volume hook events, and is the oldest record by the time a
# stalled drainer is noticed), and a row whose type the drainer does not yet list
# as publishable is DEFERRED to this directory beside the journal records instead
# of skipped. The drainer releases a deferred row into the journal once its status
# lists the type. The directory is not a journal record file, so neither the
# drain, the depth count nor the bound sees it.
DEFERRED_DIRNAME = "deferred"

# Bound chosen so a fully-stalled drainer holds roughly a day of the observed
# peak rate (2,407 events/hr) without unbounded disk growth. On overflow the
# OLDEST records are dropped and counted -- newest-wins, because for live
# operator telemetry a recent event is worth more than a stale one.
DEFAULT_MAX_RECORDS = 50_000

_SEQ_WIDTH = 20

# OMN-20110: the bounded runner hands a writer a pipe it reports progress on.
# A record renamed into the journal is durable whatever the process does next,
# so the runner must not call the emit "NOT recorded" when it was.
ACK_FD_ENV = "ONEX_HOOK_EMIT_ACK_FD"
ACK_JOURNALLED = b"j"
ACK_DONE = b"d"


def signal_ack(kind: bytes) -> None:
    """Tell the bounded runner, if there is one, that a record is journalled
    (``ACK_JOURNALLED``) or that the emit is complete (``ACK_DONE``).

    A no-op outside the runner. Never raises: a progress report must not turn
    a good write into a failure.
    """
    raw = os.environ.get(ACK_FD_ENV)
    if not raw or not raw.isdigit():
        return
    try:
        os.write(int(raw), kind)
    except OSError:
        pass


def emit_done() -> None:
    """The writer is finished: the runner may return without waiting for exit."""
    signal_ack(ACK_DONE)


_last_seq = 0


def default_journal_dir() -> Path:
    """Resolve the journal directory.

    ``ONEX_HOOK_EMIT_JOURNAL_DIR`` overrides. Otherwise it lands under
    ``ONEX_STATE_DIR`` -- durable, unlike the ``/tmp`` fallback OMN-17050
    describes for the emit node's own spool.
    """
    override = os.environ.get("ONEX_HOOK_EMIT_JOURNAL_DIR")
    if override:
        return Path(override)
    state_dir = os.environ.get("ONEX_STATE_DIR")
    if state_dir:
        return Path(state_dir) / "hook_emit_journal"
    return Path.home() / ".onex_state" / "hook_emit_journal"


def default_lock_path() -> Path:
    """Singleton lock for the drainer, kept beside the journal it guards."""
    return default_journal_dir().parent / "hook_emit_drainer.lock"


@dataclass(frozen=True)
class JournalRecord:
    """One pre-resolution hook event, exactly as the hook observed it."""

    event_id: str
    event_type: str
    payload: dict[str, object]
    correlation_id: str | None
    queued_at: datetime

    def to_json(self) -> str:
        return json.dumps(
            {
                "event_id": self.event_id,
                "event_type": self.event_type,
                "payload": self.payload,
                "correlation_id": self.correlation_id,
                "queued_at": self.queued_at.isoformat(),
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> JournalRecord:
        data = json.loads(raw)
        queued_at = datetime.fromisoformat(data["queued_at"])
        if queued_at.tzinfo is None:
            queued_at = queued_at.replace(tzinfo=UTC)
        return cls(
            event_id=data["event_id"],
            event_type=data["event_type"],
            payload=data["payload"],
            correlation_id=data.get("correlation_id"),
            queued_at=queued_at,
        )


@dataclass(frozen=True)
class JournalEntry:
    """A pending record together with the path it came from."""

    record: JournalRecord
    path: Path


class JournalWriteError(OSError):
    """An append could not be written. Raised, never swallowed (OMN-20110).

    The hook path runs every append under ``hook_emit_bounded``, which turns
    this into a blocking error that names the cause and an operator alarm.
    Returning "no event" here is how emits failed silently before.
    """


class JournalLockTimeout(TimeoutError):
    """The bound lock was not acquired inside its wait budget (OMN-20110)."""


@dataclass(frozen=True)
class AppendOutcome:
    """Result of one append: the path of the record written."""

    path: Path


# Seconds a bound enforcer waits for the eviction lock before giving up with
# JournalLockTimeout. A blocking flock with no deadline is one of the two ways
# an emit could wait forever.
DEFAULT_LOCK_WAIT_S = 2.0


def _next_seq() -> int:
    """Nanosecond monotonic sequence; filenames sort lexically for FIFO.

    Wall-clock nanoseconds survive process restarts, so a fresh hook process
    never sorts its event ahead of an existing backlog. The uuid suffix keeps
    filenames unique on a same-nanosecond collision.
    """
    global _last_seq
    seq = time.time_ns()
    if seq <= _last_seq:
        seq = _last_seq + 1
    _last_seq = seq
    return seq


def append(
    journal_dir: Path | str,
    *,
    event_type: str,
    payload: dict[str, object],
    correlation_id: str | None,
) -> AppendOutcome:
    """Append one event to the journal: one temp write and one rename.

    O(1) in the size of the backlog, by construction (OMN-20110). Before this
    ticket every append scanned the whole journal directory to enforce the
    bound; with a 29,839-record backlog on 2026-09-29 that scan took minutes
    under the directory lock, thousands of hook processes queued behind it in
    uninterruptible wait, and the operator Mac ran out of processes. The bound
    is now the drainer's job (:func:`enforce_bound`), done once per cycle by
    one process.

    Raises :class:`JournalWriteError` when the record cannot be written.
    """
    outcome = _write_record(
        Path(journal_dir),
        event_type=event_type,
        payload=payload,
        correlation_id=correlation_id,
    )
    _tee_to_cloud_spool(outcome.path, event_type)
    return outcome


def cloud_spool_dir(journal_dir: Path | str) -> Path:
    env = os.environ.get(CLOUD_SPOOL_ENV)
    return Path(env) if env else Path(journal_dir).parent / CLOUD_SPOOL_DIRNAME


# OMN-27000: never raises. The journal record is already durable and the cloud copy must
# not fail the hook; a failed link is said on stderr, which the hook log carries.
def _tee_to_cloud_spool(record: Path, event_type: str) -> None:
    spool = cloud_spool_dir(record.parent)
    try:
        if event_type == "hook.event" and (spool / CLOUD_SPOOL_ACCEPTING).exists():
            os.link(record, spool / record.name)
    except OSError as exc:
        sys.stderr.write(f"hook_emit_journal: cloud spool: {record.name}: {exc}\n")


def _write_record(
    directory: Path,
    *,
    event_type: str,
    payload: dict[str, object],
    correlation_id: str | None,
) -> AppendOutcome:
    record = JournalRecord(
        event_id=str(uuid.uuid4()),
        event_type=event_type,
        payload=payload,
        correlation_id=correlation_id,
        queued_at=datetime.now(UTC),
    )
    blob = record.to_json()

    name = f"{_next_seq():0{_SEQ_WIDTH}d}_{record.event_id}.json"
    target = directory / name
    # Write to a temp file then rename: a reader never observes a
    # partially-written record.
    tmp = directory / f".{name}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())  # or an abrupt stop leaves it zero bytes
        tmp.replace(target)
    except OSError as exc:
        raise JournalWriteError(
            exc.errno, f"cannot write journal record in {directory}: {exc.strerror}"
        ) from exc
    signal_ack(ACK_JOURNALLED)
    return AppendOutcome(path=target)


def is_ledger_event_type(event_type: object) -> bool:
    """True for a ``work.ledger.*`` event type (OMN-20735)."""
    return isinstance(event_type, str) and event_type.startswith(_LEDGER_EVENT_PREFIX)


def defer(
    journal_dir: Path | str,
    *,
    event_type: str,
    payload: dict[str, object],
    correlation_id: str | None,
) -> AppendOutcome:
    """Hold one record beside the journal until the drainer can publish its type.

    Same durable write as :func:`append`, into ``deferred/``. Raises
    :class:`JournalWriteError` when it cannot be written (OMN-20735).
    """
    return _write_record(
        Path(journal_dir) / DEFERRED_DIRNAME,
        event_type=event_type,
        payload=payload,
        correlation_id=correlation_id,
    )


def release_deferred(
    journal_dir: Path | str, publishable: Collection[str] | None
) -> int:
    """Move deferred records whose type is publishable into the journal.

    Returns the count released. ``None`` (the drainer lists nothing) releases
    nothing: the rows stay deferred. A MOVE under the record's own filename, so
    its queue position is the time it was written, and the record is never
    unreadable or absent from both directories. An unreadable deferred file is
    left in place.
    """
    if publishable is None:
        return 0
    journal_dir = Path(journal_dir)
    deferred_dir = journal_dir / DEFERRED_DIRNAME
    try:
        names = _sorted_record_names(deferred_dir)
    except FileNotFoundError:
        return 0
    released = 0
    for name in names:
        path = deferred_dir / name
        try:
            record = JournalRecord.from_json(path.read_text())
        except (OSError, ValueError, KeyError):
            continue
        if record.event_type not in publishable:
            continue
        try:
            path.replace(journal_dir / name)
        except OSError:
            continue
        released += 1
    return released


def loss_log_path(journal_dir: Path | str) -> Path:
    """Where the loss lines go: the override, else beside the journal directory."""
    override = os.environ.get(LOSS_LOG_ENV)
    return Path(override) if override else Path(journal_dir).parent / LOSS_LOG_FILENAME


def record_loss(
    journal_dir: Path | str,
    *,
    disposition: str,
    record: JournalRecord | None,
    journal_file: str,
    detail: str = "",
) -> bool:
    """Append one loss line. Returns False when it could not be written; never raises.

    ``record`` is None when the evicted file could not be read; the line still
    names the file, so the loss is counted even when its row id is unknown.
    """
    row_id: object = None
    # A record read back from disk is not validated: its payload may be null and its
    # type may not be a string. Neither may crash the drainer that is recording it.
    if (
        record is not None
        and isinstance(record.event_type, str)
        and record.event_type.startswith(_LEDGER_EVENT_PREFIX)
        and isinstance(record.payload, dict)
    ):
        candidate = record.payload.get("row_id")
        row_id = candidate if isinstance(candidate, str) and candidate else None
    line = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": socket.gethostname().split(".")[0],
        "disposition": disposition,
        "journal_file": journal_file,
        "event_id": None if record is None else record.event_id,
        "event_type": None if record is None else record.event_type,
        "correlation_id": None if record is None else record.correlation_id,
        "row_id": row_id,
        "detail": detail,
    }
    path = loss_log_path(journal_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, sort_keys=True) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        # The loss itself still happens (the bound must hold); say so where the
        # drainer's log will carry it, never silently.
        sys.stderr.write(
            f"hook_emit_journal: loss line for {journal_file or line['event_id']} "
            f"({disposition}, row_id={row_id}) not written to {path}: {exc}\n"
        )
        return False
    return True


def _read_for_eviction(
    journal_dir: Path, name: str
) -> tuple[JournalRecord | None, str]:
    """The record a file holds (None when unreadable) and the loss-line detail."""
    try:
        record: JournalRecord | None = JournalRecord.from_json(
            (journal_dir / name).read_text()
        )
        detail = "evicted oldest-first over the journal bound"
    except (OSError, ValueError, KeyError) as exc:
        record = None
        detail = f"evicted over the journal bound; record unreadable: {exc}"
    return record, detail


def _sorted_record_names(journal_dir: Path) -> list[str]:
    return sorted(
        e.name
        for e in os.scandir(journal_dir)
        if e.is_file() and e.name.endswith(".json")
    )


def _acquire_bounded(fd: int, wait_s: float) -> None:
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise
        if time.monotonic() >= deadline:
            raise JournalLockTimeout(f"journal bound lock busy for {wait_s:g}s")
        time.sleep(0.02)


def enforce_bound(
    journal_dir: Path | str,
    max_records: int = DEFAULT_MAX_RECORDS,
    *,
    lock_wait_s: float = DEFAULT_LOCK_WAIT_S,
) -> int:
    """Drop the oldest records beyond ``max_records``. Returns the drop count.

    A ``work.ledger.*`` record is never dropped (OMN-20735): the drop walks the
    journal oldest-first and passes over ledger rows, so a journal that holds
    more ledger rows than the bound stays over it rather than lose a row.
    A record that cannot be read has no type to exempt and is dropped as before.

    Each dropped record is first written to the loss log (:func:`record_loss`),
    so a dropped work-ledger row is traceable by its row id (OMN-20535).

    Called by the drainer once per cycle, never on the hook path. Serialized
    under an exclusive lock whose wait is bounded by ``lock_wait_s``; a lock
    that stays busy raises :class:`JournalLockTimeout` rather than waiting.
    """
    journal_dir = Path(journal_dir)
    if max_records < 1:
        return 0
    try:
        names = _sorted_record_names(journal_dir)
    except FileNotFoundError:
        return 0
    if len(names) <= max_records:
        return 0

    dropped = 0
    fd = os.open(str(journal_dir / ".bound.lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        _acquire_bounded(fd, lock_wait_s)
        # Re-list under the lock: another enforcer may have already evicted.
        names = _sorted_record_names(journal_dir)
        excess = len(names) - max_records
        for name in names:
            if dropped >= excess:
                break
            record, detail = _read_for_eviction(journal_dir, name)
            if record is not None and is_ledger_event_type(record.event_type):
                continue
            record_loss(
                journal_dir,
                disposition="dropped-over-bound",
                record=record,
                journal_file=name,
                detail=detail,
            )
            try:
                (journal_dir / name).unlink()
                dropped += 1
            except FileNotFoundError:
                pass
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    return dropped


# OMN-20109: list_pending materialised every record, 4.5 GB on a 603k backlog.
# iter_pending holds the sorted file names and the record being yielded.
# head_filter sees the first HEAD_BYTES of each file and returns False to skip
# it unparsed; keys are written sorted, so event_type sits ahead of the payload.
# Corrupt files are skipped: one unreadable record must never stall the drain.
HEAD_BYTES = 512


def iter_pending(
    journal_dir: Path | str,
    *,
    head_filter: Callable[[bytes], bool] | None = None,
) -> Iterator[JournalEntry]:
    journal_dir = Path(journal_dir)
    try:
        names = _sorted_record_names(journal_dir)
    except FileNotFoundError:
        return
    for name in names:
        path = journal_dir / name
        try:
            if head_filter is not None:
                with path.open("rb") as handle:
                    if not head_filter(handle.read(HEAD_BYTES)):
                        continue
            yield JournalEntry(
                record=JournalRecord.from_json(path.read_text()), path=path
            )
        except (OSError, ValueError, KeyError):
            continue


def list_pending(
    journal_dir: Path | str, *, limit: int | None = None
) -> list[JournalEntry]:
    # Up to ``limit`` records in FIFO order; only those are parsed.
    return list(islice(iter_pending(journal_dir), limit))


def ack(entry: JournalEntry) -> None:
    """Remove a successfully-published record. Idempotent."""
    with contextlib.suppress(OSError):
        entry.path.unlink()


class SingletonLock:
    """Advisory whole-file lock admitting exactly one live drainer.

    Uses ``fcntl.flock`` rather than a pidfile: the kernel releases the lock
    when the holder dies, so a killed or crashed drainer cannot wedge the
    system permanently (AC5). A pidfile would need stale-pid reaping and
    would race.

    macOS ships no ``flock(1)`` utility (memory
    ``reference_macos_no_flock_use_fcntl_shim``), but ``fcntl.flock`` is a
    real syscall wrapper on Darwin and is the right primitive here.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        """Try to take the lock. Returns False if another holder has it."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o644)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        with contextlib.suppress(OSError):
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self._fd)
        self._fd = None

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()

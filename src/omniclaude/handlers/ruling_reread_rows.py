# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The ledger rows the publish-time ruling re-read judges, by one direct lookup (OMN-18645).

The re-read needs three things: the lane's newest CLAIM row, the RULING rows appended since it, and
the lane's own ACK rows. It used to read them as windows of rows the query node parsed: the CLAIM
and ACK rows of the lane over 30 days, then the RULING rows since the CLAIM (OMN-26330). Those
reads took 168.9 s for one lane from the operator's Mac on 2026-12-05 (84.5 s for the first), past
the 150 s bound on the lab hosts, so lane pushes were refused with "the reader node exited 69".
They are now one lookup (``ruling-since`` of the reader node): the CLAIM from the latest table by
its key, the RULING and ACK rows by the rows table's row_ts index. The lookup starts at the
earlier of the CLAIM and the oldest ruling this lane's journal still holds (within the old 30 day
ceiling), so an ACK made for a ruling observed under an earlier CLAIM is still read. A lookup that
does not answer raises :class:`~omniclaude.handlers.work_ledger_ruling_lookup.LedgerLookupUnavailable`
naming a timeout, missing state or a crash; the ledger file is never read in its place.

A reader node older than the lookup rejects ``--query ruling-since`` with a usage error. The lookup
landed in omniclaude before its omnimarket half reached the lab hosts, and every lane push there
was refused (2026-12-06). Such a reader now gets the reads the guard made before the lookup
(:func:`ruling_scan_rows`): the same rule judges the same rows, and a scan that does not answer
still raises.
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

from omniclaude.handlers.work_ledger_rows import read_rows
from omniclaude.handlers.work_ledger_ruling_lookup import (
    UNSUPPORTED_QUERY,
    LedgerLookupUnavailable,
    ModelLookupAnswer,
    read_rulings_answer,
)

#: How far back the lookup reaches for a ruling the journal still holds, in hours (30 days).
MAX_WINDOW_HOURS = 24 * 30
_OWNED_KEYS = ("ticket", "parent_ticket")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
#: The lane's relay outbox: where a lane with no signing principal queues its own rows (OMN-19998).
RELAY_OUTBOX_ENV = "ONEX_LEDGER_RELAY_OUTBOX"


def queued_ack_rows(lane: str, environ: Mapping[str, str]) -> list[str]:
    """The lane's own ACK rows queued in its relay outbox, which the central ledger does not hold yet.

    A lane that cannot append over the bus queues its ACK in ``ONEX_LEDGER_RELAY_OUTBOX`` and the launching
    host appends it when the lane ends, which is after the push the ACK is needed for (OMN-19998). The row
    still has to name the lane in both its ``lane=`` and ``from=`` cells and carry the ruling's digest, and
    the digest is checked against the central ruling row, so the outbox grants nothing a central ACK would
    not. An outbox that cannot be read adds no row.
    """
    outbox = environ.get(RELAY_OUTBOX_ENV, "").strip()
    if not outbox:
        return []
    try:
        text = Path(outbox).expanduser().read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for raw in text.splitlines():
        cells = [cell.strip() for cell in raw.split(" | ")]
        stamp = cells[0].removeprefix("- ").strip()
        if len(cells) > 2 and cells[1] == "ACK" and _STAMP.fullmatch(stamp):
            if f"lane={lane}" in cells[2:] and f"from={lane}" in cells[2:]:
                rows.append(raw.strip())
    return rows


def newest_claim_stamp(rows: list[str], lane: str) -> str:
    """The timestamp of the newest CLAIM row of ``lane`` in ``rows``, or ``""`` when it has none."""
    stamps = []
    for raw in rows:
        cells = [cell.strip() for cell in raw.split(" | ")]
        stamp = cells[0].removeprefix("- ").strip()
        if len(cells) > 2 and cells[1] == "CLAIM" and _STAMP.fullmatch(stamp):
            if f"lane={lane}" in cells[2:]:
                stamps.append(stamp)
    return max(stamps, default="")


#: The journal the guard keeps its ruling observations in, under ONEX_STATE_DIR, and their source.
JOURNAL = Path("hooks") / "ruling-reread.jsonl"
JOURNAL_SOURCE = "work-ledger-reader:git-admission-ruling-reread"


def journal_floor(lane: str, environ: Mapping[str, str], now: datetime) -> str:
    """The oldest ruling stamp this lane's journal still holds, no older than the 30 day ceiling.

    The guard keeps every ruling it observed after a CLAIM until the lane ACKs it, even across a
    re-claim, so the lookup must read ACK rows back to that ruling, not only from the newest CLAIM.
    An unreadable journal adds no floor: the guard reads the journal itself and refuses it then.
    """
    state = environ.get("ONEX_STATE_DIR", "").strip()
    if not state:
        return ""
    stamps = []
    try:
        lines = (Path(state) / JOURNAL).read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(record, list)
            and len(record) == 7
            and record[0] == JOURNAL_SOURCE
            and record[1] == lane
            and isinstance(record[3], str)
            and _STAMP.fullmatch(record[3])
        ):
            stamps.append(record[3])
    if not stamps:
        return ""
    ceiling = (now - timedelta(hours=MAX_WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return max(min(stamps), ceiling)


#: The environment variable naming the lane's own copy of the ledger, which decides only whether to wait.
LEDGER_COPY_ENV = "ONEX_LEDGER_PATH"
#: The reader accepts a projection this far behind the ledger, in seconds, when its READER line names no bound.
DEFAULT_MAX_AGE_S = 900
#: How often, and for how long, a lookup without the lane's CLAIM is repeated while the lane's own ledger copy holds one.
CLAIM_RETRY_INTERVAL_S = 15.0
CLAIM_RETRY_BOUND_S = 180.0
_sleep = time.sleep
_monotonic = time.monotonic


def own_claim_age_s(lane: str, environ: Mapping[str, str], now: datetime) -> int | None:
    """Seconds since the newest CLAIM of ``lane`` in the lane's own ledger copy, or None when it holds none.

    This decides only whether the lane waits for the reader's projection to catch up. It is never the
    answer: the guard's rows come from the reader node alone, and the file is read for nothing else.
    """
    path = environ.get(LEDGER_COPY_ENV, "").strip()
    if not path:
        return None
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError:
        return None
    stamp = newest_claim_stamp(text.splitlines(), lane)
    if not stamp:
        return None
    opened = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return max(0, int((now - opened).total_seconds()))


class RereadRows:
    """The rows of a re-read and, when the lane's CLAIM never appeared in them, what the wait saw (OMN-18645)."""

    def __init__(self, rows: list[str], claim_missing_detail: str = "") -> None:
        self.rows = rows
        self.claim_missing_detail = claim_missing_detail


def parsed_rows(
    raws: list[str],
) -> list[tuple[str, str, dict[str, str], str, str]]:
    """Each row as ``(stamp, kind, fields, citation, raw)``; a row with no ledger stamp is dropped.

    A reader row has no line number: the citation of a row is its timestamp.
    """
    rows = []
    for raw in raws:
        cells = [cell.strip() for cell in raw.split(" | ")]
        stamp = cells[0].removeprefix("- ").strip()
        if len(cells) < 2 or not _STAMP.fullmatch(stamp):
            continue
        fields = dict(cell.split("=", 1) for cell in cells[2:] if "=" in cell)
        rows.append((stamp, cells[1], fields, stamp, raw))
    return rows


def ruling_reread_rows(
    reader: str,
    lane: str,
    *,
    environ: Mapping[str, str],
    now: datetime | None = None,
) -> list[str]:
    """The lane's newest CLAIM, the RULING rows since it and the lane's ACK rows, by one lookup."""
    return ruling_reread_answer(reader, lane, environ=environ, now=now).rows


def ruling_reread_answer(
    reader: str,
    lane: str,
    *,
    environ: Mapping[str, str],
    now: datetime | None = None,
) -> RereadRows:
    """:func:`ruling_reread_rows` with the lane's CLAIM waited for when the reader's projection lags it.

    A reader node without the lookup gets the ruling scan instead (:func:`ruling_scan_rows`). When the
    lookup answers ok with no CLAIM of the lane, and the lane's own ledger copy holds a CLAIM of this
    lane younger than the reader's ``max_age_s``, the projection may simply be behind (it is allowed 900 s):
    the lookup is repeated every 15 s for up to 180 s. The copy only decides whether to wait. If the CLAIM
    still has not appeared, the rows come back as they were with a detail naming the reader's watermark age
    and the CLAIM's age, for the refusal.
    """
    moment = now or datetime.now(UTC)
    floor = journal_floor(lane, environ, moment)
    started = _monotonic()
    waited = False
    while True:
        try:
            answer = read_rulings_answer(reader, lane, floor, environ=environ)
        except LedgerLookupUnavailable as exc:
            if exc.cause != UNSUPPORTED_QUERY:
                raise
            return RereadRows(
                ruling_scan_rows(reader, lane, environ=environ, now=moment)
            )
        rows = [*answer.rows, *queued_ack_rows(lane, environ)]
        if newest_claim_stamp(rows, lane):
            return RereadRows(rows)
        elapsed = _monotonic() - started
        claim_age = own_claim_age_s(lane, environ, moment + timedelta(seconds=elapsed))
        cap = answer.max_age_s if answer.max_age_s is not None else DEFAULT_MAX_AGE_S
        if (
            claim_age is None
            or claim_age >= cap
            or elapsed + CLAIM_RETRY_INTERVAL_S > CLAIM_RETRY_BOUND_S
        ):
            return RereadRows(rows, _missing_detail(answer, claim_age, waited))
        _sleep(CLAIM_RETRY_INTERVAL_S)
        waited = True


def _missing_detail(
    answer: ModelLookupAnswer, claim_age_s: int | None, waited: bool
) -> str:
    """The facts of a lookup that answered with no CLAIM, for the refusal text."""
    watermark = (
        "unreported" if answer.watermark_age_s is None else answer.watermark_age_s
    )
    claim = (
        "no CLAIM in the lane's ledger copy"
        if claim_age_s is None
        else f"own CLAIM {claim_age_s} s old"
    )
    bound = f" after retrying for {CLAIM_RETRY_BOUND_S:g} s" if waited else ""
    return f"watermark_age_s={watermark}, {claim}{bound}"


def ruling_scan_rows(
    reader: str,
    lane: str,
    *,
    environ: Mapping[str, str],
    now: datetime,
) -> list[str]:
    """The lane's CLAIM and ACK rows over the ceiling, then the RULING rows since its newest CLAIM.

    The reads the guard made before the direct lookup (OMN-26330), for a reader node that has no
    ``ruling-since``. ACK rows reach back the whole ceiling, so an ACK the lookup would read from
    the journal floor is read here too. A read that does not answer raises
    :class:`~omniclaude.handlers.work_ledger_rows.LedgerRowsUnavailable`.
    """
    own = read_rows(
        reader,
        MAX_WINDOW_HOURS,
        ("CLAIM", "ACK"),
        environ=environ,
        row_lanes=(lane,),
    )
    own = [*own, *queued_ack_rows(lane, environ)]
    claim = newest_claim_stamp(own, lane)
    if not claim:
        return own  # no CLAIM: the caller refuses it, and no ruling can follow one
    opened = datetime.strptime(claim, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    age_s = (now - opened).total_seconds()
    hours = min(MAX_WINDOW_HOURS, max(1, math.ceil(age_s / 3600) + 1))
    return [*own, *read_rows(reader, hours, ("RULING",), environ=environ)]


def owned_tickets(rows: list[str], lane: str) -> set[str]:
    """The ticket and parent ticket of the lane's newest CLAIM in ``rows``."""
    claim = newest_claim_stamp(rows, lane)
    owned: set[str] = set()
    for raw in rows:
        cells = [cell.strip() for cell in raw.split(" | ")]
        if len(cells) > 2 and cells[1] == "CLAIM" and f"lane={lane}" in cells[2:]:
            if cells[0].removeprefix("- ").strip() == claim:
                fields = dict(c.split("=", 1) for c in cells[2:] if "=" in c)
                owned |= {v for k, v in fields.items() if k in _OWNED_KEYS and v}
    return owned


def ruling_binds(raw: str, owned: set[str]) -> bool:
    """RULING 2026-11-25T22:10:56Z: a ruling with no ticket, of kind process, or on an owned ticket.

    Any other ticket's ruling is journalled and owes no ACK.
    """
    cells = [cell.strip() for cell in raw.split(" | ")]
    fields = dict(cell.split("=", 1) for cell in cells[2:] if "=" in cell)
    ticket = fields.get("ticket")
    return not ticket or fields.get("kind") == "process" or ticket in owned


def bound(
    entries: dict[tuple[str, str, str], tuple[str, str, str, str]],
    rows: list[tuple[str, str, dict[str, str], str, str]],
    lane: str,
) -> list[tuple[tuple[str, str, str], tuple[str, str, str, str]]]:
    """The journal entries whose ruling binds ``lane``; the rest are journalled, not owed."""
    owned = owned_tickets([row[4] for row in rows], lane)
    return [item for item in entries.items() if ruling_binds(item[1][3], owned)]

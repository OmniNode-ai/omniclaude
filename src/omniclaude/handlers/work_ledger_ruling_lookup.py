# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The publish guard's direct ruling lookup through the work-ledger reader node (OMN-18645).

``read_rulings_since`` asks the reader node one lookup (``--query ruling-since``): the lane's newest
CLAIM row, then the RULING rows and the lane's ACK rows since it, answered by the query node from the
latest table by key and the rows table by its row_ts index, never a window of rows parsed. Only exit 0
answers. Anything else raises :class:`LedgerLookupUnavailable`, which names the cause as ``timeout``,
``missing-state`` or ``crash``: an unverifiable re-read stays a refusal and is never read as no
rulings, and the ledger file is never read in its place.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from subprocess import SubprocessError, TimeoutExpired, run
from typing import NamedTuple

from omniclaude.handlers.work_ledger_rows import (
    READER_MODULE,
    LedgerRowsUnavailable,
    reader_interpreter,
    reader_timeout_s,
)

_READER_STATUS = re.compile(r"^READER reader=\S+ .*?\bstatus=(?P<status>[\w-]+)", re.M)
_READER_REASON = re.compile(r"^READER reader=\S+ .*?\breason=(?P<reason>\S+)", re.M)
#: Characters of the reader's stderr a crash keeps, so the cause rides the refusal and no more.
_STDERR_TAIL_CHARS = 400
#: The usage error of a reader node whose query list predates ``ruling-since`` (argparse, exit 2).
_QUERY_UNKNOWN = re.compile(r"argument --query: invalid choice: '?ruling-since'?")
#: The cause of a reader node that has no ``ruling-since`` query.
UNSUPPORTED_QUERY = "unsupported-query"
#: argparse's exit code for a usage error.
_USAGE_EXIT = 2


class LedgerLookupUnavailable(LedgerRowsUnavailable):
    """A direct ruling lookup did not answer; ``cause`` names why (OMN-18645).

    ``timeout``: the reader or the node behind it did not answer within its bound.
    ``missing-state``: the node or the reader refused because a table, an index, the reader's
    route or a fresh watermark it needs is not there. ``unsupported-query``: the installed reader
    node has no ``ruling-since`` query (an omnimarket older than OMN-18645); not an answer either,
    the caller reads the same rows another way. ``crash``: anything else, a process that
    died, printed no ``READER`` line or could not be started.
    """

    def __init__(self, cause: str, detail: str) -> None:
        self.cause = cause
        super().__init__(f"cause={cause}: {detail}")


def lookup_failure(returncode: int, stderr: str) -> LedgerLookupUnavailable:
    """Name a reader exit that is not an answer as a timeout, missing state or a crash.

    A usage error naming ``ruling-since`` as an invalid ``--query`` choice is
    cause ``unsupported-query`` (:data:`UNSUPPORTED_QUERY`): the reader is older than the lookup.
    """
    if returncode == _USAGE_EXIT and _QUERY_UNKNOWN.search(stderr):
        return LedgerLookupUnavailable(
            UNSUPPORTED_QUERY,
            "the installed reader node has no --query ruling-since",
        )
    status = _READER_STATUS.search(stderr)
    reason = _READER_REASON.search(stderr)
    if status is None:
        tail = stderr.strip()[-_STDERR_TAIL_CHARS:] or "stderr was empty"
        return LedgerLookupUnavailable(
            "crash", f"the reader node exited {returncode} with no READER line: {tail}"
        )
    why = reason["reason"] if reason else "none"
    detail = (
        f"the reader node exited {returncode}, status={status['status']} reason={why}"
    )
    if "timeout" in why:
        return LedgerLookupUnavailable("timeout", detail)
    if (
        status["status"] in {"stale", "not-moved"}
        or "refused" in why
        or "without-watermark" in why
    ):
        return LedgerLookupUnavailable("missing-state", detail)
    return LedgerLookupUnavailable("crash", detail)


#: The reader's own account of its answer: ``watermark_age_s=<n>`` and ``max_age_s=<n>`` on its READER line.
_WATERMARK_AGE = re.compile(r"^READER .*?\bwatermark_age_s=(?P<age>\d+)", re.M)
_MAX_AGE = re.compile(r"^READER .*?\bmax_age_s=(?P<age>\d+)", re.M)


class ModelLookupAnswer(NamedTuple):
    """The rows of an answered lookup and how far behind the ledger the reader's projection was (OMN-18645)."""

    rows: list[str]
    watermark_age_s: int | None
    max_age_s: int | None


def read_rulings_since(
    reader: str,
    lane: str,
    since: str = "",
    *,
    interpreter: str = "",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
) -> list[str]:
    """The rows of :func:`read_rulings_answer`, without the reader's watermark."""
    return read_rulings_answer(
        reader,
        lane,
        since,
        interpreter=interpreter,
        environ=environ,
        timeout_s=timeout_s,
    ).rows


def read_rulings_answer(
    reader: str,
    lane: str,
    since: str = "",
    *,
    interpreter: str = "",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
) -> ModelLookupAnswer:
    """The lane's newest CLAIM row, then the RULING rows and the lane's ACK rows since it (OMN-18645).

    One direct lookup on the query node (``--query ruling-since``): the CLAIM by key and the rows
    by the row_ts index, never a window of rows parsed. ``since`` (a ledger stamp) reaches back
    past the CLAIM for rulings observed earlier that still owe an ACK. The first output line is the
    node's summary line and is dropped. Only exit 0 answers: anything else raises
    :class:`LedgerLookupUnavailable` naming a timeout, missing state or a crash.
    """
    env = dict(os.environ if environ is None else environ)
    try:
        bound = reader_timeout_s(env, timeout_s)
    except LedgerRowsUnavailable as exc:
        raise LedgerLookupUnavailable("crash", str(exc)) from exc
    python = reader_interpreter(env, interpreter)
    if not python:
        raise LedgerLookupUnavailable(
            "crash", "no interpreter for the work-ledger reader node"
        )
    argv = [python, "-m", READER_MODULE, "--reader", reader, "--query", "ruling-since"]
    argv += ["--lane", lane]
    if since:
        argv += ["--since", since]
    try:
        done = run(
            argv,
            capture_output=True,
            text=True,
            env=env,
            timeout=bound,
            check=False,
        )
    except TimeoutExpired as exc:
        raise LedgerLookupUnavailable(
            "timeout",
            f"the reader node did not answer within its {bound:g} s bound",
        ) from exc
    except (OSError, SubprocessError) as exc:
        raise LedgerLookupUnavailable(
            "crash", f"the reader node could not run ({exc})"
        ) from exc
    if done.returncode != 0:
        raise lookup_failure(done.returncode, done.stderr)
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    rows = [line for line in lines if not line.startswith("RULINGS-SINCE ")]
    age = _WATERMARK_AGE.search(done.stderr)
    cap = _MAX_AGE.search(done.stderr)
    return ModelLookupAnswer(
        rows, int(age["age"]) if age else None, int(cap["age"]) if cap else None
    )

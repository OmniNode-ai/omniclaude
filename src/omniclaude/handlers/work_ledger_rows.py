# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Rows of the work ledger from the work-ledger reader node, for callers that open no file (OMN-26330).

Lifted out of ``scripts/worktree_auto_prune.py`` and the git admission handler, both baselined files
that may only shrink. The node runs under its own interpreter, so it is a subprocess and never an
import. An answer is the node's own rows: not moved (exit 3), unreadable (exit 69), no interpreter and
a read past the bound each raise :class:`LedgerRowsUnavailable`, never an empty list, because no rows
reads exactly like a clean bill of health and the ledger file is never read in its place.

Exit 1 is the node's stale answer, but it is also what a Python process that dies on an unhandled
exception exits with, and a crash prints no rows (OMN-26641). Exit 1 therefore counts as an answer only
when the node's own ``READER`` line on stderr says ``status=ok`` or ``status=no-match``; a traceback,
a missing overlay, no ``READER`` line and a ``stale`` status all raise.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from subprocess import SubprocessError, TimeoutExpired, run

READER_MODULE = "omnimarket.nodes.node_work_ledger_reader_effect"
#: The contract that declares the bound of one reader node call (OMN-28039), and the operator
#: overlay variable that replaces it. No bound is spelled in this module.
_READER_CONTRACT_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "contract_work_ledger_reader.json"
)
READER_BOUND_OVERLAY_VARIABLE = "OMNICLAUDE_WORK_LEDGER_READER_TIMEOUT_S"
#: The ``status`` cells of a ``READER`` line that make exit 1 an answer (anything else is not one).
#: The node answers no window past 30 days.
CLAIM_ROWS_CEILING_HOURS = 24 * 30
EXIT_ONE_ANSWER_STATUSES = frozenset({"ok", "no-match"})
#: Characters of the reader's stderr kept on a refusal, so the cause rides the message and no more.
STDERR_TAIL_CHARS = 400
_OPEN_CLAIMS_HEADING = re.compile(
    r"^open-claims since=\S+ claims=\d+ open=(?P<open>\d+)\b"
)
_READER_STATUS = re.compile(r"^READER reader=\S+ .*?\bstatus=(?P<status>[\w-]+)", re.M)


class LedgerRowsUnavailable(OSError):
    """The work-ledger reader node did not answer the rows read."""


def reader_timeout_s(
    environ: Mapping[str, str] | None = None, declared: float | None = None
) -> float:
    """The bound in seconds of one reader node call: the caller's, the overlay's, then the contract's.

    A bound that is not a positive finite number, in the overlay or the contract, raises
    :class:`LedgerRowsUnavailable` and never falls back to a value spelled here.
    """
    env = os.environ if environ is None else environ
    overlay = env.get(READER_BOUND_OVERLAY_VARIABLE, "").strip()
    try:
        if declared is not None:
            bound = float(declared)
        elif overlay:
            bound = float(overlay)
        else:
            contract = json.loads(_READER_CONTRACT_PATH.read_text(encoding="utf-8"))
            bound = float(contract["reader"]["call_timeout_seconds"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LedgerRowsUnavailable(
            f"the reader call bound is unreadable ({exc}); contract {_READER_CONTRACT_PATH.name}, "
            f"overlay {READER_BOUND_OVERLAY_VARIABLE}"
        ) from exc
    if not math.isfinite(bound) or bound <= 0:
        raise LedgerRowsUnavailable(
            f"the reader call bound must be positive, got {bound!r}"
        )
    return bound


def reader_answered(returncode: int, stderr: str) -> bool:
    """Whether the reader node answered: exit 0, or exit 1 with a ``READER`` line of an answering status."""
    if returncode == 0:
        return True
    if returncode != 1:
        return False
    return any(
        found["status"] in EXIT_ONE_ANSWER_STATUSES
        for found in _READER_STATUS.finditer(stderr)
    )


def reader_interpreter(environ: Mapping[str, str], declared: str = "") -> str:
    """The python that runs the reader node: the caller's, the host's, then the registry's venv."""
    named = declared.strip() or (
        environ.get("ONEX_LEDGER_READER_PYTHON")
        or environ.get("ONEX_LEDGER_BUS_APPEND_COMMAND")
        or ""
    )
    words = shlex.split(named)
    if words:
        return words[0]
    home = environ.get("OMNI_HOME", "").strip()
    venv = Path(home, ".onex-dispatch-venv", "bin", "python") if home else None
    return str(venv) if venv is not None and os.access(venv, os.X_OK) else ""


def _run_reader(
    reader: str,
    query: str,
    query_args: Sequence[str],
    *,
    interpreter: str,
    environ: Mapping[str, str] | None,
    timeout_s: float | None,
) -> list[str]:
    """The stdout lines of one reader node call; an unanswered call raises :class:`LedgerRowsUnavailable`."""
    env = dict(os.environ if environ is None else environ)
    bound = reader_timeout_s(env, timeout_s)
    python = reader_interpreter(env, interpreter)
    if not python:
        raise LedgerRowsUnavailable("no interpreter for the work-ledger reader node")
    argv = [python, "-m", READER_MODULE, "--reader", reader, "--query", query]
    argv += list(query_args)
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
        raise LedgerRowsUnavailable(
            f"the reader node timed out after its {bound:g} s bound"
        ) from exc
    except (OSError, SubprocessError) as exc:
        raise LedgerRowsUnavailable(f"the reader node did not answer ({exc})") from exc
    if not reader_answered(done.returncode, done.stderr):
        tail = (done.stderr or "").strip()[-STDERR_TAIL_CHARS:]
        detail = f"; stderr tail: {tail}" if tail else "; stderr was empty"
        raise LedgerRowsUnavailable(
            f"the reader node exited {done.returncode} without an answering READER line{detail}"
        )
    return [line for line in done.stdout.splitlines() if line.strip()]


def read_rows(
    reader: str,
    window_hours: int,
    kinds: Sequence[str] = (),
    *,
    interpreter: str = "",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
    row_lanes: Sequence[str] = (),
) -> list[str]:
    """The ledger rows of the last ``window_hours`` hours (one ``--kind`` per entry of ``kinds``).

    ``row_lanes`` keeps only the rows of those lanes (one ``--row-lane`` each): the node scans every
    row of the window either way, but it prints and parses only the rows of the named lanes.
    """
    query_args = ["--window-hours", str(window_hours)]
    for kind in kinds:
        query_args += ["--kind", kind]
    for lane in row_lanes:
        query_args += ["--row-lane", lane]
    return _run_reader(
        reader,
        "rows",
        query_args,
        interpreter=interpreter,
        environ=environ,
        timeout_s=timeout_s,
    )


def read_open_claim_lines(
    reader: str,
    window_hours: int,
    *,
    interpreter: str = "",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
) -> list[str]:
    """The ``OPEN-CLAIM`` lines of the work ledger's open-claims projection, claims opened in the last ``window_hours`` hours.

    The projection is a point query on the bus (a CLAIM no later TERMINAL closed), so it answers in
    seconds where a ``rows`` read of the same window scans every CLAIM and TERMINAL row of it and
    times out on a lab host (OMN-20544). The answer is checked against its own headings: each page
    of the projection opens with ``open-claims ... open=<n>``, and the lines that follow must be
    exactly that many ``OPEN-CLAIM`` lines. No heading, or a count that does not match, is a
    refusal and never a shorter open set, because a cut-short set reads as a clean bill of health.
    """
    lines = _run_reader(
        reader,
        "open-claims",
        ["--window-hours", str(window_hours)],
        interpreter=interpreter,
        environ=environ,
        timeout_s=timeout_s,
    )
    headings = [m for line in lines if (m := _OPEN_CLAIMS_HEADING.match(line))]
    claims = [line for line in lines if line.startswith("OPEN-CLAIM ")]
    if not headings:
        raise LedgerRowsUnavailable(
            "the open-claims answer carries no heading line, so it is not an answer"
        )
    declared = sum(int(m["open"]) for m in headings)
    if declared != len(claims):
        raise LedgerRowsUnavailable(
            f"the open-claims answer declares {declared} open claim(s) and carries {len(claims)}"
        )
    return claims


_OPEN_CLAIM_LINE = re.compile(
    r"^OPEN-CLAIM lane=(?P<lane>\S+) claim=(?P<stamp>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) db:\S+ "
    r"ticket=(?P<ticket>\S+) pr=(?P<pr>\S+) plan=(?P<plan>\S+)(?P<rest>.*)$"
)


def open_claim_rows(lines: Sequence[str]) -> list[str]:
    """One ledger-shaped ``CLAIM`` row per ``OPEN-CLAIM`` line, for a caller that parses CLAIM rows.

    The row keeps the claim's own timestamp, lane, ticket, pr and plan cells and the rest of the
    line (host, run, leases), so the ticket a caller finds in it is every ticket the projection
    names. A closed claim is not in the projection, so no ``TERMINAL`` row follows. A line that is
    not in the projection's shape raises :class:`LedgerRowsUnavailable`: a shape this reader does not
    know is not a claim to skip.
    """
    rows: list[str] = []
    for line in lines:
        found = _OPEN_CLAIM_LINE.match(line)
        if found is None:
            raise LedgerRowsUnavailable(
                f"an OPEN-CLAIM line is not in the projection's shape: {line[:120]}"
            )
        rows.append(
            f"{found['stamp']} | CLAIM | lane={found['lane']} | ticket={found['ticket']} "
            f"| pr={found['pr']} | plan={found['plan']} |{found['rest']}"
        )
    return rows


def read_open_claim_rows(
    reader: str,
    window_hours: int,
    *,
    interpreter: str = "",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
) -> list[str]:
    """The open claims of the last ``window_hours`` hours as ledger-shaped ``CLAIM`` rows."""
    return open_claim_rows(
        read_open_claim_lines(
            reader,
            window_hours,
            interpreter=interpreter,
            environ=environ,
            timeout_s=timeout_s,
        )
    )


def read_claim_fence_rows(
    fence_days: float,
    interpreter: str = "",
    *,
    reader: str = "worktree-auto-prune",
    environ: Mapping[str, str] | None = None,
    timeout_s: float | None = None,
) -> list[str] | None:
    """The ``CLAIM`` rows of the last ``fence_days`` days, closed claims included, up to the node's 30 day ceiling.

    ``None`` when the node did not answer (said on stderr): the caller holds what the fence guards,
    and never reads an unanswered fence as no claim.
    """
    hours = min(CLAIM_ROWS_CEILING_HOURS, math.ceil(fence_days * 24))
    try:
        return read_rows(
            reader,
            hours,
            ("CLAIM",),
            interpreter=interpreter,
            environ=environ,
            timeout_s=timeout_s,
        )
    except LedgerRowsUnavailable as exc:
        sys.stderr.write(f"  claim fence rows unreadable ({exc})\n")
        return None

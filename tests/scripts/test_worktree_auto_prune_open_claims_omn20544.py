# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The pruner's claim read is the open-claims projection, never a scan of the window (OMN-20544).

On a lab host the CLAIM and TERMINAL rows of a 720 hour window took longer than the reader's bound,
so every run ended "ledger not readable" and no ``would_remove`` was ever produced. The classifier
reads the bus projection of open claims instead, which answers in seconds, and the same read again
before each removal. A ``rows`` read is still made by the rescue-only claim fence, for the fence
window only.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from omniclaude.handlers.work_ledger_rows import (
    LedgerRowsUnavailable,
    open_claim_rows,
    read_open_claim_lines,
)

pytestmark = pytest.mark.unit

_MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "worktree_auto_prune.py"
)


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("worktree_auto_prune", _MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = _load_module()

_HEADING = (
    "open-claims since=2026-11-16T00:00:00Z claims=2 open={open} "
    "ledger-newest=2026-12-16T01:00:00Z now=2026-12-16T01:30:00Z"
)
_CLAIM = (
    "OPEN-CLAIM lane={lane} claim=2026-12-16T00:28:46Z db:row-1 ticket={ticket} "
    "pr=none plan=none newest-row=2026-12-16T01:00:00Z kind=STATUS age=30m rows=4 "
    "host=none run=none leases=none liveness=unknown"
)


def _reader(tmp_path: Path, rows_body: str, claims_body: str) -> str:
    """A reader that answers ``rows`` with ``rows_body`` and ``open-claims`` with ``claims_body``."""
    script = tmp_path / "reader"
    script.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *--query\\ rows*) {rows_body} ;;\n"
        f"  *--query\\ open-claims*) {claims_body} ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def _answer(*lines: str) -> str:
    return "printf '%s\\n' " + " ".join(f"'{line}'" for line in lines)


class TestOpenClaimsRead:
    def test_the_read_asks_the_projection_for_its_window_and_no_row_kinds(
        self, tmp_path: Path
    ) -> None:
        log = tmp_path / "argv.log"
        reader = _reader(
            tmp_path,
            "exit 69",
            f'echo "$*" > "{log}"; ' + _answer(_HEADING.format(open=0)),
        )
        assert read_open_claim_lines("r", 720, interpreter=reader, environ={}) == []
        argv = log.read_text(encoding="utf-8")
        assert "--reader r --query open-claims --window-hours 720" in argv
        assert "--kind" not in argv

    def test_every_open_claim_line_is_returned_and_the_heading_is_not(
        self, tmp_path: Path
    ) -> None:
        reader = _reader(
            tmp_path,
            "exit 69",
            _answer(
                _HEADING.format(open=2),
                _CLAIM.format(lane="lane-a", ticket="OMN-1"),
                _CLAIM.format(lane="lane-b", ticket="OMN-2,OMN-3"),
            ),
        )
        lines = read_open_claim_lines("r", 720, interpreter=reader, environ={})
        assert [line.split()[1] for line in lines] == ["lane=lane-a", "lane=lane-b"]

    def test_an_answer_with_no_heading_is_unavailable(self, tmp_path: Path) -> None:
        reader = _reader(
            tmp_path, "exit 69", _answer(_CLAIM.format(lane="a", ticket="OMN-1"))
        )
        with pytest.raises(LedgerRowsUnavailable, match="no heading"):
            read_open_claim_lines("r", 720, interpreter=reader, environ={})

    def test_a_cut_short_answer_is_unavailable_not_a_smaller_open_set(
        self, tmp_path: Path
    ) -> None:
        reader = _reader(
            tmp_path,
            "exit 69",
            _answer(
                _HEADING.format(open=2), _CLAIM.format(lane="lane-a", ticket="OMN-1")
            ),
        )
        with pytest.raises(LedgerRowsUnavailable, match="declares 2"):
            read_open_claim_lines("r", 720, interpreter=reader, environ={})

    def test_a_reader_that_did_not_answer_is_unavailable(self, tmp_path: Path) -> None:
        reader = _reader(tmp_path, "exit 69", "exit 69")
        with pytest.raises(LedgerRowsUnavailable):
            read_open_claim_lines("r", 720, interpreter=reader, environ={})


class TestOpenClaimRows:
    def test_a_claim_row_carries_every_ticket_the_projection_names(self) -> None:
        rows = open_claim_rows([_CLAIM.format(lane="lane-b", ticket="OMN-2,OMN-3")])
        parsed = mod.parse_ledger_claims(rows)
        assert set(parsed) == {"OMN-2", "OMN-3"}
        (claim,) = parsed["OMN-3"][1]
        assert claim.lane == "lane-b"
        assert claim.stamp == "2026-12-16T00:28:46Z"

    def test_a_line_in_a_shape_the_reader_does_not_know_is_unavailable(self) -> None:
        with pytest.raises(LedgerRowsUnavailable):
            open_claim_rows(["OPEN-CLAIM lane=x liveness=unknown"])


class TestPrunerReadsTheProjection:
    def test_a_slow_rows_read_does_not_stop_the_classifier(
        self, tmp_path: Path
    ) -> None:
        """The reader's ``rows`` answer is the one that timed out on h201 (here: unreadable)."""
        root = tmp_path / "omni_worktrees"
        root.mkdir()
        reader = _reader(tmp_path, "exit 69", _answer(_HEADING.format(open=0)))
        assert (
            mod.main(
                [
                    "--worktrees-root",
                    str(root),
                    "--ledger-reader",
                    reader,
                    "--no-fetch",
                    "--no-tracker",
                    "--no-pr-state",
                ]
            )
            == 0
        )

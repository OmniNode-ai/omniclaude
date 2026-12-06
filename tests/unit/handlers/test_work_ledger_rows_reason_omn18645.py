# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A refused reader read carries the reader's own reason, and the publish refusal repeats it (OMN-18645).

Four lanes finished their work and were refused at push because the work-ledger reader exited 69 and the
refusal said only ``exited 69 without an answering READER line``: the stderr that named the cause (a
missing overlay, no broker) was dropped, so no one could tell what to repair.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omniclaude.handlers.work_ledger_rows import LedgerRowsUnavailable, read_rows
from omniclaude.nodes.node_git_effect.handlers.handler_git_admission import (
    ruling_reread_refusal,
)

pytestmark = pytest.mark.unit

CAUSE = "broker unreachable: connection refused at 10.0.0.201:19092"


def _reader(tmp_path: Path, stderr: str, code: int) -> str:
    err = tmp_path / "err.txt"
    err.write_text(stderr, encoding="utf-8")
    script = tmp_path / "reader"
    script.write_text(f'#!/bin/sh\ncat "{err}" >&2\nexit {code}\n', encoding="utf-8")
    script.chmod(0o755)
    return str(script)


def test_exit_69_names_the_exit_cause_and_the_stderr_tail(tmp_path: Path) -> None:
    stderr = "noise line\n" * 20 + f"{CAUSE}\n"
    with pytest.raises(LedgerRowsUnavailable) as raised:
        read_rows("r", 1, interpreter=_reader(tmp_path, stderr, 69), environ={})
    text = str(raised.value)
    assert "exited 69" in text
    assert "unavailable" in text  # the cause of 69, not a bare number
    assert CAUSE in text
    assert text.count("noise line") < 20  # a tail, not the whole stream


def test_an_empty_stderr_says_so_instead_of_dropping_the_field(tmp_path: Path) -> None:
    with pytest.raises(LedgerRowsUnavailable) as raised:
        read_rows("r", 1, interpreter=_reader(tmp_path, "", 69), environ={})
    assert "stderr empty" in str(raised.value)


def test_the_publish_refusal_repeats_the_reader_reason(tmp_path: Path) -> None:
    environ = {
        "ONEX_LANE": "lane-x",
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "ONEX_LEDGER_READER_PYTHON": _reader(tmp_path, f"{CAUSE}\n", 69),
    }
    refusal = ruling_reread_refusal(environ, str(tmp_path))
    assert refusal is not None
    assert "BLOCKED (OMN-18645)" in refusal
    assert "exited 69" in refusal
    assert CAUSE in refusal

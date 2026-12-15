# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The ledger test-write guard judges work.ledger.row_accepted (OMN-27212).

The pinned omnimarket names its ledger event ``work.ledger.row_accepted``, which the old
``work.ledger.typed.`` prefix let through. A test emitting it to a daemon outside the temporary
directory must be refused.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omniclaude.handlers import handler_ledger_write_guard as guard


def test_row_accepted_event_to_real_socket_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(guard, "_temp_root", scratch.resolve)
    monkeypatch.setattr(guard, "test_context", lambda: "ONEX_TEST_CONTEXT")
    with pytest.raises(guard.LedgerTestWriteRefused):
        guard.check_emit_event("work.ledger.row_accepted", str(tmp_path / "real.sock"))

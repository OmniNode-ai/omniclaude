# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-24239: alert-channel.sh no longer carries its retired history comment block."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SCRIPT = (
    Path(__file__).resolve().parents[4] / "plugins/onex/hooks/scripts/alert-channel.sh"
)


def test_history_block_is_gone() -> None:
    assert "Why this file exists" not in SCRIPT.read_text()


def test_script_still_parses() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_send_section_comment_block_is_gone() -> None:
    text = SCRIPT.read_text()
    assert "Slack Web API via bot token — the sole delivery channel" not in text
    assert "no fallback channel." not in text

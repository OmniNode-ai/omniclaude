# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The journal migration handler passes the topic-literal gates (OMN-20109).

CI's ``Arch: onex.* topic naming convention`` and ``Aislop Sweep`` flag a
topic-shaped string literal in ``src/``. The handler recognises a legacy
fully-qualified topic by its namespace segment, so it needs no such literal.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[3]
_HANDLER = (
    _ROOT
    / "src/omniclaude/nodes/node_hook_refusal_record_effect/handlers"
    / "handler_journal_legacy_migration.py"
)


def _load_validator() -> ModuleType:
    path = _ROOT / "scripts/validation/validate_topic_naming.py"
    spec = importlib.util.spec_from_file_location("validate_topic_naming", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_topic_naming_gate_accepts_handler() -> None:
    assert _load_validator().check_file(_HANDLER) == []


def test_aislop_hardcoded_topic_grep_finds_nothing_in_handler() -> None:
    hits = [
        n
        for n, line in enumerate(_HANDLER.read_text().splitlines(), 1)
        if re.search(r'"onex\.', line)
    ]
    assert hits == []

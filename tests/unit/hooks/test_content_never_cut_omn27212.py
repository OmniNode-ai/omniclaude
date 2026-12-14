# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-27212: a content item is chunked whole, never cut at a size cap.

RULING 2026-12-04T18:43:06Z (full content, required for everyone) and RULING
2026-12-06T22:19:23Z (the full payload of every hook event). Before this change a
content item longer than ``max_content_chars`` (2 MiB) was cut and flagged
``truncated``, so its tail reached no store at all. The broker's message cap is
met by ``chunk_chars`` alone.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_resolver() -> ModuleType:
    path = _REPO_ROOT / "src" / "omniclaude" / "hooks" / "capture_redaction.py"
    spec = importlib.util.spec_from_file_location("omn27212_capture_redaction", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_content_over_the_old_cap_is_published_whole_in_chunks() -> None:
    resolver = _load_resolver()
    topic = next(
        t
        for t, p in resolver.load_contract().topics.items()
        if p.content_policy is not None
    )
    text = ("0123456789abcdef" * 1024) * 192  # 3 MiB, over the 2 MiB cap

    plan = resolver.plan_content_chunks(text, topic)

    assert "".join(plan.chunks) == text
    assert plan.truncated is False
    assert plan.original_chars == len(text)
    assert plan.content_sha256 == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert all(len(c) <= 65536 for c in plan.chunks), "each chunk stays under the cap"

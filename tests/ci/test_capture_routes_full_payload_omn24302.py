# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Hook capture routes publish the full payload (OMN-24302).

RULING 2026-12-06T22:19:23Z: the operator never decided to redact; hook capture stores
the full payload of every hook event. ``src/omniclaude/validation/checker_capture_routes_full_payload.py``
reads the Python registry and the deployed registry and refuses a ``transform`` on a
capture route. Each check takes source text, so each has a negative control, and the
positive control counts the routes it inspected.

The operator's yes of 2026-12-31 (group DM), for keys and passwords only: the gate also demands the
mask of OMN-19551 in ``append_event`` and still refuses any other change of the content.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "src/omniclaude/validation/checker_capture_routes_full_payload.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_capture_routes", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_registries_have_no_capture_transform() -> None:
    mod = _load()
    violations, inspected = mod.check(REPO)
    assert violations == []
    assert inspected == mod.EXPECTED_ROUTES


def test_python_registry_with_transform_is_refused() -> None:
    mod = _load()
    source = (REPO / mod.PY_REGISTRY).read_text(encoding="utf-8")
    marker = "topic_base=TopicBase.CONTENT_CAPTURED,"
    assert marker in source
    bad = source.replace(marker, marker + " transform=redact_capture,", 1)
    violations, _ = mod.check_python_source(bad)
    assert any("content.captured" in v for v in violations)


def test_deployed_registry_with_transform_is_refused() -> None:
    mod = _load()
    bad = (
        "events:\n  hook.event:\n    fan_out:\n"
        "      - topic: t\n        transform: redact_capture\n"
    )
    violations, _ = mod.check_yaml_source(bad)
    assert any("hook.event" in v for v in violations)


_MASK_LINE = "    payload = {**mask_secret_values(rest), **kept}\n"
_LAST_LINE = "    return turn_id\n"


def test_the_appender_masks_before_both_queue_writes() -> None:
    mod = _load()
    source = (REPO / mod.APPENDER).read_text(encoding="utf-8")
    assert mod.check_append_source(source) == ([], 2)


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        (_MASK_LINE, "    payload = {**rest, **kept}\n", "does not mask"),
        (_MASK_LINE, "    if actor:\n    " + _MASK_LINE, "does not mask"),
        (_LAST_LINE, _MASK_LINE + _LAST_LINE, "does not mask"),
        (_MASK_LINE, _MASK_LINE + "    payload = redact_capture(payload)\n", "redact"),
        (
            _MASK_LINE,
            _MASK_LINE + "    payload['c'] = hashlib.sha256(b'').hexdigest()\n",
            "sha256",
        ),
        (_MASK_LINE, _MASK_LINE + "    payload['c'] = str(payload)[:100]\n", "cuts"),
    ],
    ids=["no_mask", "mask_can_be_skipped", "second_mask", "redaction", "hash", "cut"],
)
def test_an_appender_without_the_mask_or_with_another_change_is_refused(
    old: str, new: str, said: str
) -> None:
    mod = _load()
    source = (REPO / mod.APPENDER).read_text(encoding="utf-8")
    assert source.count(old) == 1
    violations, _ = mod.check_append_source(source.replace(old, new))
    assert any(said in v for v in violations), violations


def test_a_mask_after_the_queue_write_is_refused() -> None:
    mod = _load()
    source = (REPO / mod.APPENDER).read_text(encoding="utf-8")
    late = source.replace(_MASK_LINE, "").replace(_LAST_LINE, _MASK_LINE + _LAST_LINE)
    assert late != source
    violations, _ = mod.check_append_source(late)
    assert any("does not mask" in v for v in violations)

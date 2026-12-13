# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Hook capture routes publish the full payload (OMN-24302).

RULING 2026-12-06T22:19:23Z: the operator never decided to redact; hook capture stores
the full payload of every hook event. ``src/omniclaude/validation/checker_capture_routes_full_payload.py``
reads the Python registry and the deployed registry and refuses a ``transform`` on a
capture route. Each check takes source text, so each has a negative control, and the
positive control counts the routes it inspected.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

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

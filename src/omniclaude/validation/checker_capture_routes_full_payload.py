#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Hook capture routes publish the full payload (OMN-24302).

RULING 2026-12-06T22:19:23Z: the operator never decided to redact; hook capture stores
the full payload of every hook event, with no redaction step in the capture, emit or
projection path. This gate reads the two registries the emit drainer publishes from,
``src/omniclaude/hooks/event_registry.py`` and
``plugins/onex/lib/event_registry/omniclaude.yaml``, and refuses a ``transform`` other
than ``None``/``passthrough`` on any capture route. It parses source text only, so it
needs no package import.

Exit 0 when clean, 1 with one line per offending route.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
PY_REGISTRY = "src/omniclaude/hooks/event_registry.py"
YAML_REGISTRY = "plugins/onex/lib/event_registry/omniclaude.yaml"

CAPTURE_EVENT_TYPES = (
    "content.captured",
    "hook.event",
    "session.started",
    "session.ended",
    "prompt.submitted",
    "tool.executed",
)

# content.captured and hook.event are owned by omnimarket's emit registry, so the
# deployed omniclaude.yaml holds the other four: 6 routes in Python plus 4 in YAML.
EXPECTED_ROUTES = 10

_NO_TRANSFORM = (None, "passthrough")


def check_python_source(source: str) -> tuple[list[str], int]:
    """Return (violations, routes inspected) for the Python registry text."""
    tree = ast.parse(source)
    violations: list[str] = []
    inspected = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values, strict=True):
            if not (
                isinstance(key, ast.Constant)
                and key.value in CAPTURE_EVENT_TYPES
                and isinstance(value, ast.Call)
            ):
                continue
            inspected += 1
            for call in ast.walk(value):
                if not isinstance(call, ast.keyword) or call.arg != "transform":
                    continue
                if not (
                    isinstance(call.value, ast.Constant)
                    and call.value.value in _NO_TRANSFORM
                ):
                    violations.append(
                        f"{PY_REGISTRY}: {key.value!s} names a transform"
                        f" ({ast.unparse(call.value)})"
                    )
    return violations, inspected


def check_yaml_source(text: str) -> tuple[list[str], int]:
    """Return (violations, routes inspected) for the deployed registry text."""
    events = (yaml.safe_load(text) or {}).get("events") or {}
    violations: list[str] = []
    inspected = 0
    for event_type in CAPTURE_EVENT_TYPES:
        if event_type not in events:
            continue
        inspected += 1
        for rule in events[event_type].get("fan_out") or []:
            if rule.get("transform") not in _NO_TRANSFORM:
                violations.append(
                    f"{YAML_REGISTRY}: {event_type} names transform"
                    f" {rule['transform']!r}"
                )
    return violations, inspected


def check(root: Path) -> tuple[list[str], int]:
    py_v, py_n = check_python_source((root / PY_REGISTRY).read_text(encoding="utf-8"))
    yml_v, yml_n = check_yaml_source((root / YAML_REGISTRY).read_text(encoding="utf-8"))
    return py_v + yml_v, py_n + yml_n


def main() -> int:
    violations, inspected = check(REPO_ROOT)
    if inspected != EXPECTED_ROUTES:
        violations.append(
            f"inspected {inspected} capture routes, expected {EXPECTED_ROUTES}"
        )
    for line in violations:
        sys.stderr.write(line + "\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())

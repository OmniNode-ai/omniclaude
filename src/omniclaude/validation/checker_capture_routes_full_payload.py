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

The operator's yes of 2026-12-31 (group DM) changes that ruling for keys and passwords only
(OMN-19551): they are masked on the machine, before the local queue. So the gate also reads
``append_event``, the one door to that queue, and refuses it when the mask is missing, comes
after a queue write, or is joined by any other cut, hash or redaction.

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
APPENDER = "plugins/onex/hooks/lib/hook_emit_append.py"
MASK = "mask_secret_values"
_QUEUE_WRITES = frozenset({"journal.append", "journal.defer"})
#: Parts of a call name that say the content is changed in some other way.
_OTHER_CHANGES = ("redact", "scrub", "sanitiz", "mask", "hash", "sha", "md5", "truncat")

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


def check_append_source(source: str) -> tuple[list[str], int]:
    """Return (violations, queue writes inspected) for the appender's text."""
    append = next(
        (
            node
            for node in ast.parse(source).body
            if isinstance(node, ast.FunctionDef) and node.name == "append_event"
        ),
        None,
    )
    if append is None:
        return [f"{APPENDER}: append_event is missing"], 0
    calls = [node for node in ast.walk(append) if isinstance(node, ast.Call)]
    writes = [c for c in calls if ast.unparse(c.func) in _QUEUE_WRITES]
    # The mask counts only as a top-level statement that sets the payload: one inside
    # a condition could be skipped.
    masks = [
        stmt.lineno
        for stmt in append.body
        if isinstance(stmt, ast.Assign)
        and ast.unparse(stmt.targets[0]) == "payload"
        and any(
            isinstance(c, ast.Call) and ast.unparse(c.func) == MASK
            for c in ast.walk(stmt.value)
        )
    ]
    violations: list[str] = []
    if len(masks) != 1 or any(w.lineno < masks[0] for w in writes):
        violations.append(
            f"{APPENDER}: append_event does not mask keys and passwords ({MASK}) before the queue"
        )
    for call in calls:
        name = ast.unparse(call.func)
        if name != MASK and any(part in name.lower() for part in _OTHER_CHANGES):
            violations.append(
                f"{APPENDER}: append_event changes the content with {name}"
            )
    violations.extend(
        f"{APPENDER}: append_event cuts the content ({ast.unparse(node)})"
        for node in ast.walk(append)
        if isinstance(node, ast.Slice)
    )
    return violations, len(writes)


def check(root: Path) -> tuple[list[str], int]:
    py_v, py_n = check_python_source((root / PY_REGISTRY).read_text(encoding="utf-8"))
    yml_v, yml_n = check_yaml_source((root / YAML_REGISTRY).read_text(encoding="utf-8"))
    return py_v + yml_v, py_n + yml_n


def main() -> int:
    violations, inspected = check(REPO_ROOT)
    appender = (REPO_ROOT / APPENDER).read_text(encoding="utf-8")
    append_violations, writes = check_append_source(appender)
    violations += append_violations
    if writes != len(_QUEUE_WRITES):
        violations.append(
            f"inspected {writes} queue writes, expected {len(_QUEUE_WRITES)}"
        )
    if inspected != EXPECTED_ROUTES:
        violations.append(
            f"inspected {inspected} capture routes, expected {EXPECTED_ROUTES}"
        )
    for line in violations:
        sys.stderr.write(line + "\n")
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())

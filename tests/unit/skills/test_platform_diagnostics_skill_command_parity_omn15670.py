# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Canonical-copy parity for platform-diagnostics skill commands (OMN-15670)."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parents[3]
_SKILL_ROOT = _REPO_ROOT / "plugins" / "onex" / "skills"
_SKILL_PATHS = {
    "system_status": _SKILL_ROOT / "system_status" / "SKILL.md",
    "hook_health_alert": _SKILL_ROOT / "hook_health_alert" / "SKILL.md",
}
_DIRECT_MODULE_PREFIX = [
    "uv",
    "run",
    "--project",
    "${OMNI_HOME:?set OMNI_HOME}/omniclaude",
    "python",
    "-m",
    "omnimarket.nodes.node_platform_diagnostics",
]
_EXPECTED_OPTIONS = {
    "system_status": {
        ("--dimensions=RUNTIME_NODES,HOOK_HEALTH",),
        ("--dry-run",),
    },
    "hook_health_alert": {
        ("--dimensions=HOOK_HEALTH",),
        ("--dimensions=HOOK_HEALTH", "--dry-run"),
    },
}


def _diagnostics_commands(path: Path) -> list[list[str]]:
    content = path.read_text(encoding="utf-8")
    commands = [
        match.group("command").strip()
        for match in re.finditer(
            r"```bash\n(?P<command>.*?)\n```",
            content,
            flags=re.DOTALL,
        )
        if "node_platform_diagnostics" in match.group("command")
    ]
    return [shlex.split(command.replace("\\\n", " ")) for command in commands]


@pytest.mark.unit
@pytest.mark.parametrize("skill_name", sorted(_SKILL_PATHS))
def test_every_canonical_diagnostics_advertisement_uses_the_direct_module_shape(
    skill_name: str,
) -> None:
    commands = _diagnostics_commands(_SKILL_PATHS[skill_name])

    assert len(commands) == 2
    assert all(
        command[: len(_DIRECT_MODULE_PREFIX)] == _DIRECT_MODULE_PREFIX
        for command in commands
    )
    assert {
        tuple(command[len(_DIRECT_MODULE_PREFIX) :]) for command in commands
    } == _EXPECTED_OPTIONS[skill_name]

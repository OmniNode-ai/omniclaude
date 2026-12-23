# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Every declared onex floor is omninode-onex 0.0.3 (OMN-26620).

The onex plugin's delegation hook and its --developer-hooks install arrived
with onex 0.0.3. A plugin that still told a customer to install
omninode-onex>=0.0.2 (or 0.0.1.post2) would accept an onex that cannot run
them. The floor lives in six places that the session-start pin check, the
plugin loader and the marketplace each read; a release that raises one and
leaves another behind sends two install lines for one plugin.

Amended 2026-12-17 (OMN-26044, OMN-27757): the floor is 0.0.5. With a 0.0.3
floor an unpinned pip or pipx resolve backtracked to onex 0.0.4, whose
omnimarket 0.4.344 has the sign-in gate on, so every local command refused
with "Sign in first". 0.0.5 is the first release on the gate-off omnimarket
that pip cannot step below.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
FLOOR = "0.0.5"
COMPAT = (
    ROOT / "plugins" / "onex" / "plugin-compat.yaml",
    ROOT / "plugins" / "onex-delegate" / "plugin-compat.yaml",
)
MANIFESTS = (
    ROOT / "plugins" / "onex" / ".claude-plugin" / "plugin.json",
    ROOT / "plugins" / "onex-delegate" / ".claude-plugin" / "plugin.json",
    ROOT / ".claude-plugin" / "marketplace.json",
    ROOT / "plugins" / ".claude-plugin" / "marketplace.json",
)
SKILLS = (
    ROOT / "plugins" / "onex" / "skills" / "delegate" / "SKILL.md",
    ROOT / "plugins" / "onex-delegate" / "skills" / "delegate" / "SKILL.md",
    ROOT / "plugins" / "onex" / "skills" / "status" / "SKILL.md",
    ROOT / "plugins" / "onex" / "skills" / "cloud_delegate" / "SKILL.md",
)


def _blocks() -> list[tuple[str, dict[str, object]]]:
    found: list[tuple[str, dict[str, object]]] = []
    for path in COMPAT:
        found.append((path.name, yaml.safe_load(path.read_text())["onex_cli"]))
    for path in MANIFESTS:
        data = json.loads(path.read_text())
        entries = data.get("plugins", [data])
        for entry in entries:
            block = entry.get("requires", {}).get("onex_cli")
            if block is not None:
                found.append((str(path.relative_to(ROOT)), block))
    return found


def _onex_floor(block: dict[str, object]) -> object:
    if block.get("package") == "omninode-onex":
        return block.get("min_version")
    return block.get("console_script_min_version")


def test_every_onex_cli_block_names_the_declared_floor() -> None:
    blocks = _blocks()
    assert len(blocks) >= 6, [name for name, _ in blocks]
    for name, block in blocks:
        assert _onex_floor(block) == FLOOR, (name, block)
        for key in ("install_hint", "install_hint_pipx"):
            if key in block:
                assert f"'omninode-onex>={FLOOR}'" in str(block[key]), (name, key)


def test_no_install_line_names_an_older_onex() -> None:
    older = re.compile(r"omninode-onex\s*>=\s*0\.0\.(?:[0-4]\b|1\.post)")
    for path in (*COMPAT, *MANIFESTS, *SKILLS):
        hits = older.findall(path.read_text())
        assert not hits, (str(path.relative_to(ROOT)), hits)

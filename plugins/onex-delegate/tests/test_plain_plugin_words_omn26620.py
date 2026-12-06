# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The customer plugin describes itself in plain words (OMN-26620, operator
2026-12-06: "make it language clear to users").

Claude Code shows these descriptions in its plugin list, so they are the first
words a customer reads about the plugin.

Failure modes:
  P1  the plugin or its marketplace entry still reads "ONEX customer delegation:
      the delegate skill and the delegation prompt hook; no agents, no commands."
  P2  the plugin.json and the marketplace entries drift apart;
  P3  internal words come back ("ONEX" in capitals, hook, skill, agents).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "Sends your Claude Code tasks to your own models through onex."
MARKETPLACE = "The onex plugin for Claude Code, from OmniNode."
BANNED = re.compile(r"\bONEX\b|hook|skill|agents|commands", re.IGNORECASE)


def _plugin_entry(marketplace: Path) -> dict[str, object]:
    data = json.loads(marketplace.read_text(encoding="utf-8"))
    (entry,) = [p for p in data["plugins"] if p["name"] == "onex"]
    return {"market": data["description"], "plugin": entry["description"]}


def test_the_plugin_says_what_it_does_in_plain_words() -> None:
    manifest = ROOT / "plugins/onex-delegate/.claude-plugin/plugin.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["description"] == PLUGIN


def test_every_marketplace_entry_matches_the_plugin() -> None:
    for marketplace in (
        ROOT / "plugins/.claude-plugin/marketplace.json",
        ROOT / ".claude-plugin/marketplace.json",
    ):
        entry = _plugin_entry(marketplace)
        assert entry["plugin"] == PLUGIN, marketplace
        assert entry["market"] == MARKETPLACE, marketplace


def test_no_internal_words_reach_the_customer() -> None:
    assert not BANNED.search(PLUGIN.replace("onex", ""))
    assert not BANNED.search(MARKETPLACE.replace("onex", ""))
    # Positive control: the old wording is caught.
    assert BANNED.search(
        "ONEX customer delegation: the delegate skill and the delegation prompt hook"
    )

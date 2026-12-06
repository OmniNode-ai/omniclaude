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
  P4  hooks.json's description names internals: "ONEX", "hook", a hook bit
      such as POST_SKILL_DELEGATION_ENFORCER, or a ticket number (PR #3371
      review finding 6).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN = "Sends your Claude Code tasks to your own models through onex."
MARKETPLACE = "The onex plugin for Claude Code, from OmniNode."
HOOK = "Sends your prompt to onex when delegation is on."
BANNED = re.compile(r"\bONEX\b|hook|skill|agents|commands", re.IGNORECASE)
# Words only the team knows: an upper-case switch name or a ticket number.
INTERNAL = re.compile(r"\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|\bOMN-\d+")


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


def _plain(text: str) -> bool:
    return not BANNED.search(text.replace("onex", "")) and not INTERNAL.search(text)


def test_the_hook_file_says_what_it_does_in_plain_words() -> None:
    """P4: Claude Code shows hooks.json's description with the plugin."""
    hooks = ROOT / "plugins/onex-delegate/hooks/hooks.json"
    said = json.loads(hooks.read_text(encoding="utf-8"))["description"]
    assert said == HOOK
    assert _plain(HOOK)
    # Positive control: the description the hook file shipped with is caught.
    assert not _plain(
        "ONEX delegation: every prompt goes to the installed onex first "
        "(UserPromptSubmit), quietly when onex is missing or too old. Disabling "
        "the plugin stops it; the POST_SKILL_DELEGATION_ENFORCER hook bit also "
        "switches it (OMN-26620 AC98)"
    )
    assert not _plain("Sends your prompt to onex. See OMN-26620.")
    assert not _plain("Sends your prompt on when DELEGATION_SWITCH is set.")

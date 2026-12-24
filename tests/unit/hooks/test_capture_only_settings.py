# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The capture-only settings file a headless lab worker loads (OMN-19998).

A landing worker on a lab host runs ``claude -p`` with the omni plugin and none of the onex
plugin's hooks, so none of its tool calls reached the hook-event table: h051 0 of 279 and
h053 0 of 262 tool calls in one measured hour, against 99.6 percent on the operator Mac. Loading
the whole onex plugin would add its guards and mirrors to workers by accident. This file is the
smallest route: ``--settings plugins/onex/hooks/capture_only_settings.json`` registers only the
capture hook, on the same events and matchers ``hooks.json`` gives it, and runs it from the
registry root the worker already exports.

The file is derived from ``hooks.json``, never maintained beside it. These tests rebuild it from
``hooks.json`` and compare, so a capture event added to the plugin without the file is a red test.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_HOOKS_DIR = Path(__file__).parents[3] / "plugins" / "onex" / "hooks"
_SETTINGS = _HOOKS_DIR / "capture_only_settings.json"
_CAPTURE_SCRIPT = "claude_hook_capture.sh"
# The prompt has its own capture script: it opens the turn every other hook reads, so
# hooks.json registers it alone on UserPromptSubmit (OMN-19513).
_PROMPT_SCRIPT = "user_prompt_submit_bus_mirror.sh"
_CAPTURE_SCRIPTS = (_CAPTURE_SCRIPT, _PROMPT_SCRIPT)


# One command for every event. The script is looked up under the worker's registry root; a root
# without the clone, or an unset root, makes the hook drain stdin and exit 0. The session is put
# in the "full" mode explicitly because a worker's working directory is not under the registry
# root, which the mode resolver reads as "lite" and journals nothing.
# CLAUDE_PLUGIN_ROOT is emptied because a worker exports another plugin's root there; the script
# then looked for its own files under that plugin, found none and exited 0 (OMN-19513).
def _command(script: str) -> str:
    return (
        'bash -c \'[ -n "$0" ] && [ -f "$0" ] && OMNICLAUDE_MODE=full CLAUDE_PLUGIN_ROOT= exec bash "$0" '
        "|| { cat >/dev/null; exit 0; }' \"${OMNI_HOME:-/nonexistent}/"
        f'omniclaude/plugins/onex/hooks/scripts/{script}"'
    )


def _capture_script(hook: dict) -> str | None:
    """The capture script a ``hooks.json`` hook runs, or ``None`` for any other hook."""
    command = str(hook.get("command", ""))
    return next((s for s in _CAPTURE_SCRIPTS if command.endswith(s)), None)


def build_capture_only_settings(hooks_json: dict) -> dict:
    """The capture registrations of ``hooks.json``, as a Claude Code settings file."""
    out: dict[str, list[dict]] = {}
    for event, groups in hooks_json["hooks"].items():
        for group in groups:
            scripts = [s for s in map(_capture_script, group["hooks"]) if s]
            if not scripts:
                continue
            entry: dict = {k: v for k, v in group.items() if k != "hooks"}
            entry["hooks"] = [
                {"type": "command", "command": _command(s)} for s in scripts
            ]
            out.setdefault(event, []).append(entry)
    return {"hooks": out}


def _hooks_json() -> dict:
    return json.loads((_HOOKS_DIR / "hooks.json").read_text(encoding="utf-8"))


def test_the_committed_file_is_what_hooks_json_derives() -> None:
    assert json.loads(
        _SETTINGS.read_text(encoding="utf-8")
    ) == build_capture_only_settings(_hooks_json()), (
        "regenerate plugins/onex/hooks/capture_only_settings.json from hooks.json"
    )


def test_it_registers_only_the_capture_hooks() -> None:
    settings = json.loads(_SETTINGS.read_text(encoding="utf-8"))
    commands = {
        hook["command"]
        for groups in settings["hooks"].values()
        for group in groups
        for hook in group["hooks"]
    }
    assert commands == {_command(s) for s in _CAPTURE_SCRIPTS}
    assert set(settings) == {"hooks"}, (
        "the file carries hooks only: no env, no permissions"
    )


def test_every_capture_event_of_the_plugin_is_in_the_file() -> None:
    plugin_events = {
        event
        for event, groups in _hooks_json()["hooks"].items()
        for group in groups
        for hook in group["hooks"]
        if _capture_script(hook)
    }
    assert plugin_events
    assert plugin_events == set(
        json.loads(_SETTINGS.read_text(encoding="utf-8"))["hooks"]
    )


def test_a_worker_captures_its_prompt() -> None:
    """6 prompts against 593 session starts reached the table in one measured day (OMN-19513)."""
    hooks = json.loads(_SETTINGS.read_text(encoding="utf-8"))["hooks"]
    assert [h["command"] for g in hooks["UserPromptSubmit"] for h in g["hooks"]] == [
        _command(_PROMPT_SCRIPT)
    ]


def test_a_worker_that_exports_another_plugins_root_still_runs_the_capture_script(
    tmp_path: Path,
) -> None:
    """A lab lane ran 10 tool calls with these hooks registered and recorded none (OMN-19513)."""
    scripts = tmp_path / "omniclaude/plugins/onex/hooks/scripts"
    scripts.mkdir(parents=True)
    (scripts / _CAPTURE_SCRIPT).write_text(
        'echo "root=${CLAUDE_PLUGIN_ROOT:-own}"\n', encoding="utf-8"
    )
    hooks = json.loads(_SETTINGS.read_text(encoding="utf-8"))["hooks"]
    done = subprocess.run(
        ["bash", "-c", hooks["PreToolUse"][0]["hooks"][0]["command"]],
        env={
            "PATH": os.environ["PATH"],
            "OMNI_HOME": str(tmp_path),
            "CLAUDE_PLUGIN_ROOT": "/another/plugin",
        },
        input="{}",
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert done.stdout == "root=own\n"


def test_a_capture_registration_the_file_lacks_is_caught() -> None:
    """The failing control: a capture event added to the plugin makes the derivation differ."""
    hooks_json = _hooks_json()
    hooks_json["hooks"]["BrandNewEvent"] = [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/" + _CAPTURE_SCRIPT,
                }
            ]
        }
    ]
    assert build_capture_only_settings(hooks_json) != json.loads(
        _SETTINGS.read_text(encoding="utf-8")
    )

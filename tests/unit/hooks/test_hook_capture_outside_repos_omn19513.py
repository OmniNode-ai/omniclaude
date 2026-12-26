# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-19513 AC93: a declared machine captures sessions opened outside our repositories.

The one switch is a line in a host overlay under the home directory, declared by
``outside_repo_capture`` in the capture contract. Off or absent, a session in a plain
folder records nothing. No environment variable turns it on, and the folder's own
``.env`` is never sourced.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "plugins" / "onex" / "hooks" / "lib"))

import hook_emit_health as health

pytestmark = pytest.mark.unit

_PLUGIN = _REPO_ROOT / "plugins" / "onex"
_CONTRACT = (
    _REPO_ROOT / "src/omniclaude/hooks/contracts/contract_hook_claude_capture.yaml"
)
_DECLARATION = yaml.safe_load(_CONTRACT.read_text())["outside_repo_capture"]
_ON = f"{_DECLARATION['setting']}: true\n"
_SCRIPTS = {
    "claude_hook_capture.sh": {
        "hook_event_name": "PreToolUse",
        "session_id": "s-outside",
        "tool_name": "Bash",
        "tool_use_id": "toolu_1",
        "tool_input": {"command": "true"},
    },
    "user_prompt_submit_bus_mirror.sh": {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s-outside",
        "prompt": "hello",
    },
}


def _run(
    tmp_path: Path,
    script: str,
    overlay: str | None,
    env_extra: dict[str, str] | None = None,
) -> tuple[set[str], Path]:
    """Run a hook script from a plain folder; return journalled event types."""
    home, plain, journal = (tmp_path / n for n in ("home", "plain", "journal"))
    for directory in (home, plain, journal):
        directory.mkdir()
    if overlay is not None:
        target = home / _DECLARATION["host_overlay"]
        target.parent.mkdir(parents=True)
        target.write_text(overlay)
    sourced = tmp_path / "env_was_sourced"
    (plain / ".env").write_text(f"touch '{sourced}'\n")
    health.write_status(
        journal.parent / health.STATUS_FILENAME,
        health.ModelDrainerStatus(
            last_cycle_at=1.0,
            last_publish_at=None,
            published_total=0,
            pid=1,
            publishable_event_types=("hook.event", "prompt.submitted"),
        ),
    )
    # Built from a short list, not inherited: a lab host's own lane, config root,
    # hook mask or bus must not decide what lands in this journal.
    kept = ("PATH", "TMPDIR", "LANG", "ONEX_EMIT_", "ONEX_ALERT_", "ONEX_TEST_")
    env = {k: v for k, v in os.environ.items() if k.startswith(kept)}
    env["ONEX_HOOK_EMIT_SYNC"] = "1"
    env.update(
        HOME=str(home),
        CLAUDE_PROJECT_DIR=str(plain),
        CLAUDE_PLUGIN_ROOT=str(_PLUGIN),
        ONEX_STATE_DIR=str(tmp_path / "onex_state"),
        ONEX_HOOK_EMIT_JOURNAL_DIR=str(journal),
        PLUGIN_PYTHON_BIN=sys.executable,
        **(env_extra or {}),
    )
    result = subprocess.run(
        ["bash", str(_PLUGIN / "hooks" / "scripts" / script)],
        input=json.dumps(
            _SCRIPTS[script]
            | {
                "cwd": str(plain),
                "transcript_path": str(plain / "t.jsonl"),
                "permission_mode": "default",
            }
        ),
        capture_output=True,
        text=True,
        cwd=plain,
        env=env,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    # The emit is detached, so poll: long when a record is expected, short when not.
    deadline = time.monotonic() + (20.0 if overlay == _ON else 3.0)
    types: set[str] = set()
    while time.monotonic() < deadline and "hook.event" not in types:
        time.sleep(0.1)
        types = {
            json.loads(p.read_text())["event_type"] for p in journal.glob("*.json")
        }
    logs = (tmp_path / "onex_state").rglob("*.log")
    print(result.stderr, *(p.read_text()[-2000:] for p in logs))  # shown on failure
    return types, sourced


def test_the_contract_declares_the_setting_off_by_default() -> None:
    assert _DECLARATION["default"] is False


@pytest.mark.parametrize("script", _SCRIPTS)
def test_setting_on_captures_a_plain_folder_session(
    tmp_path: Path, script: str
) -> None:
    types, sourced = _run(tmp_path, script, _ON)
    assert "hook.event" in types
    assert not sourced.exists(), "the plain folder's .env was sourced"


@pytest.mark.parametrize("script", _SCRIPTS)
@pytest.mark.parametrize(
    "overlay", [None, "capture_outside_repos: false\n", "# " + _ON]
)
def test_setting_off_or_absent_captures_nothing(
    tmp_path: Path, script: str, overlay: str | None
) -> None:
    types, sourced = _run(tmp_path, script, overlay)
    assert types == set()
    assert not sourced.exists()


def test_an_environment_variable_does_not_turn_it_on(tmp_path: Path) -> None:
    types, _ = _run(
        tmp_path,
        "claude_hook_capture.sh",
        None,
        {"capture_outside_repos": "true", "CAPTURE_OUTSIDE_REPOS": "true"},
    )
    assert types == set()


def test_only_the_recording_hooks_read_the_setting() -> None:
    readers = {
        path.name
        for path in (_PLUGIN / "hooks").rglob("*.sh")
        if _DECLARATION["setting"] in path.read_text()
    }
    assert readers == set(_SCRIPTS)

# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The delegation prompt hook the customer plugin ships (OMN-26620 AC98, AC101).

The plugin carries no hook script: its one `UserPromptSubmit` command runs
`onex delegation-hook` from the installed `onex`. Each test runs the declared
line with a stand-in `onex`, or none; no network.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

CUSTOMER = Path(__file__).parents[1]
COMMAND = (
    "out=$(ONEX_CLI_SHOW_ALL_COMMANDS=1 onex delegation-hook 2>/dev/null)"
    " && printf '%s' \"$out\" || true"
)
_ANSWER = '{"hookSpecificOutput":{"hookEventName":"UserPromptSubmit","additionalContext":"100% \\\\n done"}}'
_PROMPT = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "Explain."})


def _declared() -> list[dict]:
    manifest = json.loads((CUSTOMER / "hooks" / "hooks.json").read_text())
    assert list(manifest["hooks"]) == ["UserPromptSubmit"]
    return [h for g in manifest["hooks"]["UserPromptSubmit"] for h in g["hooks"]]


def test_the_plugin_declares_one_command_of_the_installed_onex() -> None:
    assert _declared() == [{"type": "command", "command": COMMAND, "timeout": 300}]


def _run(tmp_path: Path, shell: str, onex: str | None) -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if onex is not None:
        stub = bin_dir / "onex"
        stub.write_text(f"#!/bin/sh\n{onex}\n")
        stub.chmod(0o755)
    (hook,) = _declared()
    return subprocess.run(
        [shell, "-c", hook["command"]],
        input=_PROMPT,
        env={"HOME": str(tmp_path), "PATH": str(bin_dir) + os.pathsep + "/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
def test_the_answer_of_onex_is_the_hooks_output(tmp_path: Path, shell: str) -> None:
    seen = tmp_path / "seen"
    done = _run(
        tmp_path,
        shell,
        f'printf "%s|%s|" "$*" "$ONEX_CLI_SHOW_ALL_COMMANDS" > "{seen}"\n'
        f'cat >> "{seen}"\n'
        "echo noise >&2\n"
        f"cat <<'END'\n{_ANSWER}\nEND",
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, _ANSWER, "")
    assert seen.read_text() == f"delegation-hook|1|{_PROMPT}"


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
@pytest.mark.parametrize(
    "onex",
    [
        None,  # not installed
        'echo "Error: No such command" >&2; exit 2',  # too old: 2 would block
        'echo "half an answer"; echo Traceback >&2; exit 1',  # crashed
        "exit 0",  # nothing to say
    ],
    ids=["missing", "too-old", "crashed", "silent"],
)
def test_without_a_working_onex_the_prompt_goes_to_claude_unchanged(
    tmp_path: Path, shell: str, onex: str | None
) -> None:
    done = _run(tmp_path, shell, onex)
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")

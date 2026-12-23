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


# The first omninode-onex release that ships `onex delegation-hook`.
_FIRST_ONEX_WITH_THE_HOOK = "0.0.3"
# Amended 2026-12-06 (OMN-26620, operator decision): the declared floor stays
# at the newest published onex, 0.0.2, until onex 0.0.3 is on PyPI, because the
# plugin-compat gate installs the floor from the index and onex 0.0.3 pins this
# plugin. A follow-up raises the floor to _FIRST_ONEX_WITH_THE_HOOK.
# Amended 2026-12-07 (OMN-26620, onex 0.0.3 release): the follow-up named
# above. onex 0.0.3 is the release that ships the hook, so the declared floor
# is _FIRST_ONEX_WITH_THE_HOOK.
# Amended 2026-12-17 (OMN-26044, OMN-27757): the floor is 0.0.5, past the hook
# release. Under a 0.0.3 floor pip and pipx backtracked to onex 0.0.4, whose
# omnimarket has the sign-in gate on, so every local command refused.
_DECLARED_FLOOR = "0.0.5"


def _floors() -> dict[str, str]:
    import yaml

    plugin = json.loads((CUSTOMER / ".claude-plugin" / "plugin.json").read_text())
    compat = yaml.safe_load((CUSTOMER / "plugin-compat.yaml").read_text())
    floors = {}
    for name, cli in (
        ("plugin.json", plugin["requires"]["onex_cli"]),
        ("plugin-compat.yaml", compat["onex_cli"]),
    ):
        floors[name] = cli["console_script_min_version"]
        # The install lines a customer copies ask for the same floor.
        for hint in ("install_hint", "install_hint_pipx"):
            floors[f"{name} {hint}"] = cli[hint].split("omninode-onex>=")[1][:-1]
    return floors


def test_the_declared_onex_floor_has_the_hook_command() -> None:
    """PR #3371 review finding 2: an onex older than 0.0.3 has no
    `delegation-hook`, so the hook stays quiet on it. Until onex 0.0.3 is
    published the declared floor is _DECLARED_FLOOR (0.0.2), the newest onex
    on PyPI; a follow-up raises it to _FIRST_ONEX_WITH_THE_HOOK. Both files
    that declare the floor, and the install lines in them, name exactly
    _DECLARED_FLOOR.

    Failure modes: a floor other than _DECLARED_FLOOR in plugin.json or in
    plugin-compat.yaml; the two disagree; an install line installs another
    onex; the floor is raised without raising _DECLARED_FLOOR.
    """
    from packaging.version import Version

    floors = _floors()
    assert len(set(floors.values())) == 1, floors
    for name, floor in floors.items():
        # Amended 2026-12-06 (OMN-26620, operator decision): see _DECLARED_FLOOR.
        assert Version(floor) == Version(_DECLARED_FLOOR), (name, floor)
    # Positive control: the floor the plugin shipped with first is caught.
    assert Version("0.0.1.post2") < Version(_DECLARED_FLOOR)
    # Amended 2026-12-07 (OMN-26620): the floor has reached the hook release.
    # Amended 2026-12-17 (OMN-26044): and moved past it to 0.0.5.
    assert Version(_DECLARED_FLOOR) >= Version(_FIRST_ONEX_WITH_THE_HOOK)

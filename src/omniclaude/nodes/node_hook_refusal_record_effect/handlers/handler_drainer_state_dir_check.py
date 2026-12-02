# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The drainer installer's state-folder check (OMN-20109).

The drainer watches the state folder its installer renders into the unit; the
hooks append to the ``ONEX_STATE_DIR`` of the operator env file. From
2026-11-25 the Mac plist named a different folder than the hooks, the drainer
watched an empty journal and about 603k events piled up in the real one. A
mismatch refuses the install and alarms through ``alert-channel.sh``.

Standard library only: ``scripts/install-hook-emit-drainer.sh`` runs this file
by path (``python3 -I``) before any venv exists.

Usage: handler_drainer_state_dir_check.py <installer-state-dir> <alert-channel.sh>
Exit 0 when the folders agree or the hooks name none; exit 1 on a mismatch.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from omniclaude.nodes.node_hook_refusal_record_effect.models import (
        ModelDrainerStateDirRequest,
        ModelDrainerStateDirResult,
    )

ALARM_CATEGORY = "hook-emit-drainer-state-dir"


class StateDirCheck(NamedTuple):
    matches: bool
    hooks_state_dir: str
    env_file: Path


def _err(text: str) -> None:
    sys.stderr.write(text + "\n")


def operator_env_file() -> Path:
    override = os.environ.get("OMNIBASE_ENV_FILE")
    return Path(override) if override else Path.home() / ".omnibase" / ".env"


def hooks_state_dir(env_file: Path) -> str:
    """Last ``ONEX_STATE_DIR`` assignment in the env file; empty when absent."""
    try:
        lines = env_file.read_text().splitlines()
    except OSError:
        return ""
    last = ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export") and line[6:7].isspace():
            line = line[6:].lstrip()
        key, _, value = line.partition("=")
        if key.strip() != "ONEX_STATE_DIR":
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
            value = value[1:-1]
        last = value
    return last


def check(installer_state_dir: str, env_file: Path) -> StateDirCheck:
    hooks = hooks_state_dir(env_file)
    same = not hooks or hooks.rstrip("/") == installer_state_dir.rstrip("/")
    return StateDirCheck(same, hooks, env_file)


def main(argv: list[str]) -> int:
    installer_dir, alert_script = argv[1], argv[2]
    result = check(installer_dir, operator_env_file())
    if result.matches:
        return 0
    message = (
        f"hook-emit drainer install refused: installer ONEX_STATE_DIR="
        f"{installer_dir.rstrip('/')} but the hooks' ONEX_STATE_DIR="
        f"{result.hooks_state_dir.rstrip('/')} ({result.env_file}); the drainer "
        "would watch a journal the hooks never write"
    )
    _err(f"ERROR: {message}")
    _err(
        f"       Export ONEX_STATE_DIR={result.hooks_state_dir.rstrip('/')} and "
        "rerun, or correct the env file."
    )
    if not Path(alert_script).is_file():
        _err(f"WARN: {alert_script} is missing; no alarm sent.")
        return 1
    alarm = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" && alert_channel_alarm "$2" "$3"',
            "alarm",
            alert_script,
            ALARM_CATEGORY,
            message,
        ],
        check=False,
    )
    if alarm.returncode != 0:
        _err("WARN: the mismatch alarm was not delivered.")
    return 1


class HandlerDrainerStateDirCheck:
    """Whether the installer's state folder is the one the hooks write."""

    def handle(
        self, request: ModelDrainerStateDirRequest
    ) -> ModelDrainerStateDirResult:
        # Imported at call time: the installer runs this file by path under a
        # bare interpreter that has no pydantic and no omniclaude package.
        from omniclaude.nodes.node_hook_refusal_record_effect.models import (
            ModelDrainerStateDirResult,
        )

        verdict = check(request.installer_state_dir, Path(request.env_file))
        return ModelDrainerStateDirResult(
            matches=verdict.matches,
            hooks_state_dir=verdict.hooks_state_dir,
            env_file=str(verdict.env_file),
        )


if __name__ == "__main__":
    sys.exit(main(sys.argv))

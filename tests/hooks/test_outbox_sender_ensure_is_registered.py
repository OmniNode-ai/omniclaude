# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-27481 AC5: the registered hooks run the outbox sender ensure node.

The hook journal's sender had one start path, a supervisor job. The hooks now
run ``python -m omnimarket.nodes.node_outbox_sender_ensure_effect`` at session
start and at prompt submit, in the background, with the plugin's interpreter.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOOKS = _REPO_ROOT / "plugins" / "onex" / "hooks"
_MODULE = "omnimarket.nodes.node_outbox_sender_ensure_effect"

_REGISTERED = {
    "SessionStart": "claude_hook_capture.sh",
    "UserPromptSubmit": "user_prompt_submit_bus_mirror.sh",
}

# Stands in for the plugin interpreter. The node call behaves as it does on a
# host without the module: one stderr line and exit 1.
_STUB = """#!/bin/bash
case "$1" in
  *hook_emit_bounded.py) exec "{py}" "$@" ;;
  -m)
    if [[ "$2" == "{module}" ]]; then
      echo "$2" >> "{calls}"
      sleep {sleep}
      echo "No module named $2" >&2
      exit 1
    fi
    ;;
esac
cat >/dev/null 2>&1
exit 0
"""


def _run(
    tmp_path: Path, event: str, *, script_event: str | None = None, sleep: int = 0
) -> tuple[subprocess.CompletedProcess[str], Path, float]:
    calls = tmp_path / "calls"
    stub = tmp_path / "python_stub.sh"
    stub.write_text(
        _STUB.format(py=sys.executable, module=_MODULE, calls=calls, sleep=sleep)
    )
    stub.chmod(0o755)
    state = tmp_path / "onex_state"
    env = os.environ.copy()
    env.pop("ONEX_HOOKS_MASK", None)
    env.update(
        HOME=str(tmp_path),
        CLAUDE_PROJECT_DIR=str(_REPO_ROOT),
        CLAUDE_PLUGIN_ROOT=str(_HOOKS.parent),
        OMNICLAUDE_MODE="full",
        ONEX_STATE_DIR=str(state),
        ONEX_HOOK_EMIT_JOURNAL_DIR=str(state / "hook_emit_journal"),
        ONEX_EMIT_ALARM_CMD="/usr/bin/true",
        PLUGIN_PYTHON_BIN=str(stub),
    )
    payload = json.dumps(
        {
            "session_id": "omn-27481",
            "cwd": str(_REPO_ROOT),
            "hook_event_name": event,
            "prompt": "a prompt",
        }
    )
    start = time.monotonic()
    result = subprocess.run(
        ["bash", str(_HOOKS / "scripts" / _REGISTERED[script_event or event])],
        input=payload,
        capture_output=True,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
        check=False,
        timeout=30,
    )
    return result, calls, time.monotonic() - start


def _wait_for(predicate: Callable[[], object], seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("event", sorted(_REGISTERED))
def test_outbox_sender_ensure_is_registered(tmp_path: Path, event: str) -> None:
    registration = json.loads((_HOOKS / "hooks.json").read_text())["hooks"][event]
    commands = [h["command"] for group in registration for h in group["hooks"]]
    assert any(c.endswith("/" + _REGISTERED[event]) for c in commands)

    result, calls, _ = _run(tmp_path, event)

    assert result.returncode == 0, result.stderr
    assert _wait_for(calls.exists), f"{_MODULE} was not run at {event}"
    assert calls.read_text().splitlines() == [_MODULE]


@pytest.mark.parametrize("event", sorted(_REGISTERED))
def test_outbox_sender_ensure_is_registered_and_logs_a_missing_node(
    tmp_path: Path, event: str
) -> None:
    """Not installed: one log line, exit 0, nothing on stdout, no wait."""
    result, _, elapsed = _run(tmp_path, event, sleep=8)

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert elapsed < 8, f"{event} waited {elapsed:.1f}s for the node"
    logs = tmp_path / "onex_state" / "hooks" / "logs"

    def lines() -> list[str]:
        return [
            line
            for log in logs.glob("*.log")
            for line in log.read_text().splitlines()
            if f"No module named {_MODULE}" in line
        ]

    assert _wait_for(lines, 15), "the missing module was not logged"
    assert len(lines()) == 1


def test_outbox_sender_ensure_is_registered_for_session_start_only_in_capture(
    tmp_path: Path,
) -> None:
    """The all-hooks capture runs on every event; only SessionStart starts it."""
    result, calls, _ = _run(tmp_path, "PostToolUse", script_event="SessionStart")

    assert result.returncode == 0, result.stderr
    time.sleep(1)
    assert not calls.exists()


@pytest.mark.parametrize("script", sorted(_REGISTERED.values()))
def test_module_named_by_the_hook_is_importable(script: str) -> None:
    """The hook runs the module with the locked venv, so the pin must ship it."""
    assert f"-m {_MODULE}" in (_HOOKS / "scripts" / script).read_text()
    assert importlib.util.find_spec(f"{_MODULE}.__main__") is not None, (
        f"{_MODULE} is not in the pinned omnimarket; move the pin in pyproject.toml"
    )


# Stands in for the drainer at the path the node declares under the plugin root:
# it takes the singleton lock, records its start and stays up.
_FAKE_SENDER = """
import fcntl, json, os, sys, time
args = sys.argv[1:]
lock = args[args.index("--lock-path") + 1]
fd = os.open(lock, os.O_CREAT | os.O_RDWR)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(0)
with open(lock + ".starts", "a") as out:
    out.write(json.dumps({"argv": args, "pid": os.getpid()}) + "\\n")
time.sleep(60)
"""


def test_pinned_node_starts_one_sender_that_keeps_the_backlog(tmp_path: Path) -> None:
    """AC3 on the locked omnimarket: the node the hooks run starts one sender."""
    from omnimarket.nodes.node_outbox_sender_ensure_effect.handlers.handler_outbox_sender_ensure import (
        HandlerOutboxSenderEnsure,
    )
    from omnimarket.nodes.node_outbox_sender_ensure_effect.models.model_outbox_sender_ensure import (
        ModelOutboxSenderEnsureCommand,
    )
    from omnimarket.nodes.node_outbox_sender_ensure_effect.runtime_outbox_sender_ensure import (
        load_config,
    )

    class _NoSettings:
        async def read(self, folder: str, name: str) -> None:
            return None

    lib = tmp_path / "plugin" / "hooks" / "lib"
    lib.mkdir(parents=True)
    (lib / "hook_emit_drainer.py").write_text(_FAKE_SENDER)
    state = tmp_path / "state"
    journal = state / "hook_emit_journal"
    journal.mkdir(parents=True)
    records = [journal / f"{time.time_ns() + n:020d}_{n}.json" for n in range(3)]
    for record in records:
        record.write_text("{}")
    handler = HandlerOutboxSenderEnsure(
        config=load_config(),
        environ={
            "ONEX_STATE_DIR": str(state),
            "CLAUDE_PLUGIN_ROOT": str(tmp_path / "plugin"),
            "ONEX_EMIT_EFFECT_SPOOL_DIR": str(tmp_path / "emit_spool"),
            "PATH": os.environ.get("PATH", ""),
        },
        appender=lambda row, request_id: (True, ""),
        settings=_NoSettings(),
    )
    starts = state / "hook_emit_drainer.lock.starts"

    def sender_of_journal() -> str:
        result = handler.handle(ModelOutboxSenderEnsureCommand())
        return next(o.sender for o in result.outboxes if o.name == "hook_journal")

    first = sender_of_journal()
    deadline = time.monotonic() + 20
    while not (starts.exists() and starts.read_text().endswith("\n")):
        assert time.monotonic() < deadline, "the sender never started"
        time.sleep(0.05)
    sender = json.loads(starts.read_text().splitlines()[0])
    try:
        assert first == "started"
        assert sender_of_journal() == "running"
        assert len(starts.read_text().splitlines()) == 1
        assert "--preserve-backlog" in sender["argv"]
        assert (
            "--preserve-backlog"
            in (_HOOKS / "lib" / "hook_emit_drainer.py").read_text()
        )
        assert all(record.exists() for record in records)
    finally:
        os.kill(sender["pid"], signal.SIGKILL)
        os.waitpid(sender["pid"], 0)

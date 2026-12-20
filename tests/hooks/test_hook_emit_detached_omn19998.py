# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-19998: a hook does not wait for its emit, and the emit has 180 s.

Operator 2026-12-20 ~17:20Z: "I keep seeing hook emit failures. ... Increase the
timeout. There's no reason it needs to be 30 seconds since it's completely
asynchronous anyway." It was not asynchronous: ``onex_emit_bounded`` ran the
runner in the foreground, so a writer slowed by load held the tool call for the
whole 30 s budget, and a writer slower than that was killed and reported. 199
such misses were logged in the hour to 2026-12-20T17:00Z.

The emit now runs detached and in order, still bounded and still reported, and
the default budget is 180 s.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_LIB = Path(__file__).resolve().parents[2] / "plugins" / "onex" / "hooks" / "lib"
_RUNNER = _LIB / "hook_emit_bounded.py"
_SHELL = _LIB / "emit_bounded.sh"
_SLOW_EMIT_S = 60.0


def _runner_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("hook_emit_bounded_omn19998", _RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_budget_covers_a_60_second_emit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow fake emit of 60 s is inside the budget the runner takes by default."""
    monkeypatch.delenv("ONEX_HOOK_EMIT_BUDGET_S", raising=False)
    module = _runner_module()
    seen: list[float] = []

    def fake_run_bounded(
        cmd: list[str], budget_s: float, progress: object = None
    ) -> tuple[bool, int | None]:
        seen.append(budget_s)
        return False, 0  # the 60 s emit finished inside its budget

    monkeypatch.setattr(module, "_run_bounded", fake_run_bounded)
    monkeypatch.setattr(module, "_install_signal_handlers", lambda: None)
    assert module.main(["--label", "x", "--", "slow-emit", str(_SLOW_EMIT_S)]) == 0
    assert seen == [180.0]
    assert seen[0] > _SLOW_EMIT_S
    assert module.DEFAULT_BUDGET_S == 180.0


def test_the_shell_wrapper_documents_the_same_budget() -> None:
    text = _SHELL.read_text()
    assert "default\n# 180s" in text
    assert "default 30s" not in text


@pytest.fixture
def shell_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("ONEX_HOOK_EMIT_SYNC", None)  # the detached path, as the hooks run it
    env.pop("ONEX_HOOK_EMIT_BUDGET_S", None)
    env.update(
        PYTHON_CMD=sys.executable,
        HOOKS_LIB=str(_LIB),
        ONEX_STATE_DIR=str(tmp_path / "state"),
        LOG_FILE=str(tmp_path / "hook.log"),
        TMPDIR=str(tmp_path),
        ONEX_EMIT_ALARM_CMD="/usr/bin/true",
        ONEX_EMIT_EPISODE_MARKER=str(tmp_path / "episode"),
    )
    return env


def _hook(
    env: dict[str, str], body: str, tmp_path: Path
) -> tuple[subprocess.CompletedProcess[str], float]:
    """Run ``body`` as a hook script; return its result and how long it took."""
    script = tmp_path / "hook.sh"
    script.write_text(f'#!/bin/bash\nsource "{_SHELL}"\n{body}\nexit 0\n')
    started = time.monotonic()
    done = subprocess.run(
        ["/bin/bash", str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return done, time.monotonic() - started


def _wait_for(path: Path, text: str, seconds: float = 40.0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and text in path.read_text():
            return path.read_text()
        time.sleep(0.1)
    return path.read_text() if path.exists() else ""


def test_the_hook_exits_before_a_slow_emit_finishes(
    shell_env: dict[str, str], tmp_path: Path
) -> None:
    out = tmp_path / "emitted"
    slow = 8
    body = f"onex_emit_bounded slow /bin/sh -c 'sleep {slow}; echo finished > {out}'"
    done, elapsed = _hook(shell_env, body, tmp_path)
    assert done.returncode == 0, done.stderr
    assert elapsed < slow / 2, f"the hook waited {elapsed:.1f}s on its emit"
    assert not out.exists()
    # The emit was not abandoned: it finishes in the background.
    assert "finished" in _wait_for(out, "finished")


def test_a_miss_is_still_reported_and_the_hook_still_exits_0(
    shell_env: dict[str, str], tmp_path: Path
) -> None:
    shell_env["ONEX_HOOK_EMIT_BUDGET_S"] = "1"
    body = "onex_emit_bounded stuck /bin/sh -c 'sleep 30'"
    done, elapsed = _hook(shell_env, body, tmp_path)
    assert done.returncode == 0, done.stderr
    assert elapsed < 10
    log = _wait_for(Path(shell_env["LOG_FILE"]), "did not complete within")
    assert "hook emit 'stuck' did not complete within its 1s budget" in log, log
    assert "the tool call continues" in log


def test_emits_of_one_hook_run_in_order_and_receive_their_stdin(
    shell_env: dict[str, str], tmp_path: Path
) -> None:
    out = tmp_path / "order"
    body = (
        f"printf '%s' first | onex_emit_bounded a /bin/sh -c 'sleep 2; cat >> {out}'\n"
        f"printf '%s' second | onex_emit_bounded b /bin/sh -c 'cat >> {out}'\n"
    )
    done, elapsed = _hook(shell_env, body, tmp_path)
    assert done.returncode == 0, done.stderr
    assert elapsed < 2
    assert _wait_for(out, "firstsecond") == "firstsecond"


def test_a_finished_hook_leaves_no_input_or_chain_file_behind(
    shell_env: dict[str, str], tmp_path: Path
) -> None:
    out = tmp_path / "ran"
    body = f"onex_emit_bounded quick /bin/sh -c 'echo ok > {out}'"
    done, _ = _hook(shell_env, body, tmp_path)
    assert done.returncode == 0, done.stderr
    _wait_for(out, "ok")
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        leftovers = [
            p.name
            for p in tmp_path.iterdir()
            if p.name.startswith(("onex-emit-input.", "onex-emit-chain."))
        ]
        if not leftovers:
            break
        time.sleep(0.2)
    assert leftovers == []


def test_sync_mode_still_runs_in_the_foreground(
    shell_env: dict[str, str], tmp_path: Path
) -> None:
    shell_env["ONEX_HOOK_EMIT_SYNC"] = "1"
    out = tmp_path / "sync"
    body = f"onex_emit_bounded s /bin/sh -c 'echo ok > {out}'\ncat {out}"
    done, _ = _hook(shell_env, body, tmp_path)
    assert done.stdout.strip() == "ok", done.stderr

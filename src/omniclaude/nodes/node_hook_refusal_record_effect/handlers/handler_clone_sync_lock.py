# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Stale ``index.lock`` removal and the refused-too-long alarm of the clone sync (OMN-20861).

Lifted out of ``plugins/onex/hooks/lib/canonical_clone_sync.py`` so that script, a
baselined file that may only shrink under the canonical-file-shape ratchet, can take
the behaviour without growing. The engine loads this module by path and runs it under a
bare interpreter with no ``omniclaude`` package, so it imports the standard library
alone.

An ``index.lock`` is stranded, not a live git operation, when it is empty, older than
``STALE_INDEX_LOCK_SECONDS`` and open in no process (the registry omnibase_infra clone
sat nine hours behind on a zero-byte one). It is removed under the shared tree's commit
lock and a ledger STATUS row names clone, age and remover. A younger, non-empty or held
lock still refuses, and so does a lock whose holders cannot be read.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from omniclaude.nodes.node_hook_refusal_record_effect.models import (
        ModelCloneSyncLockRequest,
        ModelCloneSyncLockResult,
    )

STALE_INDEX_LOCK_SECONDS = 600
STALE_INDEX_LOCK_ENV = "ONEX_STALE_INDEX_LOCK_S"
SHARED_TREE_COMMIT_LOCK = Path(".onex_state") / "commit.lock"
COMMIT_LOCK_WAIT_SECONDS = 60
LEDGER_TICKET = "OMN-20861"
# The lab alarm condition a clone refused for the bound raises (the one
# clone_local_work_refused already uses), with the clone's path as its subject.
REFUSED_TOO_LONG_ALARM_CONDITION = "clone_local_work_refused"
BASH = "/bin/bash"
IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
    "BISECT_LOG",
)
FileLock = Callable[[Path, float], AbstractContextManager[bool]]
LIVE_LOCK = "index.lock present: another git process is writing the clone"


class RefusalRecord(Protocol):
    """The fields of a refused clone's result the alarm reads."""

    clone: str
    first_refused_at: float | None
    refused_for_seconds: int | None
    reason: str | None


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _state_dir(env: Mapping[str, str]) -> Path:
    raw = env.get("ONEX_STATE_DIR") or str(
        Path(env.get("HOME", str(Path.home()))) / ".onex_state"
    )
    return Path(raw)


def lock_is_held(lock: Path, probe_seconds: float) -> bool | None:
    """True when a process has ``lock`` open, False when none does, None when unknown."""
    lsof = shutil.which("lsof")
    if lsof:
        try:
            probe = subprocess.run(
                [lsof, "-t", "--", str(lock)],
                capture_output=True,
                text=True,
                timeout=probe_seconds,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            probe = None
        if probe is not None and probe.returncode == 0 and probe.stdout.strip():
            return True
        if probe is not None and probe.returncode == 1 and not probe.stdout.strip():
            return False
    proc = Path("/proc")
    if not (proc / "self" / "fd").is_dir():
        return None
    target = os.path.realpath(lock)
    for fd_dir in proc.glob("[0-9]*/fd"):
        try:
            for fd in fd_dir.iterdir():
                with contextlib.suppress(OSError):
                    if os.path.realpath(fd.readlink()) == target:
                        return True
        except OSError:
            continue  # another user's process, or one that just exited
    return False


def stale_seconds(env: Mapping[str, str]) -> float:
    try:
        value = float(env.get(STALE_INDEX_LOCK_ENV, ""))
    except ValueError:
        return float(STALE_INDEX_LOCK_SECONDS)
    return value if value > 0 else float(STALE_INDEX_LOCK_SECONDS)


def append_ledger_status(
    env: Mapping[str, str], row: str, probe_seconds: float
) -> None:
    """Append one STATUS row through the typed ledger writer; keep it untracked if none runs."""
    writer: list[str] = []
    project = env.get("OMNIBASE_INTERNAL_HOME", "")
    uv = shutil.which("uv")
    if shutil.which("onex-ledger"):
        writer = ["onex-ledger"]
    elif uv and project and Path(project).is_dir():
        writer = [uv, "run", "--quiet", "--project", project, "onex-ledger"]
    if writer:
        try:
            written = subprocess.run(
                [*writer, "append-rows", "--timeout", "30s", "-"],
                input=row + "\n",
                capture_output=True,
                text=True,
                timeout=probe_seconds,
                check=False,
            )
            if written.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    pending = _state_dir(env) / "clone-sync" / "pending-ledger-rows.md"
    with contextlib.suppress(OSError):
        pending.parent.mkdir(parents=True, exist_ok=True)
        with pending.open("a") as handle:
            handle.write(row + "\n")


def clear_stale_index_lock(
    clone: Path,
    git_dir: Path,
    env: Mapping[str, str],
    now: float,
    file_lock: FileLock,
    probe_seconds: float,
) -> str | None:
    """Remove a stranded ``index.lock``; return a refusal reason while one still stands."""
    lock = git_dir / "index.lock"
    try:
        info = lock.stat()
    except FileNotFoundError:
        return None
    except OSError:
        return LIVE_LOCK
    bound = stale_seconds(env)
    age = now - info.st_mtime
    if (
        info.st_size != 0
        or age < bound
        or lock_is_held(lock, probe_seconds) is not False
    ):
        return LIVE_LOCK
    shared = (clone / SHARED_TREE_COMMIT_LOCK).exists()
    commit_lock = (
        file_lock(clone / SHARED_TREE_COMMIT_LOCK, COMMIT_LOCK_WAIT_SECONDS)
        if shared
        else contextlib.nullcontext(True)
    )
    with commit_lock as commit_locked:
        if not commit_locked:
            return LIVE_LOCK
        try:
            again = lock.stat()
            if (
                again.st_size != 0
                or again.st_mtime != info.st_mtime
                or lock_is_held(lock, probe_seconds) is not False
            ):
                return LIVE_LOCK
            lock.unlink()
        except FileNotFoundError:
            return None
        except OSError:
            return LIVE_LOCK
    append_ledger_status(
        env,
        f"{_utc_now()} | STATUS | lane=canonical-clone-sync | ticket={LEDGER_TICKET} "
        f"| event=STALE-INDEX-LOCK-REMOVED | clone={clone} | age={int(age)}s "
        f"| remover=canonical_clone_sync.py:pid{os.getpid()} "
        f"| removed an empty index.lock held by no process (older than {int(bound)}s); "
        "the fast-forward runs next",
        probe_seconds,
    )
    return None


def in_progress_reason(
    clone: Path,
    git_dir: Path,
    env: Mapping[str, str],
    now: float,
    file_lock: FileLock,
    probe_seconds: float,
) -> str | None:
    """Why the clone is mid-operation: a git operation marker, or an index.lock that stands."""
    for marker in IN_PROGRESS_MARKERS:
        if (git_dir / marker).exists():
            return f"{marker} present: an operation is in progress in the clone"
    return clear_stale_index_lock(clone, git_dir, env, now, file_lock, probe_seconds)


def alarm_cmd(
    alert_sh: Path, category: str, text: str, title: str = "Canonical clone alarm"
) -> list[str]:
    """The bash argv that sends one alarm through ``alert_channel_alarm`` plus a local notice."""
    script = (
        "rc=3\n"
        'source "$1" 2>/dev/null || true\n'
        "if declare -F alert_channel_alarm >/dev/null 2>&1; then\n"
        '  alert_channel_alarm "$2" "$3"; rc=$?\n'
        "fi\n"
        # The text goes to osascript as an argument, never into its source.
        "if [[ -x /usr/bin/osascript ]]; then\n"
        "  /usr/bin/osascript -e 'on run argv' -e 'display notification "
        "(item 1 of argv) with title (item 2 of argv) "
        'sound name "Sosumi"\' -e \'end run\' "$3" "$4" >/dev/null 2>&1 || true\n'
        "fi\n"
        "exit $rc\n"
    )
    return [
        BASH,
        "-c",
        script,
        "clone-sync-alarm",
        str(alert_sh),
        category,
        text,
        title,
    ]


def send_once(marker: Path, command: list[str], probe_seconds: float) -> None:
    """Run an alarm command once per marker; never raises."""
    if marker.exists():
        return
    try:
        subprocess.run(command, capture_output=True, timeout=probe_seconds, check=False)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(_utc_now() + "\n")
    except (OSError, subprocess.TimeoutExpired):
        pass


def raise_refused_too_long(
    result: RefusalRecord, env: Mapping[str, str], alert_sh: Path, probe_seconds: float
) -> None:
    """One lab alarm per refusal episode, the clone's path as its subject."""
    episode = hashlib.sha256(
        f"{result.clone}:{result.first_refused_at}".encode()
    ).hexdigest()
    text = (
        f"{result.clone} refused for {result.refused_for_seconds}s: {result.reason or ''}"
    ).rstrip()
    send_once(
        _state_dir(env)
        / "canonical-clone-sync"
        / "refused-too-long-alarmed"
        / episode[:24],
        alarm_cmd(
            alert_sh,
            REFUSED_TOO_LONG_ALARM_CONDITION,
            text,
            "Canonical clone refused too long",
        ),
        probe_seconds,
    )


class HandlerCloneSyncLock:
    """The typed form of ``in_progress_reason``, with the engine's commit-lock context injected."""

    def __init__(self, *, env: Mapping[str, str], file_lock: FileLock) -> None:
        self._env = env
        self._file_lock = file_lock

    def handle(self, request: ModelCloneSyncLockRequest) -> ModelCloneSyncLockResult:
        # Imported at call time, as the sibling handlers do: the sync engine runs
        # this module under a bare interpreter with no package or pydantic.
        from omniclaude.nodes.node_hook_refusal_record_effect.models import (
            ModelCloneSyncLockResult,
        )

        return ModelCloneSyncLockResult(
            reason=in_progress_reason(
                Path(request.clone),
                Path(request.git_dir),
                self._env,
                request.now,
                self._file_lock,
                request.probe_seconds,
            )
        )

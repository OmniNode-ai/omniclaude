# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""onex_guard_core retries a core that died on a transient EINTR (OMN-20118).

h101 saw four lanes blocked for good by `Interrupted system call` from the
decision core. Only that text, on an exit that is neither 0 nor 2, is retried
(twice more at most); every other failure stays fail-closed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

LIB = Path(__file__).resolve().parents[2] / "plugins/onex/hooks/lib/bash_guard_core.sh"


def _run(tmp_path: Path, stub_body: str, phase: str = "") -> tuple[str, str, str]:
    """Run onex_guard_core against a stub core; return (rc, out, attempts)."""
    count = tmp_path / "count"
    count.write_text("0")
    stub = tmp_path / "stub.sh"
    stub.write_text(
        f'#!/bin/bash\nn=$(( $(cat "{count}") + 1 )); echo $n > "{count}"\n' + stub_body
    )
    stub.chmod(0o755)
    script = f"""
source "{LIB}"
{"ONEX_BASH_GUARDS_PHASE=replay; ONEX_BASH_GUARDS_RC_s=1; ONEX_BASH_GUARDS_OUT_s='Interrupted system call'; ONEX_BASH_GUARDS_SLOT=s" if phase == "replay" else ""}
onex_guard_core --stdin x --stderr merge -- "{stub}"
printf '%s\\n%s\\n' "$ONEX_GUARD_RC" "$ONEX_GUARD_OUT"
"""
    res = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, check=True
    )
    rc, _, out = res.stdout.partition("\n")
    return rc, out.strip(), count.read_text().strip()


EINTR_ONCE = (
    'if [[ $n -eq 1 ]]; then echo "OSError: [Errno 4] Interrupted system call" >&2; exit 1; fi\n'
    "echo ok; exit 0\n"
)


def test_eintr_once_then_pass(tmp_path: Path) -> None:
    rc, out, attempts = _run(tmp_path, EINTR_ONCE)
    assert (rc, out, attempts) == ("0", "ok", "2")


def test_eintr_replay_phase_reruns_core(tmp_path: Path) -> None:
    rc, out, attempts = _run(tmp_path, "echo ok; exit 0\n", phase="replay")
    assert (rc, out, attempts) == ("0", "ok", "1")


def test_other_failure_not_retried(tmp_path: Path) -> None:
    rc, out, attempts = _run(tmp_path, 'echo "boom: disk full"; exit 1\n')
    assert rc == "1" and "disk full" in out and attempts == "1"


def test_eintr_text_on_exit_2_not_retried(tmp_path: Path) -> None:
    rc, _, attempts = _run(tmp_path, 'echo "Interrupted system call"; exit 2\n')
    assert rc == "2" and attempts == "1"


def test_persistent_eintr_stops_after_three_attempts(tmp_path: Path) -> None:
    rc, out, attempts = _run(tmp_path, 'echo "Interrupted system call"; exit 1\n')
    assert rc == "1" and "Interrupted system call" in out and attempts == "3"

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""onex_guard_core retries a decision core that died of a transient EINTR (OMN-20118).

four lanes blocked for good by `Interrupted system call` raised inside
a decision core. The runner retries up to two more times, and only when the exit
is not 0 or 2 and the output names that error. Any other failure stays fail-closed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

RUNNER = (
    Path(__file__).resolve().parents[2] / "plugins/onex/hooks/lib/bash_guard_core.sh"
)

# A stub core: fails `FAILS` times (message MSG, exit RC), then passes.
STUB = """#!/bin/bash
n=$(cat "$COUNT" 2>/dev/null || echo 0)
echo $((n+1)) > "$COUNT"
if [[ $n -lt $FAILS ]]; then echo "$MSG"; exit "$FAIL_RC"; fi
echo CORE-OK; exit 0
"""


def _run(
    tmp_path: Path, fails: int, msg: str, fail_rc: int = 1, phase: str = ""
) -> tuple[str, int]:
    stub = tmp_path / "stub.sh"
    stub.write_text(STUB)
    stub.chmod(0o755)
    count = tmp_path / "count"
    pre = ""
    if phase == "replay":
        pre = (
            "ONEX_BASH_GUARDS_PHASE=replay ONEX_BASH_GUARDS_SLOT=1; "
            f'ONEX_BASH_GUARDS_RC_1={fail_rc}; ONEX_BASH_GUARDS_OUT_1="{msg}"; '
        )
    script = (
        f'source "{RUNNER}"; {pre}'
        f'onex_guard_core --stderr merge -- "{stub}"; '
        'printf "%s|%s|" "$ONEX_GUARD_RC" "$ONEX_GUARD_OUT"; cat "$COUNT" 2>/dev/null; true'
    )
    out = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin",
            "COUNT": str(count),
            "FAILS": str(fails),
            "MSG": msg,
            "FAIL_RC": str(fail_rc),
        },
    )
    assert out.returncode == 0, out.stderr
    rc, rest = out.stdout.split("|", 1)
    return rest, int(rc)


@pytest.mark.parametrize("phase", ["", "replay"])
def test_core_failing_once_with_eintr_passes(tmp_path: Path, phase: str) -> None:
    rest, rc = _run(
        tmp_path, 1, "OSError: [Errno 4] Interrupted system call", phase=phase
    )
    assert rc == 0, rest
    assert "CORE-OK" in rest


def test_core_failing_twice_with_eintr_still_passes(tmp_path: Path) -> None:
    rest, rc = _run(tmp_path, 2, "OSError: [Errno 4] Interrupted system call")
    assert rc == 0, rest


def test_core_failing_three_times_blocks_after_two_retries(tmp_path: Path) -> None:
    rest, rc = _run(tmp_path, 9, "OSError: [Errno 4] Interrupted system call")
    assert rc != 0
    assert rest.rstrip().endswith("3"), rest  # one run + two retries


@pytest.mark.parametrize("phase", ["", "replay"])
def test_other_failure_text_is_not_retried(tmp_path: Path, phase: str) -> None:
    rest, rc = _run(tmp_path, 1, "ImportError: no module named x", phase=phase)
    assert rc != 0
    assert "CORE-OK" not in rest


def test_exit_2_with_eintr_text_is_a_verdict_not_retried(tmp_path: Path) -> None:
    rest, rc = _run(tmp_path, 1, "refused: Interrupted system call", fail_rc=2)
    assert rc == 2
    assert rest.rstrip().endswith("1"), rest

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The auto-checkpoint hook keeps its retention cap without ending 141 [OMN-28152].

On a loaded host with a full checkpoint folder the hook ended with 141 and no
text: its retention step piped ``ls`` into ``head`` under ``set -o pipefail``,
and ``head`` closed the pipe before ``ls`` had written every name. The retention
step now starts no pipeline. Each case runs the real script with a hermetic HOME
and a stand-in ``ls`` that writes its names one at a time, which is the slow
writer that made the old pipeline fail.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "plugins/onex/hooks/scripts/post_tool_use_auto_checkpoint.sh"
)


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


@pytest.mark.skipif(shutil.which("jq") is None, reason="the hook needs jq")
def test_a_full_checkpoint_folder_is_pruned_and_the_hook_exits_zero(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    handoffs = home / ".claude" / "handoffs"
    handoffs.mkdir(parents=True)
    for number in range(5):
        (handoffs / f"checkpoint-20260101-00000{number}.md").write_text("old")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    _stub(stubs / "gh", "exit 1")
    _stub(
        stubs / "ls",
        'shift\nfor f in "$@"; do printf \'%s\\n\' "$f"; sleep 0.1; done',
    )

    result = subprocess.run(
        ["bash", str(_SCRIPT)],
        input=json.dumps({"tool_input": {"command": "git commit -m x"}}),
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "HOME": str(home),
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "OMNICLAUDE_CHECKPOINT_RETENTION": "3",
        },
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, (result.returncode, result.stderr)
    kept = sorted(p.name for p in handoffs.glob("checkpoint-*.md"))
    assert len(kept) == 3, kept
    assert kept[:2] == [
        "checkpoint-20260101-000003.md",
        "checkpoint-20260101-000004.md",
    ]

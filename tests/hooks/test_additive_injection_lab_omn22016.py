# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""AC4: a lab Claude session receives, holds and quotes the injected package (OMN-22016).

Run on a lab host with a Claude login: ``uv run pytest -k additive_injection_lab``.
``tests/hooks/conftest.py`` collects this file only for that selection, so a suite run
neither starts a Claude session nor records a skip.

The session is started by the delegation call effect's agent-session handler. Its one
project hook is the pinned release's ``onex-claude-code-hook`` entry against the real
context-pack orchestrator with ``session_start`` listed; the bus leg is the in-process
client double of the sibling tests.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from omnimarket.nodes.node_llm_delegation_call_effect.handlers.handler_agent_session import (
    HandlerAgentSession,
)

from tests.hooks.additive_rows_support_omn22016 import BUDGETS_MS, write_routing

pytestmark = pytest.mark.e2e

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL = "sonnet"

HOOK_SCRIPT = """\
import io, json, os, sys
sys.path.insert(0, {repo!r})
os.environ["OMNI_HOME"] = {workspace!r}
os.environ["ONEX_HOOK_EMIT_JOURNAL_DIR"] = {journal!r}
os.environ["TASK_CLASS_CONTRACT_PATH"] = {routing!r}
from tests.hooks.additive_rows_support_omn22016 import (
    OrchestratorClient, enabled_orchestrator, main,
)
raw = sys.stdin.read()
out, err = io.StringIO(), io.StringIO()
code = main(
    ["--binding", "session_start"],
    client=OrchestratorClient(enabled_orchestrator({sentinel!r}, "session_start")),
    stdin=io.StringIO(raw), stdout=out, stderr=err,
)
with open({record!r}, "w", encoding="utf-8") as handle:
    json.dump({{"input": json.loads(raw), "stdout": out.getvalue(), "stderr": err.getvalue()}}, handle)
sys.stdout.write(out.getvalue())
sys.exit(code)
"""


def _attachments(transcript: Path) -> list[dict[str, Any]]:
    entries = [json.loads(line) for line in transcript.read_text().splitlines()]
    return [e["attachment"] for e in entries if e.get("type") == "attachment"]


def test_additive_injection_lab_session_quotes_the_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    sentinel = f"SENTINEL-TC11-{uuid.uuid4().hex}"
    workspace = tmp_path / "workspace"
    project = workspace / "omniclaude"
    (project / ".claude").mkdir(parents=True)
    write_routing(tmp_path / "routing.yaml")
    record = tmp_path / "hook-record.json"
    script = tmp_path / "hook.py"
    script.write_text(
        HOOK_SCRIPT.format(
            repo=str(REPO_ROOT),
            workspace=str(workspace),
            journal=str(tmp_path / "journal"),
            routing=str(tmp_path / "routing.yaml"),
            sentinel=sentinel,
            record=str(record),
        ),
        encoding="utf-8",
    )
    command = shlex.join([sys.executable, str(script)])
    hooks = {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}
    (project / ".claude" / "settings.json").write_text(json.dumps({"hooks": hooks}))
    monkeypatch.chdir(project)

    code = HandlerAgentSession().run(
        MODEL,
        "This is a test of a SessionStart hook. The context that hook added to this "
        "session holds one token that starts with SENTINEL-TC11-. Reply with that "
        "token and nothing else. Do not use any tool.",
    )
    answer = capfd.readouterr().out

    assert code == 0, answer
    assert sentinel in answer, "the model did not quote the sentinel"
    seen = json.loads(record.read_text())
    package = json.loads(seen["stdout"])["hookSpecificOutput"]["additionalContext"]
    echoed = re.search(r"sha256=([0-9a-f]{64})", seen["stderr"])
    assert echoed, seen["stderr"]

    attachments = _attachments(Path(seen["input"]["transcript_path"]))
    held = [
        text
        for a in attachments
        if a.get("type") == "hook_additional_context"
        for text in a["content"]
        if sentinel in text
    ]
    assert held == [package], "the transcript does not hold the package as sent"
    assert hashlib.sha256(held[0].encode("utf-8")).hexdigest() == echoed.group(1)

    durations = [
        a["durationMs"]
        for a in attachments
        if a.get("command") == command and "durationMs" in a
    ]
    assert len(durations) == 1, attachments
    assert durations[0] <= BUDGETS_MS["session_start"], "injected after the budget"
    sys.stdout.write(
        f"AC4 sha256={echoed.group(1)} duration_ms={durations[0]} "
        f"session={seen['input']['session_id']}\n"
    )

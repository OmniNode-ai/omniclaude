# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""A subagent's first prompt reaches the restricted content path (OMN-19513).

No hook carries it: ``SubagentStart`` has no prompt field, and no
``UserPromptSubmit`` fires for a spawned agent. ``SubagentStop`` names the
agent's own transcript, whose first user message is the prompt. These tests
drive the producer's entrypoint with a fixture transcript.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import hook_claude_capture as claude_capture
import hook_content_capture as capture_mod
import hook_emit_health as health
import hook_emit_journal as journal
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("hook_lane_overlay")]

SESSION = "0f0f0f0f-1111-2222-3333-444444444444"
AGENT = "a0123456789abcdef"
# Several lines, so a truncated or first-line-only capture fails.
PROMPT = "fixture first prompt line one\n" + "fixture filler line\n" * 400 + "end"


@pytest.fixture
def jdir(tmp_path: Path) -> Path:
    directory = tmp_path / "state" / "hook_emit_journal"
    directory.mkdir(parents=True)
    health.write_status(
        capture_mod.status_path_for(directory),
        health.ModelDrainerStatus(
            last_cycle_at=1.0,
            last_publish_at=None,
            published_total=0,
            pid=1,
            publishable_event_types=("content.captured", "hook.event"),
        ),
    )
    return directory


@pytest.fixture(autouse=True)
def _capture_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(capture_mod.OPT_OUT_ENV, raising=False)
    monkeypatch.delenv(claude_capture.OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(claude_capture, "lane_grant_pending", lambda: False)


def _subagent_stop(tmp_path: Path, *subdirs: str, content: Any) -> dict[str, Any]:
    """A ``SubagentStop`` payload beside a fixture transcript of one agent."""
    directory = tmp_path.joinpath("project", SESSION, "subagents", *subdirs)
    directory.mkdir(parents=True)
    transcript = directory / f"agent-{AGENT}.jsonl"
    entries = [
        {"type": "attachment"},
        {
            "type": "user",
            "isSidechain": True,
            "message": {"role": "user", "content": content},
        },
        {"type": "user", "message": {"role": "user", "content": "a later turn"}},
    ]
    transcript.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8"
    )
    return {
        "hook_event_name": "SubagentStop",
        "session_id": SESSION,
        "agent_id": AGENT,
        "agent_type": "general-purpose",
        "agent_transcript_path": str(transcript),
        "transcript_path": str(tmp_path / "project" / f"{SESSION}.jsonl"),
        "cwd": str(tmp_path),
        "stop_hook_active": False,
    }


def _run(monkeypatch: pytest.MonkeyPatch, jdir: Path, stdin: dict[str, Any]) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(stdin)))
    assert claude_capture.main(["--journal-dir", str(jdir)]) == 0


def _payloads(journal_dir: Path, event_type: str) -> list[dict[str, Any]]:
    return [
        dict(entry.record.payload)
        for entry in journal.list_pending(journal_dir)
        if entry.record.event_type == event_type
    ]


@pytest.mark.parametrize(
    ("subdirs", "content"),
    [
        pytest.param((), PROMPT, id="subagent"),
        pytest.param(
            ("workflows", "wf_fixture"),
            [{"type": "text", "text": PROMPT}],
            id="workflow-agent",
        ),
    ],
)
def test_the_first_prompt_is_captured_whole_on_the_content_path_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    jdir: Path,
    subdirs: tuple[str, ...],
    content: Any,
) -> None:
    _run(monkeypatch, jdir, _subagent_stop(tmp_path, *subdirs, content=content))

    records = _payloads(jdir, "content.captured")
    assert [r["content_kind"] for r in records] == ["agent_prompt"]
    assert records[0]["content"] == PROMPT
    assert records[0]["agent_id"] == AGENT
    assert records[0]["session_id"] == SESSION
    assert records[0]["hook_source"] == "subagent_stop"
    metadata = _payloads(jdir, "hook.event")
    assert len(metadata) == 1
    assert "fixture first prompt" not in json.dumps(metadata)


def test_a_second_stop_of_one_agent_does_not_send_the_prompt_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jdir: Path
) -> None:
    stdin = _subagent_stop(tmp_path, content=PROMPT)

    _run(monkeypatch, jdir, stdin)
    _run(monkeypatch, jdir, {**stdin, "stop_hook_active": True})

    assert len(_payloads(jdir, "content.captured")) == 1


def test_two_agents_with_one_prompt_in_one_session_are_each_captured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jdir: Path
) -> None:
    """The once-only marker is per agent: a repeated prompt is not dropped."""
    first = _subagent_stop(tmp_path, "workflows", "wf_one", content=PROMPT)
    second = _subagent_stop(tmp_path, "workflows", "wf_two", content=PROMPT)
    second["agent_id"] = "afedcba9876543210"

    _run(monkeypatch, jdir, first)
    _run(monkeypatch, jdir, second)

    records = _payloads(jdir, "content.captured")
    assert sorted(r["agent_id"] for r in records) == [AGENT, "afedcba9876543210"]
    assert [r["content"] for r in records] == [PROMPT, PROMPT]


def test_a_prompt_of_several_text_blocks_is_captured_whole(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jdir: Path
) -> None:
    """Every text block is sent, and no block of it reaches the metadata topic."""
    blocks = ["marker of the first block", "marker of the second block"]
    content = [{"type": "text", "text": block} for block in blocks]

    _run(monkeypatch, jdir, _subagent_stop(tmp_path, content=content))

    records = _payloads(jdir, "content.captured")
    assert [r["content"] for r in records] == ["\n".join(blocks)]
    metadata = json.dumps(_payloads(jdir, "hook.event"))
    assert not [block for block in blocks if block in metadata]


def test_no_transcript_sends_no_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jdir: Path
) -> None:
    stdin = _subagent_stop(tmp_path, content=PROMPT)
    Path(stdin["agent_transcript_path"]).unlink()

    _run(monkeypatch, jdir, stdin)

    assert _payloads(jdir, "content.captured") == []


def test_the_content_opt_out_stops_the_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, jdir: Path
) -> None:
    monkeypatch.setenv(capture_mod.OPT_OUT_ENV, "off")

    _run(monkeypatch, jdir, _subagent_stop(tmp_path, content=PROMPT))

    assert _payloads(jdir, "content.captured") == []

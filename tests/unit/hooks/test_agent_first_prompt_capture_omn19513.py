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
import time
from pathlib import Path
from typing import Any

import hook_claude_capture as claude_capture
import hook_content_capture as capture_mod
import hook_emit_health as health
import hook_emit_journal as journal
import hook_lane_attribution as lane_attribution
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


@pytest.mark.parametrize(
    ("subdirs", "missed"),
    [
        pytest.param((), False, id="subagent"),
        pytest.param(("workflows", "wf_fixture"), False, id="workflow-agent"),
        pytest.param(
            ("workflows", "wf_fixture"), True, id="workflow-agent-after-a-missed-search"
        ),
    ],
)
def test_the_prompt_record_is_filed_under_the_agents_own_lane(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    jdir: Path,
    subdirs: tuple[str, ...],
    missed: bool,
) -> None:
    """Lane and actor are the agent's own on both records, never the parent's.

    The payload names the agent's transcript. A lookup from the parent's searches
    the workflow runs, and one recorded miss of it filed the prompt under the
    lane the parent's process declares.
    """
    monkeypatch.setenv(lane_attribution.LANE_ENV, "fixture-parent-lane")
    content = "You are lane fixture-agent-lane (parent fixture-parent)\nbody"
    stdin = _subagent_stop(tmp_path, *subdirs, content=content)
    sidecar = Path(stdin["agent_transcript_path"]).with_suffix(".meta.json")
    sidecar.write_text(json.dumps({"agentType": "general-purpose"}), encoding="utf-8")
    if missed:
        entry = claude_capture.sidecar_index_dir_for(jdir) / SESSION / AGENT
        entry.parent.mkdir(parents=True)
        entry.write_text(f"{claude_capture._MISS_MARK} {time.time()}", encoding="utf-8")

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(stdin)))
    argv = ["--journal-dir", str(jdir), "--actor", "codex"]
    assert claude_capture.main(argv) == 0

    records = _payloads(jdir, "content.captured") + _payloads(jdir, "hook.event")
    assert [(r["lane"], r["lane_source"], r["actor"]) for r in records] == [
        ("fixture-agent-lane", lane_attribution.LANE_SOURCE_PROMPT, "codex")
    ] * 2
    workspace = lane_attribution.workspace_relative(tmp_path)
    assert workspace
    assert [r["workspace_path"] for r in records] == [workspace] * 2


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param(("agent_transcript_path",), id="found-by-the-parents-path"),
        pytest.param(
            ("agent_transcript_path", "transcript_path"), id="found-by-the-ids"
        ),
    ],
)
def test_a_stop_that_does_not_name_the_agents_transcript_still_sends_the_prompt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    jdir: Path,
    missing: tuple[str, ...],
) -> None:
    monkeypatch.setenv(lane_attribution.LANE_ENV, "fixture-parent-lane")
    content = "You are lane fixture-agent-lane (parent fixture-parent)\nbody"
    stdin = _subagent_stop(tmp_path, content=content)
    Path(stdin["agent_transcript_path"]).with_suffix(".meta.json").write_text("{}")
    if "transcript_path" in missing:
        monkeypatch.setenv(lane_attribution.CLAUDE_PROJECTS_ENV, str(tmp_path))
    for key in missing:
        del stdin[key]

    _run(monkeypatch, jdir, stdin)

    records = _payloads(jdir, "content.captured")
    assert [(r["content"], r["lane"]) for r in records] == [
        (content, "fixture-agent-lane")
    ]


def test_a_stop_that_names_no_agent_sends_no_prompt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    jdir: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A prompt with no agent id would be filed as the main session's own."""
    stdin = _subagent_stop(tmp_path, content=PROMPT)
    unnamed = {key: value for key, value in stdin.items() if key != "agent_id"}

    _run(monkeypatch, jdir, unnamed)

    assert _payloads(jdir, "content.captured") == []
    assert "content record(s)" not in capsys.readouterr().err

    # Positive control: the hook log counts the record of the stop that names it.
    _run(monkeypatch, jdir, stdin)
    assert "journalled 1 content record(s)" in capsys.readouterr().err

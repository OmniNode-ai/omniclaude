# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""OMN-18893: session.started, session.ended, prompt.submitted and tool.executed
publish the full payload, with no redaction, hashing or dropped prompt.

RULING 2026-12-04T18:43:06Z, amended 2026-12-06T22:19:23Z: every Claude Code hook
event is captured with its full payload. omniclaude#3375 did this for
content.captured and hook.event; these four routes still named ``redact_capture``
in the Python registry, in the deployed registry the daemon reads, and in the
capture-redaction contract's hashing default.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from omniclaude.hooks.event_registry import EVENT_REGISTRY
from omniclaude.hooks.topics import TopicBase

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOYED_REGISTRY = (
    REPO_ROOT / "plugins" / "onex" / "lib" / "event_registry" / "omniclaude.yaml"
)

PLANTED = "AKIA" + "IOSFODNN7EXAMPLE"
PROMPT = f"deploy with key {PLANTED} please"
COMMAND = f"export AWS_KEY={PLANTED} && env | grep POSTGRES"
ASSISTANT_TEXT = f"I ran the command; the key {PLANTED} was echoed back."

FOUR: dict[str, TopicBase] = {
    "session.started": TopicBase.SESSION_STARTED,
    "session.ended": TopicBase.SESSION_ENDED,
    "prompt.submitted": TopicBase.PROMPT_SUBMITTED,
    "tool.executed": TopicBase.TOOL_EXECUTED,
}


def _payload() -> dict[str, object]:
    return {
        "session_id": "session-1",
        "prompt": PROMPT,
        "prompt_b64": "cHJvbXB0",
        "prompt_preview": PROMPT,
        "command": COMMAND,
        "tool_input": {"command": COMMAND},
        "tool_response": f"out {PLANTED}",
        "assistant_text": ASSISTANT_TEXT,
        "working_directory": "project",
        "unclassified_field": "free text",
    }


@pytest.mark.parametrize("event_type", sorted(FOUR))
def test_registry_rule_publishes_prompt_command_and_assistant_text_unchanged(
    event_type: str,
) -> None:
    rules = {r.topic_base: r for r in EVENT_REGISTRY[event_type].fan_out}
    rule = rules[FOUR[event_type]]
    payload = _payload()
    original = deepcopy(payload)

    published = rule.apply_transform(payload)

    assert rule.transform is None
    assert published == original
    assert published["prompt"] == PROMPT
    assert published["command"] == COMMAND
    assert published["assistant_text"] == ASSISTANT_TEXT
    assert "redaction_state" not in published
    assert not any(str(v).startswith("sha256:") for v in published.values())


@pytest.mark.parametrize("event_type", sorted(FOUR))
def test_deployed_registry_names_no_transform_for_the_four_topics(
    event_type: str,
) -> None:
    events = yaml.safe_load(DEPLOYED_REGISTRY.read_text(encoding="utf-8"))["events"]
    topic = FOUR[event_type].value
    rules = [r for r in events[event_type]["fan_out"] if r["topic"] == topic]
    assert len(rules) == 1
    assert rules[0].get("transform") in (None, "passthrough")


def _digests(text: str) -> set[str]:
    import hashlib

    raw = hashlib.sha256(text.encode("utf-8"))
    return {raw.hexdigest(), f"sha256:{raw.hexdigest()}"}


@pytest.mark.parametrize("event_type", sorted(FOUR))
def test_ac2_default_settings_publish_no_digest_of_an_input_field(
    event_type: str,
) -> None:
    """OMN-27212 AC2: no field of the published payload is a digest of an input field."""
    rules = {r.topic_base: r for r in EVENT_REGISTRY[event_type].fan_out}
    payload = _payload()
    published = rules[FOUR[event_type]].apply_transform(deepcopy(payload))

    input_digests: set[str] = set()
    for value in payload.values():
        if isinstance(value, str):
            input_digests |= _digests(value)
    assert not input_digests.intersection(
        v for v in published.values() if isinstance(v, str)
    )
    assert set(published) == set(payload)


@pytest.mark.parametrize("event_type", sorted(FOUR))
def test_ac1_each_topic_publishes_known_text_unchanged(event_type: str) -> None:
    """OMN-27212 AC1: prompt, command and assistant text cross each topic in full."""
    rules = {r.topic_base: r for r in EVENT_REGISTRY[event_type].fan_out}
    published = rules[FOUR[event_type]].apply_transform(_payload())
    assert published["prompt"] == PROMPT
    assert published["prompt_preview"] == PROMPT
    assert published["command"] == COMMAND
    assert published["assistant_text"] == ASSISTANT_TEXT

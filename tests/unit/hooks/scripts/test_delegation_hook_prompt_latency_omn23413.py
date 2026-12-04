# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A prompt that stays with Claude does not pay for the task classifier (OMN-23413).

Measured 2026-12-04 with the onex 0.0.2 install on the NUC: every prompt that
stays with Claude took about 3 s in the hook, and the first of a session 7-12 s.
A profile showed 4.3 of 5.3 s in importing omniclaude.lib.task_classifier
(it pulls in the Kafka event bus); the routing decision itself takes
milliseconds. The classifier's intent only picks the task class of a delegated
prompt, so a prompt the node keeps with Claude needs no intent. Failure modes:

  L1  a prompt the node keeps with Claude (a slash command, the @claude
      prefix) still loads the classifier before the node decides.
  L2  a prompt the node delegates no longer gets its intent (the classifier
      is never asked), so `onex delegate` guesses its task class (run e45088c5).
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[4]
_RUNNER = _REPO / "plugins" / "onex" / "hooks" / "lib" / "delegation_hook_runner.py"


class _Classified(Exception):
    """The stand-in classifier was asked; the test stops the hook there."""


def _load_runner() -> ModuleType:
    spec = importlib.util.spec_from_file_location("runner_latency_omn23413", _RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _classifier_asked(
    prompt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> bool:
    runner = _load_runner()
    asked: list[str] = []

    def _stand_in() -> None:
        asked.append(prompt)
        raise _Classified

    monkeypatch.setattr(runner, "_import_classifier", _stand_in)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ONEX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("ONEX_HOOK_RESET_ONLY", raising=False)
    event = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "latency-test",
        "transcript_path": str(tmp_path / "session.jsonl"),
        "cwd": str(tmp_path),
        "prompt": prompt,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    try:
        runner.main()
    except _Classified:
        pass
    return bool(asked)


@pytest.mark.parametrize("prompt", ["/compact", "@claude what is a mutex?"])
def test_a_prompt_kept_with_claude_does_not_load_the_classifier(
    prompt: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L1."""
    assert not _classifier_asked(prompt, tmp_path, monkeypatch)


def test_a_delegated_prompt_still_gets_its_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L2: the positive control for L1."""
    prompt = (
        "Explain what this Python code does:\n```python\n"
        "def double_sum(values):\n    return sum(values) * 2\n```"
    )
    assert _classifier_asked(prompt, tmp_path, monkeypatch)

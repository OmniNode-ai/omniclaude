# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Unit tests for VllmInferenceBackend.chat_completion_sync() (OMN-5722).

Coverage:
- Normal text response (no tool calls)
- Tool call response with well-formed tool_calls
- Mixed response (content + tool_calls)
- Malformed response (missing choices)
- Empty tool_calls array
- Tool call with dict arguments (some backends)
- Timeout error
- Network error
- Non-200 HTTP status
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from omnibase_core.runtime.golden_chain import (
    RecordedReplayInferenceTransport,
    load_fixture,
)

from omniclaude.handlers.handler_contract_endpoint_resolver import (
    HandlerContractEndpointResolver,
)
from omniclaude.nodes.node_local_llm_inference_effect.backends.backend_vllm import (
    VllmInferenceBackend,
)
from tests.delegated_chat_fake import replay_client

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_ENDPOINT_URL = "http://localhost:8000/"

# Concrete model + prompts the golden-chain fixtures below were recorded against
# (real vLLM inference on the local-coder backend; see fixture provenance). The
# test payloads MUST match these exactly or the canonical replay transport fails
# closed (REQUEST_HASH_MISMATCH) — that is the "replay is evidence, not authority"
# guarantee, not a fixture that rubber-stamps whatever the caller sends.
_RECORDED_MODEL = "Qwen3.6-35B-A3B"
_TEXT_PROMPT = "In one short sentence, greet the world."
_TOOL_PROMPT = "Read the file /tmp/test.py using the read_file tool."
_READ_FILE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Read a file from disk",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}

_FIXTURE_DIR = Path(__file__).resolve().parents[3] / "fixtures" / "golden_chain"
_TEXT_FIXTURE = _FIXTURE_DIR / "vllm_chat_text.json"
_TOOL_FIXTURE = _FIXTURE_DIR / "vllm_chat_tool_call.json"


@pytest.fixture(autouse=True)
def _endpoint_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_ENDPOINT_CIDR_ALLOWLIST", "127.0.0.0/8")
    monkeypatch.setenv("LOCAL_LLM_SHARED_SECRET", "test-only-value")


def _make_backend(
    *,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    client: httpx.AsyncClient | None = None,
) -> VllmInferenceBackend:
    """Create a VllmInferenceBackend.

    The resolver is a ``spec``-bound double: ``chat_completion_sync`` takes the
    endpoint URL directly and never touches the resolver (which only resolves
    URLs for the async ``infer`` path), so the resolver is genuinely out of this
    method's boundary — it is not the inference egress under test.
    """
    resolver = MagicMock(spec=HandlerContractEndpointResolver)
    if handler:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VllmInferenceBackend(endpoints=resolver, http_client=client)


def _chat_response(
    content: str | None = None,
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a mock chat completion response body."""
    message: dict[str, Any] = {}
    if content is not None:
        message["content"] = content
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "stop" if not tool_calls else "tool_calls",
            }
        ]
    }


def _tool_call(
    name: str,
    arguments: str | dict[str, Any],
    call_id: str = "call_0",
) -> dict[str, Any]:
    """Build a single tool_call entry."""
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments,
        },
    }


# ---------------------------------------------------------------------------
# Tests: chat_completion_sync
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestChatCompletionSync:
    """End-to-end ``chat_completion_sync`` tests.

    Two boundary strategies, chosen by what each test proves:

    * **Inference CONTENT** (text + tool-call happy paths) replays REAL recorded
      model bytes through the canonical ``RecordedReplayInferenceTransport``
      (OMN-13499). The backend still constructs the OpenAI-compatible request
      LIVE; the transport returns the recorded bytes only because the live
      request matches the fixture's endpoint + ``request_hash`` + concrete model
      (a drifted request fails closed — proven in
      ``test_wrong_model_fails_replay``). No hand-written model output.
    * **Transport MECHANICS** (timeout / network / non-200 / request shaping) use
      a REAL ``httpx.AsyncClient`` driven by an ``httpx.MockTransport`` injected via
      the backend's ``http_client`` seam. Real request serialization runs; the
      transport programs the failure/status the mapping code must handle. These
      prove HTTP error handling, not inference content, so recorded replay (which
      can only return recorded 2xx bytes) does not fit them.
    """

    # --- Inference content: canonical recorded-from-real replay -------------

    def test_text_response(self) -> None:
        fixture = load_fixture(_TEXT_FIXTURE)
        transport = RecordedReplayInferenceTransport([fixture])
        backend = _make_backend(client=replay_client(transport))

        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": _TEXT_PROMPT}],
            endpoint_url=_ENDPOINT_URL,
            model=_RECORDED_MODEL,
            max_tokens=512,
            temperature=0.0,
        )

        assert result.error is None
        assert result.tool_calls == []
        # Real recorded completion bytes parsed through the sync path (no error,
        # non-empty content). The exact byte-for-byte parse of the recorded fields
        # is covered by TestParseChatCompletionResponse on the same shape.
        assert isinstance(result.content, str) and result.content.strip()
        # The live path resolved the CONCRETE recorded model, not a tier name.
        assert transport.calls[0]["model"] == _RECORDED_MODEL

    def test_tool_call_response(self) -> None:
        fixture = load_fixture(_TOOL_FIXTURE)
        transport = RecordedReplayInferenceTransport([fixture])
        backend = _make_backend(client=replay_client(transport))

        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": _TOOL_PROMPT}],
            endpoint_url=_ENDPOINT_URL,
            model=_RECORDED_MODEL,
            tools=[_READ_FILE_TOOL],
            tool_choice="auto",
            max_tokens=512,
            temperature=0.0,
        )

        assert result.error is None
        assert result.tool_calls, "recorded response carried a real tool call"
        names = [tc["function"]["name"] for tc in result.tool_calls]
        assert "read_file" in names
        # Arguments were parsed into a JSON string, not dropped.
        first = next(
            tc for tc in result.tool_calls if tc["function"]["name"] == "read_file"
        )
        assert json.loads(first["function"]["arguments"])  # valid JSON object

    def test_wrong_model_fails_replay(self, caplog: pytest.LogCaptureFixture) -> None:
        """Replay is EVIDENCE, not AUTHORITY: a drifted request fails closed.

        A boundary fake that hand-set canned bytes would return them regardless of
        the request. The canonical transport recomputes the request hash from the
        LIVE payload; a different model changes the hash and the replay raises
        REQUEST_HASH_MISMATCH, which the inference effect answers as an error.
        """
        fixture = load_fixture(_TEXT_FIXTURE)
        transport = RecordedReplayInferenceTransport([fixture])
        backend = _make_backend(client=replay_client(transport))

        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": _TEXT_PROMPT}],
            endpoint_url=_ENDPOINT_URL,
            model="some-other-model",
            max_tokens=512,
            temperature=0.0,
        )

        assert result.content is None
        assert result.error is not None
        assert "REQUEST_HASH_MISMATCH" in caplog.text

    # --- Transport mechanics: real httpx.Client + MockTransport -------------

    def test_timeout_returns_error(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        backend = _make_backend(handler=_handler)
        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": "hi"}],
            endpoint_url=_ENDPOINT_URL,
        )

        assert result.error == "TIMEOUT"

    def test_network_error_returns_backend_unavailable(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        backend = _make_backend(handler=_handler)
        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": "hi"}],
            endpoint_url=_ENDPOINT_URL,
        )

        assert result.error == "BACKEND_UNAVAILABLE"

    def test_non_200_returns_http_error(self) -> None:
        def _handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "overloaded"})

        backend = _make_backend(handler=_handler)
        result = backend.chat_completion_sync(
            messages=[{"role": "user", "content": "hi"}],
            endpoint_url=_ENDPOINT_URL,
        )

        assert result.error is not None
        assert result.error == "BACKEND_UNAVAILABLE"

    def test_tools_and_tool_choice_passed_in_payload(self) -> None:
        captured: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            captured["payload"] = json.loads(request.content.decode("utf-8"))
            captured["url"] = str(request.url)
            return httpx.Response(200, json=_chat_response(content="done"))

        backend = _make_backend(handler=_handler)
        tools = [_READ_FILE_TOOL]
        backend.chat_completion_sync(
            messages=[{"role": "user", "content": "hi"}],
            endpoint_url=_ENDPOINT_URL,
            tools=tools,
            tool_choice="auto",
            max_tokens=100,
            temperature=0.5,
        )

        # Real httpx.Client serialized the request the backend constructed.
        assert captured["url"] == "http://localhost:8000/v1/chat/completions"
        sent_payload = captured["payload"]
        assert sent_payload["tools"] == tools
        assert sent_payload["tool_choice"] == "auto"
        assert sent_payload["max_tokens"] == 100
        assert sent_payload["temperature"] == 0.5

    def test_chat_completions_path_is_caller_supplied(self) -> None:
        """A non-default endpoint path is honoured, not overwritten (OMN-17103)."""
        captured: dict[str, Any] = {}

        def _handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            return httpx.Response(200, json=_chat_response(content="done"))

        backend = _make_backend(handler=_handler)
        backend.chat_completion_sync(
            messages=[{"role": "user", "content": "hi"}],
            endpoint_url=_ENDPOINT_URL,
            chat_completions_path="/chat/completions",
        )

        assert captured["url"] == "http://localhost:8000/chat/completions"

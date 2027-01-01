# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Unit tests for VllmInferenceBackend (OMN-2799).

Coverage:
- Success path: choices[0].message.content returned
- Timeout -> ModelSkillResult(error_code="TIMEOUT")
- Connection error and 5xx -> BACKEND_UNAVAILABLE
- Missing `choices` in response -> BACKEND_UNAVAILABLE
- Semaphore blocks beyond MAX_CONCURRENT (test with 5 concurrent calls, cap=4)
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import httpx
import pytest

from omniclaude.handlers.handler_contract_endpoint_resolver import (
    HandlerContractEndpointResolver,
)
from omniclaude.models.model_contract_endpoint import ModelContractEndpoint
from omniclaude.nodes.node_local_llm_inference_effect.backends.backend_vllm import (
    VllmInferenceBackend,
)
from omniclaude.nodes.node_local_llm_inference_effect.models import (
    ModelLocalLlmInferenceRequest,
)
from omniclaude.shared.models.model_skill_result import SkillResultStatus

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_FAKE_ENDPOINT = ModelContractEndpoint(
    backend_id="local-coder",
    url="http://127.0.0.1:8000/v1/chat/completions",
    model_name="test-model",
)


def _make_registry(
    endpoint: ModelContractEndpoint | None = _FAKE_ENDPOINT,
) -> MagicMock:
    """Create a mock HandlerContractEndpointResolver."""
    resolver = MagicMock(spec=HandlerContractEndpointResolver)
    resolver.resolve.return_value = endpoint
    return resolver


def _make_request(
    prompt: str = "Hello",
    correlation_id: UUID | None = None,
) -> ModelLocalLlmInferenceRequest:
    """Create a minimal inference request."""
    return ModelLocalLlmInferenceRequest(
        prompt=prompt,
        correlation_id=correlation_id or uuid4(),
    )


@pytest.fixture(autouse=True)
def _endpoint_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_ENDPOINT_CIDR_ALLOWLIST", "127.0.0.0/8")
    monkeypatch.setenv("LOCAL_LLM_SHARED_SECRET", "test-only-value")


def _backend(
    handler: Callable[[httpx.Request], Any],
    endpoint: ModelContractEndpoint = _FAKE_ENDPOINT,
) -> VllmInferenceBackend:
    """Backend whose inference effect sends through a mock transport."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return VllmInferenceBackend(endpoints=_make_registry(endpoint), http_client=client)


def _success_response(content: str = "world") -> httpx.Response:
    """Create a mock httpx.Response with a valid chat completion body."""
    response = httpx.Response(
        status_code=200,
        json={
            "choices": [
                {
                    "message": {"content": content},
                    "index": 0,
                    "finish_reason": "stop",
                }
            ]
        },
    )
    return response


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1/chat/completions",
        "http://127.0.0.1:8000/v4/chat/completions",
    ],
)
async def test_infer_posts_to_the_contract_url_verbatim(url: str) -> None:
    """The contract's complete URL is used as-is (OMN-17103)."""
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return _success_response("Hello from LLM")

    endpoint = ModelContractEndpoint(
        backend_id="local-coder", url=url, model_name="test-model"
    )
    result = await _backend(_handler, endpoint).infer(_make_request())

    assert result.status == SkillResultStatus.SUCCESS
    assert result.output == "Hello from LLM"
    assert seen == [url]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ReadTimeout("read timed out"), "TIMEOUT"),
        (httpx.ConnectError("refused"), "BACKEND_UNAVAILABLE"),
        (httpx.Response(503, json={"error": "overloaded"}), "BACKEND_UNAVAILABLE"),
        (httpx.Response(200, json={"id": "abc"}), "BACKEND_UNAVAILABLE"),
    ],
)
async def test_failures_answer_a_failed_result(
    failure: Exception | httpx.Response, expected: str
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if isinstance(failure, Exception):
            raise failure
        return failure

    result = await _backend(_handler).infer(_make_request())

    assert result.status == SkillResultStatus.FAILED
    assert (result.error or "").startswith(expected)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_semaphore_blocks_beyond_max_concurrent() -> None:
    """Semaphore limits concurrency to MAX_CONCURRENT (4 default)."""
    call_count = 0
    max_concurrent = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count, max_concurrent
        call_count += 1
        max_concurrent = max(max_concurrent, call_count)
        # Simulate work
        await asyncio.sleep(0.05)
        call_count -= 1
        return _success_response("ok")

    backend = _backend(slow_handler)
    backend._semaphore = asyncio.Semaphore(4)

    # Launch 5 concurrent calls with cap=4
    requests = [_make_request(prompt=f"prompt-{i}") for i in range(5)]
    results = await asyncio.gather(*[backend.infer(r) for r in requests])

    # All should succeed
    for r in results:
        assert r.status == SkillResultStatus.SUCCESS

    # At most 4 should have been in flight simultaneously
    assert max_concurrent <= 4


@pytest.mark.unit
@pytest.mark.asyncio
async def test_no_endpoint_returns_backend_unavailable() -> None:
    """When the contract resolves no endpoint for the purpose, return BACKEND_UNAVAILABLE."""
    registry = _make_registry(endpoint=None)
    backend = VllmInferenceBackend(endpoints=registry)

    request = _make_request()
    result = await backend.infer(request)

    assert result.status == SkillResultStatus.FAILED
    assert "BACKEND_UNAVAILABLE" in (result.error or "")

# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""vLLM inference backend for NodeLocalLlmInferenceEffect.

Implements ProtocolLocalLlmInference by calling an OpenAI-compatible
chat-completions endpoint (vLLM, TGI, or any compatible server) through the
shared inference effect. The endpoint
is resolved from the canonical bifrost routing contract
(:class:`~omniclaude.handlers.handler_contract_endpoint_resolver.HandlerContractEndpointResolver`); the
contract's complete URL is used verbatim.

Concurrency is bounded by an asyncio.Semaphore (env: OMNICLAUDE_VLLM_MAX_CONCURRENT).

Reference pattern: node_agent_routing_compute/handler_routing_llm.py:393-446.

Ticket: OMN-2799, OMN-5722
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any  # any-ok: external API boundary

from omnibase_infra.errors import (
    InfraConnectionError,
    InfraTimeoutError,
    InfraUnavailableError,
    RuntimeHostError,
)

from omniclaude.enums.enum_contract_capability import EnumContractCapability
from omniclaude.handlers.delegated_model_call import delegated_chat
from omniclaude.handlers.handler_contract_endpoint_resolver import (
    HandlerContractEndpointResolver,
)
from omniclaude.models.model_contract_endpoint import (
    OPENAI_CHAT_COMPLETIONS_SUFFIX,
)
from omniclaude.models.model_lib_timeouts import lib_timeouts
from omniclaude.nodes.node_local_llm_inference_effect.models import (
    ModelLocalLlmInferenceRequest,
)
from omniclaude.shared.models.model_skill_result import (
    ModelSkillResult,
    SkillResultStatus,
)

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)

# Mapping from model_purpose literals to the routing-contract capability that
# serves them. A purpose the contract declares no local capability for maps to
# None and answers BACKEND_UNAVAILABLE; a key absent here is an unknown purpose.
_MAP_PURPOSE: dict[str, EnumContractCapability | None] = {
    "CODE_ANALYSIS": EnumContractCapability.CODE_GENERATION,
    "REASONING": EnumContractCapability.REASONING,
    "ROUTING": EnumContractCapability.CLASSIFICATION,
    "GENERAL": EnumContractCapability.DOCUMENTATION,
    "EMBEDDING": EnumContractCapability.EMBEDDING,
    "VISION": None,
    "FUNCTION_CALLING": None,
}

# Type alias for untyped dicts at the OpenAI API boundary.
_JsonDict = dict[str, Any]  # ONEX_EXCLUDE: dict_str_any - external/untyped API boundary


@dataclass
class ChatCompletionResult:
    """Result of a chat completion call with optional tool calls.

    Mirrors the structure needed by the agentic loop (OMN-5722).
    """

    content: str | None = None
    tool_calls: list[_JsonDict] = field(default_factory=list)
    error: str | None = None


def _error_code(exc: Exception) -> str:
    """Map an inference failure to the error string this backend answers with."""
    if isinstance(exc, TimeoutError | InfraTimeoutError):
        return "TIMEOUT"
    if isinstance(exc, InfraConnectionError | InfraUnavailableError):
        return "BACKEND_UNAVAILABLE"
    return f"INFERENCE_ERROR: {type(exc).__name__}"


class VllmInferenceBackend:
    """vLLM/OpenAI-compatible inference backend.

    Both calls go through the shared inference effect
    (:func:`~omniclaude.handlers.delegated_model_call.delegated_chat`), which
    owns the transport, the endpoint allowlist and request signing.

    Satisfies ``ProtocolLocalLlmInference`` (runtime-checkable).

    Attributes:
        handler_key: Backend identifier for handler routing (``"vllm"``).
    """

    handler_key: str = "vllm"

    # --- Synchronous chat_completion for agentic loop (OMN-5722) ---

    def chat_completion_sync(
        self,
        messages: list[_JsonDict],
        endpoint_url: str,
        model: str | None = None,
        tools: list[_JsonDict] | None = None,
        tool_choice: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        chat_completions_path: str = OPENAI_CHAT_COMPLETIONS_SUFFIX,
    ) -> ChatCompletionResult:
        """Synchronous chat completion with tool-calling support.

        Sends a full messages array (with optional tools) to a chat-completions
        endpoint and parses the response, including any ``tool_calls`` in the
        assistant message.

        This method is intentionally synchronous for use in the delegation daemon's
        background thread (the agentic loop runs in a threading context, not asyncio).

        Args:
            messages: OpenAI-format messages list.
            endpoint_url: Base URL of the LLM endpoint (e.g. ``http://host:8000/``).
            model: Model name override. Falls back to ``"default"`` if not provided.
            tools: Optional list of tool definitions (OpenAI function-calling format).
            tool_choice: Optional tool choice directive (``"auto"``, ``"none"``, etc.).
            max_tokens: Optional max tokens for the response.
            temperature: Optional temperature for the response.
            chat_completions_path: Path appended to ``endpoint_url``. Defaults to
                the config-declared OpenAI-compatible path; pass the endpoint's
                ``chat_completions_path`` for providers that differ.

        Returns:
            ChatCompletionResult with content and/or tool_calls.
        """
        url = f"{endpoint_url.rstrip('/')}{chat_completions_path}"
        try:
            response = asyncio.run(
                delegated_chat(
                    endpoint_url=url,
                    model=model or "default",
                    messages=messages,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    timeout_seconds=lib_timeouts().vllm_chat_seconds,
                    http_client=self._http_client,
                )
            )
        except (RuntimeHostError, TimeoutError, ValueError) as exc:
            logger.warning("chat_completion failed for %s: %s", url, exc)
            return ChatCompletionResult(error=_error_code(exc))

        tool_calls = [call.model_dump() for call in response.tool_calls]
        if response.generated_text is None and not tool_calls:
            return ChatCompletionResult(error="MALFORMED_RESPONSE")
        return ChatCompletionResult(
            content=response.generated_text, tool_calls=tool_calls
        )

    _MAX_CONCURRENT: int = int(os.getenv("OMNICLAUDE_VLLM_MAX_CONCURRENT", "4"))

    def __init__(
        self,
        endpoints: HandlerContractEndpointResolver,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        """Initialize the vLLM inference backend.

        Args:
            endpoints: Resolver of local endpoints from the routing contract.
            http_client: Optional client the inference effect sends through,
                closed by :meth:`aclose`. Defaults to one opened per call.
        """
        self._endpoints = endpoints
        self._semaphore = asyncio.Semaphore(self._MAX_CONCURRENT)
        self._http_client = http_client

    async def infer(self, request: ModelLocalLlmInferenceRequest) -> ModelSkillResult:
        """Submit a prompt to the vLLM endpoint and return a ModelSkillResult.

        Resolves the endpoint from the routing contract using the request's
        model_purpose (defaults to ``"CODE_ANALYSIS"`` when not specified). The
        prompt is sent as a single user message to the contract's complete URL.

        Args:
            request: Inference request with prompt and optional parameters.

        Returns:
            ModelSkillResult with status SUCCESS and the LLM output, or
            status FAILED with an appropriate error string.
        """
        # Resolve purpose string to a contract capability.
        purpose_key = request.model_purpose or "CODE_ANALYSIS"
        if purpose_key not in _MAP_PURPOSE:
            return ModelSkillResult(
                skill_name=request.skill_name,
                status=SkillResultStatus.FAILED,
                error=f"Unknown model_purpose: {purpose_key!r}",
                correlation_id=request.correlation_id,
            )

        capability = _MAP_PURPOSE[purpose_key]
        endpoint = self._endpoints.resolve(capability) if capability else None
        if endpoint is None:
            logger.warning(
                "No endpoint configured for purpose=%s",
                purpose_key,
            )
            return ModelSkillResult(
                skill_name=request.skill_name,
                status=SkillResultStatus.FAILED,
                error=f"BACKEND_UNAVAILABLE: no endpoint for purpose={purpose_key}",
                correlation_id=request.correlation_id,
            )

        async with self._semaphore:
            try:
                response = await delegated_chat(
                    endpoint_url=endpoint.url,
                    model=request.model or endpoint.model_name,
                    prompt=request.prompt,
                    max_tokens=request.max_tokens,
                    temperature=request.temperature,
                    timeout_seconds=lib_timeouts().vllm_chat_seconds,
                    http_client=self._http_client,
                )
            except (RuntimeHostError, TimeoutError, ValueError) as exc:
                logger.warning("vLLM inference failed: %s", exc)
                return ModelSkillResult(
                    skill_name=request.skill_name,
                    status=SkillResultStatus.FAILED,
                    error=_error_code(exc),
                    correlation_id=request.correlation_id,
                )

        content = response.generated_text
        if content is None:
            return ModelSkillResult(
                skill_name=request.skill_name,
                status=SkillResultStatus.FAILED,
                error="BACKEND_UNAVAILABLE: malformed response (no text)",
                correlation_id=request.correlation_id,
            )

        return ModelSkillResult(
            skill_name=request.skill_name,
            status=SkillResultStatus.SUCCESS,
            output=content,
            correlation_id=request.correlation_id,
        )

    async def aclose(self) -> None:
        """Close the supplied client; a call closes any client it opened itself."""
        if self._http_client is not None:
            await self._http_client.aclose()


__all__ = ["ChatCompletionResult", "VllmInferenceBackend"]

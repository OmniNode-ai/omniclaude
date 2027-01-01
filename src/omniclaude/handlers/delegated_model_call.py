# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Model calls through the shared inference and embedding effect handlers (OMN-28883).

Nothing here posts to a model itself: each call goes to the ``omnibase_infra``
effect node that owns the transport, so the endpoint allowlist, request signing,
retries and typed errors apply to every caller. The caller keeps its own choice
of endpoint and model.

Failures raise; each caller keeps its own fallback.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx
    from omnibase_core.types import JsonType
    from omnibase_infra.nodes.node_llm_inference_effect.models.model_llm_inference_response import (
        ModelLlmInferenceResponse,
    )


async def delegated_chat(
    *,
    endpoint_url: str,
    model: str,
    timeout_seconds: float,
    prompt: str | None = None,
    messages: list[dict[str, JsonType]] | None = None,
    tools: list[dict[str, JsonType]] | None = None,
    tool_choice: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    system_prompt: str | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    top_p: float | None = None,
    api_key: str | None = None,
    extra_body: dict[str, JsonType] | None = None,
) -> ModelLlmInferenceResponse:
    """Send one chat completion to *endpoint_url*, used verbatim, with no retry.

    Pass either *prompt* (one user message) or a full *messages* list. *tools*
    and *tool_choice* take the OpenAI function-calling shape. *http_client* is
    the caller's own client, which it also closes.
    """
    if (prompt is None) == (messages is None):
        raise ValueError("pass exactly one of prompt or messages")

    from omnibase_infra.enums.enum_llm_operation_type import EnumLlmOperationType
    from omnibase_infra.mixins.mixin_llm_http_transport import MixinLlmHttpTransport
    from omnibase_infra.models.llm.model_llm_tool_choice import ModelLlmToolChoice
    from omnibase_infra.models.llm.model_llm_tool_definition import (
        ModelLlmToolDefinition,
    )
    from omnibase_infra.nodes.node_llm_inference_effect.models.model_llm_inference_request import (
        ModelLlmInferenceRequest,
    )
    from pydantic import SecretStr

    from omniclaude.handlers.container import container_delegation

    # The request model refuses a budget below its own floor; the caller's
    # shorter budget still ends the wait below.
    floor = next(
        bound.ge
        for bound in ModelLlmInferenceRequest.model_fields["timeout_seconds"].metadata
        if hasattr(bound, "ge")
    )
    request_timeout = max(timeout_seconds, floor)

    class _Transport(MixinLlmHttpTransport):
        def __init__(self) -> None:
            self._init_llm_http_transport(
                target_name="omniclaude-delegated-chat",
                max_timeout_seconds=request_timeout,
                http_client=http_client,
            )

    transport = _Transport()
    handler = container_delegation.build_llm_openai_compatible(transport=transport)
    request = ModelLlmInferenceRequest(
        base_url=endpoint_url,
        endpoint_url=endpoint_url,
        operation_type=EnumLlmOperationType.CHAT_COMPLETION,
        model=model,
        messages=(
            tuple(messages)
            if messages is not None
            else ({"role": "user", "content": prompt},)
        ),
        tools=tuple(ModelLlmToolDefinition.model_validate(t) for t in tools or ()),
        tool_choice=(
            ModelLlmToolChoice.model_validate({"mode": tool_choice})
            if tool_choice is not None
            else None
        ),
        system_prompt=system_prompt,
        max_tokens=max_tokens,
        temperature=temperature,
        top_p=top_p,
        api_key=SecretStr(api_key) if api_key else None,
        extra_body=extra_body or {},
        timeout_seconds=request_timeout,
        max_retries=0,
    )
    try:
        return await asyncio.wait_for(handler.handle(request), timeout_seconds)
    finally:
        await transport._close_http_client()


async def delegated_embedding(
    *, base_url: str, text: str, timeout_seconds: float, model: str = "default"
) -> list[float]:
    """Return the embedding of *text* from the server at *base_url*."""
    from omnibase_infra.nodes.node_llm_embedding_effect import (
        HandlerEmbeddingOpenaiCompatible,
        ModelLlmEmbeddingRequest,
    )

    handler = HandlerEmbeddingOpenaiCompatible(target_name="omniclaude-embedding")
    request = ModelLlmEmbeddingRequest(
        base_url=base_url,
        model=model,
        texts=(text,),
        timeout_seconds=timeout_seconds,
        max_retries=0,
    )
    try:
        response = await asyncio.wait_for(handler.execute(request), timeout_seconds)
    finally:
        await handler._close_http_client()
    return list(response.embeddings[0].vector)


__all__ = ["delegated_chat", "delegated_embedding"]

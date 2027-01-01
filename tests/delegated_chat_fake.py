# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A ``delegated_chat`` double that answers from a mocked HTTP client (OMN-28883).

A test sets its mocked client's ``reply`` and reads the URL and body off it;
the double reads the reply the way the inference effect does.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
from omnibase_infra.errors import RuntimeHostError


def chat_over(client: Any) -> Any:
    """Return an async ``delegated_chat`` replacement that posts through *client*."""

    async def _chat(**kwargs: Any) -> SimpleNamespace:
        body = {
            "model": kwargs["model"],
            "messages": [{"role": "user", "content": kwargs["prompt"]}],
            "temperature": kwargs.get("temperature"),
            "max_tokens": kwargs.get("max_tokens"),
            **(kwargs.get("extra_body") or {}),
        }
        try:
            response = await client.reply(kwargs["endpoint_url"], json=body)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            # The effect raises its own typed errors, never the transport's.
            raise RuntimeHostError(f"{type(exc).__name__}: {exc}") from exc
        data = response.json()
        usage = data.get("usage", {})
        # The effect answers a reply with no usable choice with no text.
        try:
            text = data["choices"][0]["message"]["content"]
        except (LookupError, TypeError):
            text = None
        return SimpleNamespace(
            generated_text=text,
            usage=SimpleNamespace(
                tokens_input=int(usage.get("prompt_tokens", 0)),
                tokens_output=int(usage.get("completion_tokens", 0)),
            ),
        )

    return _chat


def replay_client(replay: Any) -> httpx.AsyncClient:
    """A client for the inference effect that answers from a recorded replay."""

    def _handle(request: httpx.Request) -> httpx.Response:
        recorded = replay.post(str(request.url), json=json.loads(request.content))
        return httpx.Response(recorded.status_code, json=recorded.json())

    return httpx.AsyncClient(transport=httpx.MockTransport(_handle))

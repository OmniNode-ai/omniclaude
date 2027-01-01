# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The moved calls go through the effect handlers, and stay moved (OMN-28883)."""

from __future__ import annotations

import ast
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from omniclaude.handlers.delegated_model_call import delegated_chat, delegated_embedding

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
MOVED = (
    "src/omniclaude/handlers/delegated_model_call.py",
    "src/omniclaude/hooks/lib/code_context_resolver.py",
    "src/omniclaude/lib/utils/consensus/quorum.py",
    "src/omniclaude/nodes/node_agent_routing_compute/handler_routing_llm.py",
    "src/omniclaude/nodes/node_local_llm_inference_effect/backends/backend_vllm.py",
    "plugins/onex/skills/_lib/decision_store/semantic_check.py",
)


class _Server(BaseHTTPRequestHandler):
    posts: list[tuple[str, dict[str, Any], str | None]] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.posts.append((self.path, body, self.headers.get("Authorization")))
        if self.path.endswith("/embeddings"):
            reply: dict[str, Any] = {"data": [{"index": 0, "embedding": [0.5, 0.25]}]}
        else:
            reply = {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            }
        data = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        return None


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("LLM_ENDPOINT_CIDR_ALLOWLIST", "127.0.0.0/8")
    monkeypatch.setenv("LOCAL_LLM_SHARED_SECRET", "test-only-value")
    _Server.posts = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.asyncio
async def test_chat_posts_to_the_given_url_with_the_callers_choices(
    server: str,
) -> None:
    response = await delegated_chat(
        endpoint_url=f"{server}/x/chat/completions",
        model="m1",
        prompt="p",
        system_prompt="s",
        max_tokens=7,
        temperature=0.1,
        api_key="k",
        extra_body={"chat_template_kwargs": {"enable_thinking": False}},
        timeout_seconds=5.0,
    )
    assert response.generated_text == "ok"
    assert (response.usage.tokens_input, response.usage.tokens_output) == (3, 1)
    ((path, body, auth),) = _Server.posts
    assert path == "/x/chat/completions"
    assert body["model"] == "m1"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["max_tokens"] == 7
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert auth == "Bearer k"


@pytest.mark.asyncio
async def test_embedding_returns_the_vector(server: str) -> None:
    assert await delegated_embedding(
        base_url=server, text="t", timeout_seconds=5.0
    ) == [0.5, 0.25]
    assert _Server.posts[0][0] == "/v1/embeddings"


def test_the_headless_launcher_stays_removed() -> None:
    assert not (REPO / "plugins/onex/skills/epic_team/run.sh").exists()


@pytest.mark.parametrize("relative", MOVED)
def test_a_moved_call_is_not_put_back_as_a_direct_post(relative: str) -> None:
    tree = ast.parse((REPO / relative).read_text(encoding="utf-8"))
    posts = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "post"
    ]
    assert posts == []

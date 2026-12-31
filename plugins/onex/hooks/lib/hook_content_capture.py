#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Full-content hook capture: journal the complete prompt, tool call and reply.

OMN-19551, the hook half of OMN-19550. Operator ruling 2026-09-25 (ledger
RULING row 2026-09-25T11:23:30Z): full content is captured through hooks, not
an API proxy, local-first. OMN-19513 (operator RULING 2026-10-15T04:24:42Z):
the content is captured raw, with no redaction and no hashing. Changed for keys
and passwords only by the operator's yes of 2026-12-31 (group DM): those are masked.

What this does, per hook call
-----------------------------
* ``--kind prompt`` (UserPromptSubmit): the prompt text.
* ``--kind tool`` (PostToolUse): two items, the tool input and the tool
  result, each keyed by ``tool_use_id``.
* ``--kind tool_failure`` (PostToolUseFailure, OMN-18946): the same two items
  for a failed call, the tool result being the harness's ``error`` text
  (``content_kind`` ``tool_error``). PostToolUse never fires for such a call.
* ``--kind stop`` (Stop): the assistant reply of the turn that just ended,
  read from the harness's own ``last_assistant_message`` when it sends one,
  else from ``transcript_path``. Also, from the same transcript, every prompt
  the OPERATOR typed that this session has not yet recorded, one
  ``operator_prompt`` item each (OMN-20905, below).
* ``--kind agent_prompt`` (SubagentStop): the first prompt of the agent's own
  transcript, with its agent id, once per agent.
* ``--kind checkpoint`` (OMN-18531, plan task TA.20a): the session checkpoint
  JSON ``omni.session-checkpoint/1`` as one ``checkpoint`` item. ``main`` hands
  the piped text over untouched, so it hashes to the file's own sha256.
* ``--kind compact`` (OMN-21122, plan task TA.20b): at PostCompact, the newest
  ``compact_boundary`` record of ``transcript_path`` and every record after it,
  as one ``compact`` item, read by ``node_compact_package_read_effect``.

Operator prompts (OMN-20905)
----------------------------
Operator ruling, RULING row 2026-10-10T22:40:43Z: decisions and asks are
extracted from the bus, so the bus must say which prompts the operator typed.
UserPromptSubmit cannot (measured on Claude Code 2.1.295); at Stop the
transcript entries can. A user entry is the operator's when its
``origin.kind`` is ``human`` and it is neither meta nor a sidechain. Each is
journalled once per session; a first Stop looks back at most
``OPERATOR_LOOKBACK_SECONDS``. A message typed while a turn was running never
fires UserPromptSubmit and is recorded here too.

Each item is captured in full, its keys and passwords masked before it is split
(OMN-19551), and split only by the content topic's size bound
(``content_policy`` in the capture contract: the broker's message cap); every
chunk is journalled as one ``content.captured`` record. Nothing else is scrubbed,
hashed in place or swapped for a secret-store reference.

It runs AFTER the bus mirror's own metadata append, in the same backgrounded
subshell, so a content record reads the turn that append just stamped: the
same turn the metadata record carries.

The three refusals, each fail-closed
------------------------------------
Capture journals nothing, and says so in the hook log, when:

1. The operator opted out: ``OMNICLAUDE_CONTENT_CAPTURE`` is ``0``, ``off``,
   ``false`` or ``no``.
2. The local drainer's status does not list the event type, or lists none: a
   record it cannot resolve holds the journal head until it is dead-lettered
   (the OMN-19074 outage shape).
3. The contract resolver (topic and size bound), or the item-identity handler
   of ``node_capture_item_identity_effect`` (OMN-18531, TA.21), cannot be loaded.

Why both are loaded by file path
--------------------------------
``import omniclaude.hooks.capture_redaction`` runs the package ``__init__``:
22 s cold on every tool call (measured 2026-09-25, the OMN-17224 cost). Both
files loaded by path need no more than the standard library and PyYAML.

Fail-open like every hook on this path: always exits 0, never writes stdout.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import hook_emit_append as appender  # noqa: E402
import hook_emit_health as health  # noqa: E402
import hook_emit_journal as journal  # noqa: E402
from secret_redactor import mask_secret_values  # noqa: E402

#: The semantic event type journalled for one content item or chunk. The
#: emit registry routes it; the topic is read from the contract, never here.
CONTENT_EVENT_TYPE = "content.captured"

#: Payload fields masked whole before the cut (``content``) and before the seal
#: (``payload_encryption``): the appender leaves them as they are (OMN-19551).
MASKED_FIELDS = frozenset({"content", "payload_encryption"})

#: Opt-out switch. Unset means capture (the ruling); these values turn it off.
OPT_OUT_ENV = "OMNICLAUDE_CONTENT_CAPTURE"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})

#: Tail window read from a transcript to find the last turn. A turn's reply
#: sits at the end of the file; reading a multi-hundred-megabyte transcript
#: whole on every Stop would be the cost this hook must never add.
TRANSCRIPT_TAIL_BYTES = 8 * 1024 * 1024

#: The Stop hook can fire before the harness has flushed the reply to the
#: transcript. Poll briefly; this process is already backgrounded.
TRANSCRIPT_POLL_ATTEMPTS = 6
TRANSCRIPT_POLL_SECONDS = 0.5

#: The content kind of a prompt the operator typed, resolved at Stop.
OPERATOR_PROMPT_KIND = "operator_prompt"

#: The first Stop of a session records operator prompts this recent only.
OPERATOR_LOOKBACK_SECONDS = 3600

#: Transcript entry ids kept in a session's operator marker.
OPERATOR_MARKER_KEEP = 512

#: ``src/omniclaude`` of the checkout this hook runs from, when it runs from one.
SOURCE_ROOT = Path(__file__).resolve().parents[4] / "src" / "omniclaude"

_RESOLVER_MODULE_NAME = "omniclaude_capture_redaction_by_path"
_ITEM_IDENTITY_MODULE_NAME = "omnimarket_capture_item_identity_by_path"

_REPLY_MARKER_SUFFIX = ".reply"
_OPERATOR_MARKER_SUFFIX = ".operator"


def _log(message: str) -> None:
    print(f"hook_content_capture: {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------


def capture_enabled_by_operator() -> bool:
    return os.environ.get(OPT_OUT_ENV, "").strip().lower() not in _OFF_VALUES


def drainer_can_publish(status_path: Path) -> bool:
    """True only when the drainer's status names this event type as publishable."""
    types = getattr(health.read_status(status_path), "publishable_event_types", None)
    return types is not None and CONTENT_EVENT_TYPE in types


def status_path_for(journal_dir: Path) -> Path:
    """The drainer status beside a journal, resolved the way the drainer does."""
    if journal_dir == health.default_journal_dir():
        return health.default_status_path()
    return journal_dir.parent / health.STATUS_FILENAME


def package_files(package: str, *parts: str) -> list[Path]:
    # find_spec on a TOP-LEVEL name locates the package without executing it.
    spec = importlib.util.find_spec(package)
    locations = spec.submodule_search_locations if spec is not None else None
    return [Path(location).joinpath(*parts) for location in locations or ()]


def _resolver_candidates() -> list[Path]:
    parts = ("hooks", "capture_redaction.py")
    return [SOURCE_ROOT.joinpath(*parts), *package_files("omniclaude", *parts)]


def load_by_path(name: str, candidates: list[Path]) -> ModuleType | None:
    """Load the first candidate file that loads as module ``name``, or ``None``."""
    loaded = sys.modules.get(name)
    if loaded is not None:
        return loaded
    for candidate in candidates:
        spec = importlib.util.spec_from_file_location(name, candidate)
        if not candidate.is_file() or spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        # Registered before exec: dataclasses and pydantic resolve their module
        # (and postponed annotations) through its entry in sys.modules.
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:  # noqa: BLE001 -- try the next candidate
            sys.modules.pop(name, None)
            _log(f"{name} at {candidate} did not load: {type(exc).__name__}")
            continue
        return module
    return None


def load_resolver() -> ModuleType | None:
    return load_by_path(_RESOLVER_MODULE_NAME, _resolver_candidates())


def load_node_handler(name: str, node: str, handler: str) -> ModuleType | None:
    """The stdlib-only handler module of an omnimarket node, loaded by file path."""
    parts = ("nodes", node, "handlers", handler)
    return load_by_path(name, package_files("omnimarket", *parts))


def load_item_identity() -> ModuleType | None:
    """The stdlib-only handler of node_capture_item_identity_effect (TA.21)."""
    return load_node_handler(
        _ITEM_IDENTITY_MODULE_NAME,
        "node_capture_item_identity_effect",
        "handler_item_identity.py",
    )


def content_topic(resolver: ModuleType) -> str:
    """The one governed topic that declares a content size policy."""
    contract = resolver.load_contract()
    topics = [t for t, p in contract.topics.items() if p.content_policy is not None]
    if len(topics) != 1:
        raise ValueError(
            f"expected exactly one content topic in the redaction contract, got {topics}"
        )
    return str(topics[0])


# ---------------------------------------------------------------------------
# turning hook input into content items
# ---------------------------------------------------------------------------


def _as_text(value: Any) -> str:
    """Full content as text: a string as itself, anything else as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _matcher_key(tool_name: str, tool_input: Any) -> Any:
    """What the contract's output classes match on for this tool.

    The command for Bash; the path for a file-reading tool. The output classes
    decide whether the RESULT is hashed from this, so it travels on both the
    input record and the result record.
    """
    if not isinstance(tool_input, dict):
        return None
    if tool_name == "Bash":
        return tool_input.get("command")
    for key in ("file_path", "path", "notebook_path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def items_for_prompt(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    prompt = hook_input.get("prompt")
    if not isinstance(prompt, str):
        return []
    return [{"content_kind": "prompt", "content": prompt}]


def items_for_agent_prompt(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    agent_id = hook_input.get("agent_id")
    text = appender.lane_attribution.read_agent_first_message(
        hook_input.get("transcript_path"),
        hook_input.get("session_id"),
        agent_id,
        agent_transcript_path=hook_input.get("agent_transcript_path"),
    )
    if not agent_id or not text:
        return []
    return [{"content_kind": "agent_prompt", "content": text, "agent_id": agent_id}]


def items_for_checkpoint(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    """The written session checkpoint, verbatim (OMN-18531, TA.20a)."""
    checkpoint = hook_input.get("checkpoint")
    if not isinstance(checkpoint, str) or not checkpoint:
        return []
    return [{"content_kind": "checkpoint", "content": checkpoint}]


_COMPACT = ("node_compact_package_read_effect", "handler_compact_package_read.py")


def items_for_compact(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    # The node's read (TA.20b); an omnimarket without the node fails loud (OMN-21122).
    reader = load_node_handler("omnimarket_compact_read", *_COMPACT)
    if reader is None:
        raise ModuleNotFoundError(f"{_COMPACT[0]} is not in the installed omnimarket")
    return reader.compact_items(hook_input)


def items_for_tool(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    tool_name = hook_input.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        return []
    tool_use_id = hook_input.get("tool_use_id")
    tool_input = hook_input.get("tool_input")
    base: dict[str, Any] = {"tool_name": tool_name}
    if isinstance(tool_use_id, str) and tool_use_id:
        base["tool_use_id"] = tool_use_id
    key = _matcher_key(tool_name, tool_input)
    if key is not None:
        base["command"] = key
    items = [{**base, "content_kind": "tool_input", "content": _as_text(tool_input)}]
    if "tool_response" in hook_input:
        items.append(
            {
                **base,
                "content_kind": "tool_response",
                "content": _as_text(hook_input.get("tool_response")),
            }
        )
    return items


def items_for_tool_failure(hook_input: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool input and the harness's error text for a failed call (OMN-18946).

    Same ``tool_use_id`` and matcher ``command`` as a completed call, so the
    contract's output classes hash a failed ``cat .env`` as they hash a
    completed one, and the pair joins on ``tool_use_id``.
    """
    items = [
        item
        for item in items_for_tool({**hook_input, "tool_response": None})
        if item["content_kind"] == "tool_input"
    ]
    error = hook_input.get("error")
    if items and isinstance(error, str) and error:
        items.append({**items[0], "content_kind": "tool_error", "content": error})
    return items


def _is_prompt_entry(entry: dict[str, Any]) -> bool:
    """A user entry that is a real prompt, not a tool result or a meta line."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        kinds = {b.get("type") for b in content if isinstance(b, dict)}
        return "text" in kinds and "tool_result" not in kinds
    return False


def _assistant_text(entry: dict[str, Any]) -> list[str]:
    if entry.get("type") != "assistant" or entry.get("isSidechain"):
        return []
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content] if content.strip() else []
    if not isinstance(content, list):
        return []
    return [
        str(block.get("text"))
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and block.get("text", "").strip()
    ]


def _tail_lines(transcript: Path, tail_bytes: int) -> list[str]:
    """The transcript's last ``tail_bytes`` as lines; ``[]`` when unreadable."""
    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as handle:
            if size > tail_bytes:
                handle.seek(size - tail_bytes)
                handle.readline()  # drop the partial first line
            return handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def last_turn_reply(
    transcript: Path, *, tail_bytes: int = TRANSCRIPT_TAIL_BYTES
) -> str:
    """The assistant text written after the last real prompt, oldest first.

    Reads only the tail of the file. Returns ``""`` when the last turn has no
    reply yet, including when the transcript is absent or unreadable.
    """
    lines = _tail_lines(transcript, tail_bytes)
    collected: list[str] = []
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if _is_prompt_entry(entry):
            break
        collected[:0] = _assistant_text(entry)
    return "\n\n".join(collected)


def items_for_stop(
    hook_input: dict[str, Any],
    *,
    attempts: int = TRANSCRIPT_POLL_ATTEMPTS,
    pause: float = TRANSCRIPT_POLL_SECONDS,
) -> list[dict[str, Any]]:
    direct = hook_input.get("last_assistant_message")
    if isinstance(direct, str) and direct.strip():
        return [{"content_kind": "assistant_reply", "content": direct}]
    raw_path = hook_input.get("transcript_path") or hook_input.get("transcriptPath")
    if not isinstance(raw_path, str) or not raw_path:
        return []
    transcript = Path(raw_path)
    for attempt in range(max(1, attempts)):
        reply = last_turn_reply(transcript)
        if reply:
            return [{"content_kind": "assistant_reply", "content": reply}]
        if attempt + 1 < attempts:
            time.sleep(pause)
    return []


def _reply_already_captured(turn_dir: Path, session_id: str, digest: str) -> bool:
    """Stop can fire more than once for one reply; record each reply once."""
    safe = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    marker = turn_dir / f"{safe}{_REPLY_MARKER_SUFFIX}"
    with contextlib.suppress(OSError):
        if marker.read_text(encoding="utf-8").strip() == digest:
            return True
    with contextlib.suppress(OSError):
        turn_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text(digest, encoding="utf-8")
    return False


def _prompt_text(entry: dict[str, Any]) -> str:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        str(block.get("text"))
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )


def is_operator_prompt_entry(entry: dict[str, Any]) -> bool:
    """A real prompt whose transcript origin is a human: the operator typed it."""
    if not _is_prompt_entry(entry):
        return False
    origin = entry.get("origin")
    return isinstance(origin, dict) and origin.get("kind") == "human"


def _said_at(entry: dict[str, Any]) -> datetime | None:
    stamp = entry.get("timestamp")
    if not isinstance(stamp, str):
        return None
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def _operator_marker(turn_dir: Path, session_id: str) -> Path:
    safe = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return turn_dir / f"{safe}{_OPERATOR_MARKER_SUFFIX}"


def _read_marker(marker: Path) -> list[str] | None:
    """Entry ids already recorded; ``None`` when this session has no marker yet."""
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    return [line.strip() for line in text.splitlines() if line.strip()]


def operator_prompt_items(
    transcript: Path,
    *,
    turn_dir: Path,
    session_id: str,
    now: datetime,
    tail_bytes: int = TRANSCRIPT_TAIL_BYTES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Operator prompts not yet recorded for this session, and their entry ids.

    The ids are written to the marker by :func:`record_operator_marker` only
    after the items are journalled, so a failed append records them again on
    the next Stop rather than losing them.
    """
    seen = _read_marker(_operator_marker(turn_dir, session_id))
    floor = now - timedelta(seconds=OPERATOR_LOOKBACK_SECONDS) if seen is None else None
    known = set(seen or ())
    items: list[dict[str, Any]] = []
    ids: list[str] = []
    for raw in _tail_lines(transcript, tail_bytes):
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or not is_operator_prompt_entry(entry):
            continue
        entry_id = entry.get("uuid")
        if not isinstance(entry_id, str) or not entry_id or entry_id in known:
            continue
        said_at = _said_at(entry)
        if floor is not None and (said_at is None or said_at < floor):
            continue
        text = _prompt_text(entry)
        if not text.strip():
            continue
        item: dict[str, Any] = {"content_kind": OPERATOR_PROMPT_KIND, "content": text}
        prompt_id = entry.get("promptId")
        if isinstance(prompt_id, str) and prompt_id:
            item["prompt_id"] = prompt_id
        if said_at is not None:
            item["said_at"] = said_at.astimezone(UTC).isoformat()
        items.append(item)
        ids.append(entry_id)
        known.add(entry_id)
    return items, ids


def record_operator_marker(turn_dir: Path, session_id: str, ids: list[str]) -> None:
    """Remember recorded entry ids (the newest ``OPERATOR_MARKER_KEEP``)."""
    marker = _operator_marker(turn_dir, session_id)
    kept = [*(_read_marker(marker) or []), *ids][-OPERATOR_MARKER_KEEP:]
    try:
        turn_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text("\n".join(kept) + "\n", encoding="utf-8")
    except OSError as exc:
        _log(f"operator marker not written ({exc}); the prompts may be recorded again")


# ---------------------------------------------------------------------------
# the secret store (OMN-20926)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# payload encryption (OMN-19513)
# ---------------------------------------------------------------------------

#: The capture contract; its ``payload_encryption`` block is the setting.
CAPTURE_CONTRACT_YAML = SOURCE_ROOT.joinpath(
    "hooks", "contracts", "contract_hook_claude_capture.yaml"
)
_ENCRYPTION_HANDLER = "omniclaude.handlers.handler_hook_payload_encryption"

#: ``(payload class, payload) -> sealed payload``.
Sealer = Callable[[str, dict[str, Any]], dict[str, Any]]


class PayloadSealRefusedError(RuntimeError):
    """Encryption policy cannot be read or satisfied. Nothing is journalled."""


def payload_encryption_setting(
    contract_path: Path | None = None,
) -> tuple[bool, str | None]:
    """The explicit setting; an invalid policy refuses plaintext capture."""
    # The stdlib-only setting model loads by file so a disabled setting imports neither
    # the package's model initializers nor cryptography.
    setting_file = ("models", "model_hook_payload_encryption_setting.py")
    model = load_by_path(
        "capture_encryption_setting",
        [path.parents[1].joinpath(*setting_file) for path in _resolver_candidates()],
    )
    if model is None:
        raise PayloadSealRefusedError("the encryption setting model is unavailable")
    contract = contract_path or CAPTURE_CONTRACT_YAML
    if not contract.is_file():  # a plugin cache copy has no src tree (OMN-17427)
        found = package_files("omniclaude", "hooks", "contracts", contract.name)
        contract = next((p for p in found if p.is_file()), contract)
    try:
        setting = model.ModelHookPayloadEncryptionSetting.from_contract(
            contract.read_text(encoding="utf-8")
        )
        return setting.enabled, setting.key_secret_ref
    except (OSError, UnicodeError, ValueError) as exc:
        raise PayloadSealRefusedError(
            "the encryption setting could not be read or is invalid"
        ) from exc


def payload_sealer(
    *,
    key_reader: Callable[[str], str | None] | None = None,
    contract_path: Path | None = None,
) -> Sealer | None:
    """``None`` only when explicitly off; else a sealer holding the resolved key."""
    # The encryption handler is imported only here, so a capture with the setting off never
    # pays for ``omniclaude``. Raises :class:`PayloadSealRefusedError` when the setting is
    # invalid, or encryption is on and the handler, secret store or key is not usable: the
    # caller journals nothing.
    enabled, key_ref = payload_encryption_setting(contract_path)
    if not enabled:
        return None
    try:
        enc = importlib.import_module(_ENCRYPTION_HANDLER)
    except ImportError as exc:
        raise PayloadSealRefusedError(
            f"the encryption handler did not import ({type(exc).__name__})"
        ) from exc
    handler = enc.HandlerHookPayloadEncryption(key_ref=key_ref, key_reader=key_reader)
    operation = enc.EnumHookPayloadEncryptionOperation
    outcome = enc.EnumHookPayloadEncryptionOutcome

    def run(op: Any, payload_class: str, payload: dict[str, Any]) -> Any:
        return handler.handle(
            enc.ModelHookPayloadEncryptionRequest(
                operation=op,
                payload_class=enc.EnumHookPayloadClass(payload_class),
                payload=payload,
            )
        )

    checked = run(operation.CHECK, "hook.event", {})
    if checked.outcome is outcome.REFUSED:
        raise PayloadSealRefusedError(checked.reason)

    def seal(payload_class: str, payload: dict[str, Any]) -> dict[str, Any]:
        result = run(operation.SEAL, payload_class, payload)
        if result.outcome is outcome.REFUSED:
            raise PayloadSealRefusedError(result.reason)
        sealed: dict[str, Any] = result.payload
        return sealed

    return seal


# ---------------------------------------------------------------------------
# entrypoint
# ---------------------------------------------------------------------------

_ITEMS = {
    "prompt": items_for_prompt,
    "agent_prompt": items_for_agent_prompt,
    "tool": items_for_tool,
    "tool_failure": items_for_tool_failure,
    "stop": items_for_stop,
    "checkpoint": items_for_checkpoint,
    "compact": items_for_compact,
}
#: Kinds absent here are their own hook source (stop, checkpoint, compact).
_SRC = {
    "prompt": "user_prompt_submit",
    "agent_prompt": "subagent_stop",
    "tool": "post_tool_use",
    "tool_failure": "post_tool_use_failure",
}


def raw_chunks(
    resolver: ModuleType, record: dict[str, Any], *, topic: str
) -> list[dict[str, Any]]:
    """Mask one content item, then split it into records.

    OMN-19513 (operator RULING 2026-10-15T04:24:42Z, changed for keys and
    passwords only by the operator's yes of 2026-12-31, group DM): the whole record is
    masked before the cut, so no key survives across a chunk border (OMN-19551).
    Nothing else is scrubbed, hashed in place or swapped for a secret-store
    reference. The split is the
    topic's size bound only (``content_policy``: the broker's message cap), and
    ``content_sha256`` is the content address of the published chunks, beside
    the raw text and never in place of it.
    """
    record = mask_secret_values(record)
    content = record.get("content")
    text = content if isinstance(content, str) else _as_text(content)
    plan = resolver.plan_content_chunks(text, topic)
    bound = resolver.load_contract().topics[topic].content_policy
    return [
        {
            **record,
            "content": chunk,
            "chunk_index": index,
            "chunk_count": len(plan.chunks),
            "content_sha256": plan.content_sha256,
            bound.original_field: plan.original_chars,
            bound.truncated_field: plan.truncated,
        }
        for index, chunk in enumerate(plan.chunks)
    ]


def capture(
    hook_input: dict[str, Any],
    *,
    kind: str,
    journal_dir: Path,
    correlation_id: str | None = None,
    cwd: str | None = None,
    actor: str | None = None,
    host_turn_id: str | None = None,
    agent_id: str | None = None,
    session_id: str | None = None,
    transcript_path: str | None = None,
    now: datetime | None = None,
    key_reader: Callable[[str], str | None] | None = None,
) -> int:
    """Journal every content record for one hook call. Returns how many.

    ``now`` anchors the operator-prompt lookback. ``key_reader`` is consulted
    only with payload encryption enabled; an unreadable key journals nothing.
    """
    if not capture_enabled_by_operator():
        return 0
    # Before transcript reads, chunking, sequence allocation or dedup markers.
    # append_event enforces the same policy for every other caller.
    if appender.developer_event_suppressed(CONTENT_EVENT_TYPE):
        return 0
    if not drainer_can_publish(status_path_for(journal_dir)):
        _log(
            f"skipped: the local drainer does not list {CONTENT_EVENT_TYPE} as "
            "publishable (update its omnimarket and restart it)"
        )
        return 0
    resolver, item_identity = load_resolver(), load_item_identity()
    if resolver is None or item_identity is None:
        missing = "capture-redaction resolver" if resolver is None else "item identity"
        _log(f"skipped: the {missing} could not be loaded")
        return 0
    topic = content_topic(resolver)

    session = session_id or hook_input.get("session_id") or hook_input.get("sessionId")
    if not isinstance(session, str) or not session:
        return 0
    try:
        sealer = payload_sealer(key_reader=key_reader)
    except PayloadSealRefusedError as exc:
        _log(
            f"skipped: payload encryption refused: {exc}; nothing crosses in the clear"
        )
        return 0
    items = _ITEMS[kind](hook_input)
    operator_ids: list[str] = []
    turn_dir = appender.hook_turn_id.turn_dir_for(journal_dir)
    if kind in ("stop", "agent_prompt") and items:  # one Stop can fire twice
        digest = hashlib.sha256(items[0]["content"].encode("utf-8")).hexdigest()
        once = session if kind == "stop" else f"{session}|{items[0]['agent_id']}"
        if _reply_already_captured(turn_dir, once, digest):
            items = []
    if kind == "stop":
        raw_transcript = (
            transcript_path
            or hook_input.get("transcript_path")
            or hook_input.get("transcriptPath")
        )
        if not agent_id and isinstance(raw_transcript, str) and raw_transcript:
            operator_items, operator_ids = operator_prompt_items(
                Path(raw_transcript),
                turn_dir=turn_dir,
                session_id=session,
                now=now or datetime.now(UTC),
            )
            items = [*items, *operator_items]

    chunks: list[dict[str, Any]] = []
    for item in items:
        record = {"session_id": session, "hook_source": _SRC.get(kind, kind), **item}
        chunks.extend(raw_chunks(resolver, record, topic=topic))
    # OMN-18531 (TA.21): one call stamps the content_record_id each record shares
    # with its lineage reference, and the content stream's sequence block.
    raw_agent = agent_id or hook_input.get("agent_id")
    stamped = item_identity.stamp_content_records(
        journal_dir,
        session_id=session,
        agent_id=raw_agent if isinstance(raw_agent, str) else None,
        hook_input=hook_input,
        records=chunks,
    )
    for chunk in stamped:
        if sealer is not None:
            chunk = sealer("content.captured", chunk)
        appender.append_event(
            # A literal, not CONTENT_EVENT_TYPE, on purpose (OMN-19913):
            # validate_hook_edge_lane.py resolves only literal classes at
            # an emit call, so the constant hid this class from the lane
            # contract and nothing derived from the contract knew it needed
            # a broker grant. tests pin the literal to the constant.
            event_type="content.captured",
            payload=chunk,
            correlation_id=correlation_id or session,
            cwd=cwd,
            actor=actor,
            host_turn_id=host_turn_id,
            agent_id=agent_id,
            transcript_path=transcript_path,
            session_id=session,
            journal_dir=str(journal_dir),
            masked_fields=MASKED_FIELDS,
        )
    if operator_ids:
        record_operator_marker(turn_dir, session, operator_ids)
    return len(stamped)


def _loads_or_none(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Journal full hook content (OMN-19551)."
    )
    parser.add_argument("--kind", required=True, choices=sorted(_ITEMS))
    options = "correlation-id cwd actor turn-id agent-id transcript-path session-id journal-dir"
    for option in options.split():
        parser.add_argument(f"--{option}", default=None)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 0
    try:
        raw = sys.stdin.read()
        if args.kind == "checkpoint":
            # The checkpoint file is the content: keep its bytes, and read the
            # session id off it only when the caller did not pass one.
            hook_input = {"checkpoint": raw}
            parsed = _loads_or_none(raw)
            if isinstance(parsed, dict):
                for key in ("session_id", "sessionId"):
                    if isinstance(parsed.get(key), str):
                        hook_input[key] = parsed[key]
        else:
            parsed = json.loads(raw) if raw.strip() else {}
            hook_input = parsed if isinstance(parsed, dict) else {}
        journal_dir = (
            Path(args.journal_dir)
            if args.journal_dir
            else journal.default_journal_dir()
        )
        count = capture(
            hook_input,
            kind=args.kind,
            journal_dir=journal_dir,
            correlation_id=args.correlation_id or None,
            cwd=args.cwd or None,
            actor=args.actor or None,
            host_turn_id=args.turn_id or None,
            agent_id=args.agent_id or None,
            session_id=args.session_id or None,
            transcript_path=args.transcript_path or None,
            now=datetime.now(UTC),
        )
        if count:
            _log(f"journalled {count} {CONTENT_EVENT_TYPE} record(s) ({args.kind})")
    except Exception as exc:  # noqa: BLE001 -- outermost boundary: report, exit 1
        # Exit 1 so hook_emit_bounded fails loud (OMN-20110).
        print(
            f"hook_content_capture: content NOT journalled: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    journal.emit_done()
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Emit Client Wrapper - Python Client for Hook Event Emission.

Client-side interface for all hooks to emit events via the emit daemon
using a built-in socket client (no external dependencies).

Design Decisions:
    - **Python-only**: Uses a stdlib-only _SocketEmitClient (socket + json, no external deps)
    - **Single emission**: Hook sends once, daemon handles fan-out to multiple topics
    - **Non-blocking**: Never raises exceptions that would break hooks

Event Types:
    - session.started: Claude Code session initialization
    - session.ended: Claude Code session termination
    - prompt.submitted: User prompt submission (daemon fans out to 2 topics)
    - tool.executed: Tool execution completion

Example Usage:
    ```python
    from emit_client_wrapper import emit_event, daemon_available

    # Check if daemon is available
    if daemon_available():
        print("Daemon is running")

    # Emit an event (returns True on success, False on failure)
    success = emit_event(
        event_type="prompt.submitted",
        payload={"prompt_preview": "Hello", "session_id": "abc123"},
        timeout_ms=50,
    )
    ```

CLI Usage:
    ```bash
    # Emit an event from shell script
    python -m emit_client_wrapper emit \
        --event-type "prompt.submitted" \
        --payload '{"session_id": "abc123", "prompt_preview": "Hello"}'

    # Check daemon availability
    python -m emit_client_wrapper ping

    # Get status
    python -m emit_client_wrapper status
    ```

Related Tickets:
    - OMN-1631: Emit daemon integration
    - OMN-1632: Hook migration to daemon

.. versionadded:: 0.2.0
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import concurrent.futures
import json
import logging
import os
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

logger = logging.getLogger(__name__)

# =============================================================================
# Constants
# =============================================================================


def get_default_socket_path() -> Path:
    """Compute the default socket path on each call.

    Uses ~/.claude/emit.sock as a deterministic path that doesn't depend on
    $TMPDIR (which differs between macOS /var/folders/... and Linux /tmp/).
    """
    return Path.home() / ".claude" / "emit.sock"


# Backwards-compatible alias -- existing callers that read the module-level
# constant will get the value as of import time (same as before). New code
# should prefer get_default_socket_path() for a fresh value.
DEFAULT_SOCKET_PATH = get_default_socket_path()

# Default timeout for emit operations (milliseconds) - used by CLI interface
DEFAULT_TIMEOUT_MS = 50

# Default client timeout (seconds) - controls EmitClient socket timeout
# Can be overridden via OMNICLAUDE_EMIT_TIMEOUT environment variable
DEFAULT_CLIENT_TIMEOUT_SECONDS = 5.0

# Supported event types (must match daemon's EventRegistry)
SUPPORTED_EVENT_TYPES = frozenset(
    [
        # OMN-20001: project the canonical generated registry membership.
        "work.ledger.typed.ack",
        "work.ledger.typed.claim",
        "work.ledger.typed.correction",
        "work.ledger.typed.friction",
        "work.ledger.typed.hold",
        "work.ledger.typed.msg",
        "work.ledger.typed.operator_consent",
        "work.ledger.typed.release",
        "work.ledger.typed.ruling",
        "work.ledger.typed.status",
        "work.ledger.typed.terminal",
        "session.started",
        "session.ended",
        "session.outcome",
        "prompt.submitted",
        "tool.executed",
        "tool.content",  # OMN-10837 - routes through daemon (was legacy embedded-publisher)
        "injection.recorded",
        "context.utilization",  # OMN-1889
        "agent.match",  # OMN-1889
        "latency.breakdown",  # OMN-1889
        "routing.decision",  # PR-92 - Routing decision emission via daemon
        "routing.feedback",  # OMN-1892 - Routing feedback (produced or skipped) [OMN-2622: folded routing.skipped]
        "notification.blocked",  # OMN-1831 - Slack notifications via emit daemon
        "notification.completed",  # OMN-1831 - Slack notifications via emit daemon
        "phase.metrics",  # OMN-2027 - Phase instrumentation metrics
        "agent.status",  # OMN-1848 - Agent status reporting
        "compliance.evaluate",  # OMN-2263 → OMN-2256 - Pattern compliance evaluation
        "static.context.edit.detected",  # OMN-2237 - Static context file change detection
        "llm.routing.decision",  # OMN-2273 - LLM routing decision observability
        "llm.routing.fallback",  # OMN-2273 - LLM routing fallback observability
        "context.enrichment",  # OMN-2274 - Per-enrichment observability events
        # TOMBSTONED (OMN-2622): "routing.outcome.raw" removed — deprecated topic
        "delegation.shadow.comparison",  # OMN-2283 - Shadow validation mode comparison results
        "pattern.enforcement",  # OMN-2442 - Pattern enforcement evaluation for omnidash dashboard
        "intent.commit.bound",  # OMN-2492 - Intent-to-commit binding record
        "change.frame.emitted",  # OMN-2651 - ChangeFrame emission after JSONL persist
        "skill.started",  # OMN-2773 - Skill invocation started (before dispatch)
        "skill.completed",  # OMN-2773 - Skill invocation completed (after dispatch)
        "epic.run.updated",  # OMN-2922 - Epic run state update (one row per run_id)
        "pr.watch.updated",  # OMN-2922 - PR watch state update (one row per run_id)
        "gate.decision",  # OMN-2922 - Gate outcome (ACCEPTED/REJECTED/TIMEOUT)
        "budget.cap.hit",  # OMN-2922 - Token budget threshold exceeded
        "circuit.breaker.tripped",  # OMN-2922 - Kafka circuit breaker opened
        "response.stopped",  # STOP-HOOK-FIX - Stop hook after each assistant turn completion
        "pr.validation.rollup",  # OMN-3930 - PR validation rollup with VTS at pipeline completion
        "correlation.trace.span",  # OMN-5047 - Correlation trace span for omnidash /trace page
        "dod.guard.fired",  # OMN-5198 - DoD completion guard hook interception
        "dod.sweep.completed",  # OMN-6276 - DoD batch sweep completed
        "audit.dispatch.validated",  # OMN-5235 - Task dispatch validated (before stack mutation)
        "audit.scope.violation",  # OMN-5235 - Duplicate task push or scope violation
        "skill.friction_recorded",  # OMN-5442 - Friction event recorded by a skill (side-channel only)
        "friction.observed",  # OMN-5747 - Contract-driven friction classification output
        "utilization.scoring.requested",  # OMN-5505 - Utilization scoring command emitted from Stop hook
        "task.delegated",  # OMN-5610 - Delegation event for omnidash delegation_events table
        "delegate.task",  # OMN-7040/OMN-10050 - Delegation request command for node_delegation_orchestrator
        "plan.review.completed",  # OMN-6128 - Plan review strategy run completed
        "hostile.reviewer.completed",  # OMN-6188 - Multi-model hostile review result
        "hostile.reviewer.failed",  # OMN-6188 - Multi-model hostile review failure
        "agent.chat.broadcast",  # OMN-3972 - Agent chat broadcast for multi-terminal coordination
        "coordination.signal",  # OMN-6857 - Cross-session coordination signal (PR merged, conflict, etc.)
        "team.task.assigned",  # OMN-7022 - Team lifecycle: task assigned (TeamCreate/Agent dispatch)
        "team.task.progress",  # OMN-7022 - Team lifecycle: task in progress (TaskUpdate)
        "team.task.completed",  # OMN-7022 - Team lifecycle: task completed (TaskUpdate)
        "team.evidence.written",  # OMN-7022 - Team lifecycle: evidence artifact written
        "hook.health.error",  # OMN-7158 - Structured hook error event for health observability
        "diagnostic.daemon.health",  # OMN-10126 - Portable daemon health diagnostic event
        "llm.cost.completed",  # OMN-7570 - LLM cost telemetry for omnidash llm_cost_aggregates
        "agent.action",  # wire-missing-producers - Per-tool agent action (hook → agent_actions table)
        "artifact.captured",  # OMN-13092 - Content-addressed artifact captured (duty_critical)
        "tool.output.captured",  # OMN-13092 - Tool output captured with artifact refs (duty_critical)
        "work.obligation.abandoned",  # OMN-13902 - Work obligation lifecycle registry sync
        "work.obligation.created",  # OMN-13902 - Work obligation lifecycle registry sync
        "work.obligation.satisfied",  # OMN-13902 - Work obligation lifecycle registry sync
        "work.obligation.superseded",  # OMN-13902 - Work obligation lifecycle registry sync
        "work.obligation.transferred",  # OMN-13902 - Work obligation lifecycle registry sync
        "content.captured",  # OMN-19551 - Full prompt/tool/reply content capture
        # OMN-19513 - Lineage-carrying hook event; OMN-27212 - accepted work-ledger row
        *("hook.event", "work.ledger.row_accepted"),
    ]
)

# =============================================================================
# Async Context Detection and Thread Execution
# =============================================================================


def _is_in_async_context() -> bool:
    """Check if we're currently inside a running event loop.

    Returns:
        True if called from within a running async event loop, False otherwise.
    """
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


T = TypeVar("T")

# Module-level executor for _run_sync_in_thread to avoid per-call thread
# creation/teardown overhead. Cleaned up on interpreter exit via atexit.
_thread_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
atexit.register(_thread_executor.shutdown, wait=False)


def _run_sync_in_thread(func: Callable[[], T]) -> T:  # noqa: UP047 - Python 3.11 compat
    """Run a sync function in a separate thread.

    This is used when sync methods that internally call run_until_complete()
    are invoked from within an async context. Running in a thread avoids
    the "cannot use sync methods from async context" error.

    Args:
        func: Zero-argument callable to execute in the thread.

    Returns:
        The result of calling func().

    Raises:
        Exception: Any exception raised by func() is re-raised.
    """
    future = _thread_executor.submit(func)
    return future.result()


# =============================================================================
# Minimal Socket Client (no external dependencies)
# =============================================================================


class _EmitClientProtocol(Protocol):
    """Minimal emit client contract."""

    _socket_path: str

    def emit_sync(self, event_type: str, payload: dict[str, object]) -> str: ...

    def is_daemon_running_sync(self) -> bool: ...


def _create_emit_client(socket_path: str, timeout: float) -> _EmitClientProtocol:
    """Create the stdlib socket emit client.

    OMN-20118: this used to prefer ``omnimarket.nodes.node_emit_daemon.client``
    and fall back to :class:`_SocketEmitClient`. Importing that module pulled in
    ``omnibase_core`` (about 2,190 modules, 1.13 s of CPU per process on the
    operator Mac) in every hook process that emits, and the wire protocol it
    speaks is the same newline-delimited JSON this client speaks. omnimarket#1246
    already deleted that module's public path (OMN-15968), so the import was a
    cost with no behaviour behind it.
    """
    return _SocketEmitClient(socket_path=socket_path, timeout=timeout)


class _SocketEmitClient:
    """Minimal emit daemon client using raw Unix domain sockets.

    The only emit client (OMN-20118): stdlib socket and json, so a hook process
    that emits pays no import beyond the standard library.

    Implements the newline-delimited JSON protocol expected by the emit daemon.
    Protocol:
        Request:  ``{"event_type": "...", "payload": {...}}\\n``
        Response: ``{"status": "queued", "event_id": "..."}\\n``
        Ping:     ``{"command": "ping"}\\n``
        Pong:     ``{"status": "ok", "queue_size": N, "spool_size": N}\\n``

    .. versionadded:: 0.2.1
    """

    __slots__ = ("_socket_path", "_timeout")

    _MAX_RESPONSE_BYTES = 1_048_576  # 1 MB safety cap on daemon responses

    def __init__(self, socket_path: str, timeout: float) -> None:
        self._socket_path = socket_path
        self._timeout = timeout

    def _request(self, data: dict[str, Any]) -> dict[str, Any]:
        """Send a JSON request and return the parsed response.

        Raises:
            FileNotFoundError: If the Unix socket path does not exist.
            ConnectionRefusedError: If the daemon is not accepting connections.
            TimeoutError: If the socket operation times out.
            ConnectionError: If the daemon response is empty or too large.
        """
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self._timeout)
        try:
            sock.connect(self._socket_path)
            sock.sendall(json.dumps(data).encode("utf-8") + b"\n")
            # Read response (daemon always sends newline-terminated JSON)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                total += len(chunk)
                if total > self._MAX_RESPONSE_BYTES:
                    raise ConnectionError(
                        f"Daemon response exceeded {self._MAX_RESPONSE_BYTES} bytes"
                    )
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            # Parse only the first newline-terminated line (ignore trailing data)
            raw = b"".join(chunks).split(b"\n", 1)[0].decode("utf-8").strip()
            if not raw:
                raise ConnectionError("Daemon closed connection without responding")
            return cast("dict[str, Any]", json.loads(raw))
        finally:
            sock.close()

    def emit_sync(self, event_type: str, payload: dict[str, Any]) -> str:
        """Emit event synchronously, returns event_id."""
        response = self._request({"event_type": event_type, "payload": payload})
        if response.get("status") == "queued":
            return str(response.get("event_id", ""))
        raise RuntimeError(response.get("reason", f"Unexpected response: {response}"))

    def is_daemon_running_sync(self) -> bool:
        """Return True if daemon responds to ping."""
        try:
            response = self._request({"command": "ping"})
            return response.get("status") == "ok"
        except Exception:
            return False


# =============================================================================
# Client Initialization (thread-safe, lazy)
# =============================================================================

_client_lock = threading.Lock()
_emit_client: _EmitClientProtocol | None = None
_client_initialized = False


def _get_client() -> _EmitClientProtocol | None:
    """Get or create the emit client instance (lazy, thread-safe).

    The client object is cached, but each request opens a fresh socket
    connection (connection-per-request pattern, not persistent).

    Returns:
        _SocketEmitClient instance or None if initialization fails.
    """
    global _emit_client, _client_initialized

    with _client_lock:
        if _client_initialized:
            return _emit_client

        try:
            socket_path = os.environ.get(
                "OMNICLAUDE_EMIT_SOCKET", str(get_default_socket_path())
            )
            timeout_seconds = float(
                os.environ.get(
                    "OMNICLAUDE_EMIT_TIMEOUT", str(DEFAULT_CLIENT_TIMEOUT_SECONDS)
                )
            )
            _emit_client = _create_emit_client(
                socket_path=socket_path, timeout=timeout_seconds
            )
            logger.debug(
                f"EmitClient initialized (socket={socket_path}, timeout={timeout_seconds}s)"
            )

        except Exception as e:
            logger.warning(f"EmitClient initialization failed: {e}")
            _emit_client = None

        _client_initialized = True
        return _emit_client


def reset_client() -> None:
    """Reset the cached EmitClient, forcing reconnection on next emit.

    Use this function when:
    - The daemon has been restarted and the cached connection may be stale
    - You want to force re-reading of environment variables (socket path, timeout)
    - Testing scenarios that require a fresh client state

    This function is thread-safe.

    Example:
        >>> from emit_client_wrapper import emit_event, reset_client
        >>>
        >>> # Daemon was restarted, force reconnection
        >>> reset_client()
        >>> success = emit_event("session.started", {"session_id": "abc123"})
    """
    global _emit_client, _client_initialized

    with _client_lock:
        _emit_client = None
        _client_initialized = False
        logger.debug("EmitClient reset, will reconnect on next emit")


def _ledger_write_guard() -> Any:
    """The ledger test-write guard (OMN-19513), imported as the package or loaded by path.

    None when the module is in neither place: a plugin-cache copy with no source tree, which no
    test suite runs from."""
    try:
        from omniclaude.handlers import handler_ledger_write_guard as guard
    except ImportError:
        import importlib.util

        path = (
            Path(__file__).resolve().parents[4]
            / "src/omniclaude/handlers/handler_ledger_write_guard.py"
        )
        spec = importlib.util.spec_from_file_location(
            "handler_ledger_write_guard", path
        )
        if spec is None or spec.loader is None or not path.is_file():
            return None
        guard = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = guard
        spec.loader.exec_module(guard)
    return guard


# =============================================================================
# Public API
# =============================================================================


def emit_event(
    event_type: str,
    payload: dict[str, object],
    timeout_ms: int = DEFAULT_TIMEOUT_MS,  # noqa: ARG001  # Deprecated: unused, kept for API compat
) -> bool:
    """Emit event to daemon. Returns True on success, False on failure.

    This function is designed to be non-blocking and will never raise exceptions.
    Failures are logged at appropriate levels based on error type.

    Args:
        event_type: Semantic event type. Must be one of the values in
            SUPPORTED_EVENT_TYPES (e.g., "session.started", "notification.blocked").
            See SUPPORTED_EVENT_TYPES constant for the full list.
        payload: Event payload dictionary. Required fields depend on event type
            (see daemon's EventRegistry for requirements).
        timeout_ms: **Deprecated: This parameter is accepted but ignored.**
            The actual client timeout is controlled by the OMNICLAUDE_EMIT_TIMEOUT
            environment variable (default: 5.0 seconds). Per-call timeout is not
            supported by the underlying socket protocol - the timeout applies to
            the entire client connection, not individual emit calls. This parameter
            exists solely to maintain a consistent CLI interface for shell scripts
            that may pass ``--timeout``.

    Returns:
        True if the event was successfully queued by the daemon.
        False if the emission failed (daemon unavailable, validation error, etc.).

    Note:
        **Timeout Architecture**: The EmitClient uses a single socket connection
        with a timeout set at initialization (via OMNICLAUDE_EMIT_TIMEOUT env var,
        default 5.0s). The protocol does not support per-call timeouts because:

        1. Socket operations are atomic - timeout applies to the connection
        2. The daemon processes events asynchronously after acknowledgment
        3. Per-call timeout would require reconnection overhead

        To adjust timeout behavior, set OMNICLAUDE_EMIT_TIMEOUT before the first
        emit call (client is lazily initialized).

    Note:
        **Error Classification**: Errors are logged at different levels:

        - WARNING: Connection errors (daemon not running, timeout) - visible for diagnostics
        - ERROR: Serialization/type errors - indicates bugs in caller code

    Example:
        >>> success = emit_event(
        ...     event_type="prompt.submitted",
        ...     payload={"prompt_preview": "Hello", "session_id": "abc123"},
        ... )
        >>> print(f"Event emitted: {success}")
        Event emitted: True
    """
    # Validate event type — log structured warning (not silent drop).
    # Guard dict access: payload may not be a dict in edge cases; defending here
    # preserves the "never raises" contract of emit_event().
    if event_type not in SUPPORTED_EVENT_TYPES:
        run_id = payload.get("run_id") if isinstance(payload, dict) else None
        correlation_id = (
            payload.get("correlation_id") if isinstance(payload, dict) else None
        )
        skill_name = payload.get("skill_name") if isinstance(payload, dict) else None
        logger.warning(
            "Unsupported event type rejected: event_type=%r run_id=%r "
            "correlation_id=%r skill_name=%r reason=%r",
            event_type,
            run_id,
            correlation_id,
            skill_name,
            "unsupported_event_type",
        )
        return False

    # Inject ONEX_TASK_ID into the payload if not already set (OMN-6852).
    # This ensures events emitted from shell scripts or plugin hooks that
    # bypass handler_event_emitter still carry the task binding.
    if isinstance(payload, dict) and "task_id" not in payload:
        _task_id = os.getenv("ONEX_TASK_ID")
        if _task_id:
            payload["task_id"] = _task_id

    # Inject session_id from CLAUDE_CODE_SESSION_ID if not already in payload (OMN-10753).
    # CLAUDE_CODE_SESSION_ID is the canonical native env var from Claude Code.
    if isinstance(payload, dict) and not payload.get("session_id"):
        _session_id = os.getenv("CLAUDE_CODE_SESSION_ID")
        if _session_id:
            payload["session_id"] = _session_id

    client = _get_client()
    if client is None:
        logger.debug("EmitClient not available, event dropped")
        return False

    # OMN-19513: a test process never emits a v2 work-ledger event through a daemon that
    # reaches the real topics. The one deliberate raise in this "never raises" function.
    if event_type.startswith("work.ledger.typed."):
        guard = _ledger_write_guard()
        if guard is not None:
            guard.check_emit_event(event_type, client._socket_path)

    try:
        # Use sync method for hooks (simpler, no event loop needed)
        # If we're inside an async context, run in a thread to avoid
        # "cannot use sync methods from async context" error
        if _is_in_async_context():
            event_id = _run_sync_in_thread(
                lambda: client.emit_sync(event_type, payload)
            )
        else:
            event_id = client.emit_sync(event_type, payload)
        logger.debug(f"Event emitted: {event_id}")
        return True

    except TimeoutError as e:
        logger.warning(
            "Event emission failed (daemon timeout): event_type=%s socket=%s err=%r",
            event_type,
            client._socket_path,
            e,
        )
        return False

    except (ConnectionRefusedError, FileNotFoundError, BrokenPipeError, OSError) as e:
        logger.warning(
            "Event emission failed (daemon unavailable): event_type=%s socket=%s err=%r",
            event_type,
            client._socket_path,
            e,
        )
        return False

    except (json.JSONDecodeError, TypeError, ValueError) as e:
        # Indicates bugs in caller code (bad payload structure)
        logger.error(f"Event emission failed (serialization error): {e}")
        return False

    except Exception as e:
        # Unknown errors - log at WARNING for investigation
        logger.warning(f"Event emission failed (unexpected): {e}")
        return False


def daemon_available() -> bool:
    """Check if daemon is running and accepting connections.

    Attempts to ping the daemon to verify it is operational.
    This is a relatively expensive operation (socket connection + round-trip)
    so should not be called on every emit.

    Returns:
        True if daemon responds to ping, False otherwise.

    Example:
        >>> if daemon_available():
        ...     print("Daemon is ready")
        ... else:
        ...     print("Daemon is not running")
    """
    client = _get_client()
    if client is None:
        return False

    try:
        # If we're inside an async context, run in a thread to avoid
        # "cannot use sync methods from async context" error
        if _is_in_async_context():
            return _run_sync_in_thread(client.is_daemon_running_sync)
        else:
            return client.is_daemon_running_sync()
    except Exception as e:
        logger.debug(f"Daemon ping failed: {e}")
        return False


def get_status() -> dict[str, object]:
    """Return client status information.

    Returns:
        Dictionary with:
            - client_available: Whether EmitClient is initialized
            - socket_path: Path to daemon socket
            - daemon_running: Whether daemon is responding (may be slow)

    Example:
        >>> status = get_status()
        >>> print(f"Client available: {status['client_available']}")
    """
    socket_path = os.environ.get(
        "OMNICLAUDE_EMIT_SOCKET", str(get_default_socket_path())
    )
    client = _get_client()

    return {
        "client_available": client is not None,
        "socket_path": socket_path,
        "daemon_running": daemon_available() if client else False,
    }


# =============================================================================
# CLI Entry Point
# =============================================================================


def _cli_emit(args: argparse.Namespace) -> int:
    """CLI handler for emit command."""
    try:
        payload = json.loads(args.payload)
    except json.JSONDecodeError as e:
        print(f"Error: Invalid JSON payload: {e}", file=sys.stderr)
        return 1

    if not isinstance(payload, dict):
        print("Error: Payload must be a JSON object", file=sys.stderr)
        return 1

    timeout_ms = args.timeout or DEFAULT_TIMEOUT_MS
    try:
        success = emit_event(args.event_type, payload, timeout_ms)
    except Exception as exc:
        guard = _ledger_write_guard()
        if guard is None or not isinstance(exc, guard.LedgerTestWriteRefused):
            raise
        print(str(exc), file=sys.stderr)
        return int(guard.EXIT_TEST_WRITE_REFUSED)

    if success:
        print("Event emitted successfully")
        return 0
    else:
        print("Failed to emit event", file=sys.stderr)
        return 1


def _cli_ping(_args: argparse.Namespace) -> int:
    """CLI handler for ping command."""
    if daemon_available():
        print("Daemon is available")
        return 0
    else:
        print("Daemon is not available", file=sys.stderr)
        return 1


def _cli_status(args: argparse.Namespace) -> int:
    """CLI handler for status command."""
    status = get_status()

    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(f"Client available: {status['client_available']}")
        print(f"Socket path: {status['socket_path']}")
        print(f"Daemon running: {status['daemon_running']}")

    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for emit_client_wrapper.

    Args:
        argv: Command line arguments (defaults to sys.argv[1:])

    Returns:
        Exit code (0 for success, non-zero for failure)
    """
    parser = argparse.ArgumentParser(
        description="Emit client wrapper for hook event emission",
        prog="emit_client_wrapper",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # emit command
    emit_parser = subparsers.add_parser(
        "emit",
        help="Emit an event to the daemon",
    )
    emit_parser.add_argument(
        "--event-type",
        "-e",
        required=True,
        choices=sorted(SUPPORTED_EVENT_TYPES),
        help="Event type to emit",
    )
    emit_parser.add_argument(
        "--payload",
        "-p",
        required=True,
        help="Event payload as JSON string",
    )
    emit_parser.add_argument(
        "--timeout",
        "-t",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help=(
            f"Timeout in milliseconds (default: {DEFAULT_TIMEOUT_MS}). "
            "Note: Currently ignored - client timeout is controlled by "
            "OMNICLAUDE_EMIT_TIMEOUT env var"
        ),
    )
    emit_parser.set_defaults(func=_cli_emit)

    # ping command
    ping_parser = subparsers.add_parser(
        "ping",
        help="Check if daemon is available",
    )
    ping_parser.set_defaults(func=_cli_ping)

    # status command
    status_parser = subparsers.add_parser(
        "status",
        help="Get client status",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    status_parser.set_defaults(func=_cli_status)

    args = parser.parse_args(argv)

    # Configure logging
    if args.verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        )
    else:
        logging.basicConfig(
            level=logging.WARNING,
            format="%(levelname)s: %(message)s",
        )

    return cast("int", args.func(args))


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    # Public API
    "emit_event",
    "daemon_available",
    "get_status",
    "reset_client",
    # Constants
    "SUPPORTED_EVENT_TYPES",
    "DEFAULT_SOCKET_PATH",
    "DEFAULT_TIMEOUT_MS",
    # Functions
    "get_default_socket_path",
    # CLI
    "main",
]

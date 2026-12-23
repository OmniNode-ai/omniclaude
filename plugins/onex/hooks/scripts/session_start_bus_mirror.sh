#!/bin/bash
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# SessionStart Bus-Mirror Hook (OMN-16162)
#
# Direct-dispatches node_event_emit_effect (omnimarket) with a
# session-started event, backgrounded so this hook never waits on a Kafka
# round-trip -- the emit node's own file-spool durability owns the actual
# publish; this hook's job is a fast, best-effort hand-off.
#
# Fail-open per the OMN-13244 baseline's own reasoning: a dead bus, a
# missing Python binary, or malformed stdin must never break or slow the
# user's session. This hook exits 0 unconditionally.
#
# Deliberately minimal and separate from session-start.sh (which remains
# disabled per the OMN-13244 baseline): this hook does not start any
# daemon, inject context, or duplicate session-start.sh's other
# responsibilities.

set -uo pipefail

# OMN-20109: this script's directory, resolved once without a dirname exec.
_ONEX_HOOK_SELF_DIR="${BASH_SOURCE[0]%/*}"; [[ "${BASH_SOURCE[0]}" == */* ]] || _ONEX_HOOK_SELF_DIR=.; [[ -n "$_ONEX_HOOK_SELF_DIR" ]] || _ONEX_HOOK_SELF_DIR=/
_OMNICLAUDE_HOOK_NAME="${BASH_SOURCE[0]##*/}"

_OMNICLAUDE_CALLER_CWD="${CLAUDE_PROJECT_DIR:-$PWD}"
# shellcheck source=../lib/repo_guard.sh
. "${_ONEX_HOOK_SELF_DIR}/../lib/repo_guard.sh" 2>/dev/null || true
# OMN-18609: a lane the launcher declared (ONEX_LANE) is this workspace's process whatever
# its cwd holds, as in claude_hook_capture.sh. The merge sweep's diagnose lane runs in a
# scratch directory with no OmniNode marker, so this guard dropped its records.
if [[ -z "${ONEX_LANE:-}" ]] && declare -F is_omninode_repo >/dev/null 2>&1; then
    CLAUDE_PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$_OMNICLAUDE_CALLER_CWD}" \
        is_omninode_repo || {
        cat >/dev/null 2>/dev/null || true
        exit 0
    }
fi

# Lite mode: no bus mirroring in lite mode (generic dev tooling only).
_SCRIPT_DIR="$(cd "${_ONEX_HOOK_SELF_DIR}" && pwd)"
_MODE_SH="${_SCRIPT_DIR}/../../lib/mode.sh"
if [[ -f "$_MODE_SH" ]]; then
    # shellcheck disable=SC1090
    source "$_MODE_SH"
    if [[ "$(omniclaude_mode)" == "lite" ]]; then
        cat >/dev/null 2>/dev/null || true
        exit 0
    fi
fi
unset _MODE_SH

# Quiet intent (OMN-18368): a session opened to re-authenticate, to check
# connectivity, or to do one thing that is not this workspace's process does not
# mirror a session-started event. Same reasoning as the lite carve-out above,
# on the other axis, and the emit is best-effort by this hook's own contract.
#
# `tick` deliberately does NOT take this exit: a scheduled or dispatched session
# IS this workspace's process, and its event is part of that run's record. This
# is the one hook of the four whose two non-normal intents differ, which is why
# it calls the quiet-only predicate rather than the silent one.
#
# Placed HERE, ahead of the log directory and the dispatch, rather than beside
# the print it does not do: gating output in a hook that prints nothing would be
# a no-op dressed as a consultation.
_INTENT_SH="${_SCRIPT_DIR}/../../lib/intent.sh"
if [[ -f "$_INTENT_SH" ]]; then
    # shellcheck disable=SC1090
    source "$_INTENT_SH" 2>/dev/null || true
    if declare -F omniclaude_session_intent_is_quiet >/dev/null 2>&1 \
        && omniclaude_session_intent_is_quiet; then
        cat >/dev/null 2>/dev/null || true
        exit 0
    fi
fi
unset _INTENT_SH

PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-$(cd "${_SCRIPT_DIR}/../.." && pwd)}"
HOOKS_DIR="${PLUGIN_ROOT}/hooks"
HOOKS_LIB="${HOOKS_DIR}/lib"

# OMN-18704: which agent host is invoking this hook. Declared by the
# registration the host resolved -- the Codex hooks.json passes
# `--actor codex` -- and never sniffed, because a Codex hook process inherits
# its parent's environment and a Codex session started from a Claude Code
# session runs with CLAUDECODE=1 set. The allowlist lives in
# hooks/lib/hook_actor.py; this only lifts the raw value out of argv.
# shellcheck source=../lib/hook_actor.sh
source "${HOOKS_LIB}/hook_actor.sh" 2>/dev/null || true
if declare -F onex_hook_actor_arg >/dev/null 2>&1; then
    HOOK_ACTOR_ARG="$(onex_hook_actor_arg "$@")"
else
    HOOK_ACTOR_ARG="${ONEX_HOOK_ACTOR:-}"
fi

# shellcheck source=onex-paths.sh
source "${_ONEX_HOOK_SELF_DIR}/onex-paths.sh" 2>/dev/null || true
LOG_FILE="${ONEX_STATE_DIR:-/tmp}/hooks/logs/hook-session-start-bus-mirror.log"
# OMN-19519: this log is appended on every event it mirrors and had no
# rotation; the helper from onex-paths.sh bounds it (sampled, never fails).
if declare -F onex_maybe_rotate_log >/dev/null 2>&1; then
    onex_maybe_rotate_log "$LOG_FILE"
fi
[[ -d "${LOG_FILE%/*}" ]] || mkdir -p "$(dirname "${LOG_FILE}")" 2>/dev/null || true

# Detect project root (same convention as session-start.sh).
PROJECT_ROOT="${PLUGIN_ROOT}/../.."
if [[ -f "${PROJECT_ROOT}/.env" ]]; then
    PROJECT_ROOT="$(cd "${PROJECT_ROOT}" && pwd)"
elif [[ -n "${CLAUDE_PROJECT_DIR:-}" ]]; then
    PROJECT_ROOT="${CLAUDE_PROJECT_DIR}"
else
    PROJECT_ROOT="$(pwd)"
fi

# Load .env BEFORE common.sh so the KAFKA_BOOTSTRAP_SERVERS contract
# overlay (OMN-16167) is available to the backgrounded dispatch process.
# Never hardcode a broker endpoint here -- the emit node's own handler
# resolves the target from this env var.
if [[ -f "$PROJECT_ROOT/.env" ]]; then
    set -a
    source "$PROJECT_ROOT/.env" 2>/dev/null || true
    set +a
fi

# OMN-16162: advisory criticality -- a missing Python interpreter must
# degrade gracefully (exit 0), not hard-fail. See common.sh's advisory
# allowlist.
export OMNICLAUDE_HOOK_CRITICALITY="advisory"

# shellcheck source=common.sh
source "${HOOKS_DIR}/scripts/common.sh" 2>/dev/null || {
    cat >/dev/null 2>/dev/null || true
    exit 0
}

# OMN-17204: apply the declared hook-edge lane AFTER common.sh.
# common.sh sources ~/.omnibase/.env and $PROJECT_ROOT/.env under `set -a`, so
# before this ticket the publish lane was whatever those files happened to say
# last -- racing ~/.claude/settings.json, which says a different lane. The
# contract (hooks/contracts/hook_edge_lane.yaml) is now the authority and this
# line is where it wins. Order is enforced by
# scripts/validation/validate_hook_edge_lane.py, not left to convention.
# shellcheck source=hook_edge_lane.sh
source "${_ONEX_HOOK_SELF_DIR}/hook_edge_lane.sh" 2>/dev/null || true
onex_hook_gate SESSION_START || {
    cat >/dev/null 2>/dev/null || true
    exit 0
}

INPUT="$(cat)"

if ! command -v jq >/dev/null 2>&1; then
    # No jq: cannot safely build a JSON payload. Fail-open, no emission.
    exit 0
fi
if ! echo "$INPUT" | jq -e . >/dev/null 2>&1; then
    INPUT='{}'
fi

SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // .sessionId // ""' 2>/dev/null) || SESSION_ID=""
# OMN-18609: the lane a hook event belongs to is resolved from the harness's
# own spawn sidecar, keyed by agent id and located from the session transcript.
# A dispatched lane's cwd is the SESSION's directory, not its worktree, so the
# worktree registry alone resolved every record on this fleet to "unresolved".
AGENT_ID=$(echo "$INPUT" | jq -r '.agent_id // .agentId // ""' 2>/dev/null) || AGENT_ID=""
TRANSCRIPT_PATH=$(echo "$INPUT" | jq -r '.transcript_path // .transcriptPath // ""' 2>/dev/null) || TRANSCRIPT_PATH=""
CWD=$(echo "$INPUT" | jq -r '.cwd // ""' 2>/dev/null) || CWD=""
[[ -z "$CWD" ]] && CWD="$(pwd)"
WORKING_DIRECTORY="$(basename "$CWD")"
# OMN-18704: Codex supplies a per-turn identifier; Claude Code does not.
# Read it host-agnostically -- absent yields the empty string, which the
# appender records as an explicit null rather than omitting the field.
TURN_ID=$(echo "$INPUT" | jq -r '.turn_id // ""' 2>/dev/null) || TURN_ID=""

PAYLOAD=$(jq -nc \
    --arg session_id "$SESSION_ID" \
    --arg working_directory "$WORKING_DIRECTORY" \
    '{
        session_id: $session_id,
        working_directory: $working_directory,
        hook_source: "startup"
    }' 2>/dev/null) || PAYLOAD='{}'
[[ -z "$PAYLOAD" || "$PAYLOAD" == "null" ]] && PAYLOAD='{}'

# OMN-17224: fast-path append. This used to invoke
# node_event_emit_effect_dispatch.py, which imported the omnimarket
# handler stack and published to Kafka inline -- 31.08s of a 31.65s
# handle() was a lazily-imported omnibase_infra chain building ~2,497
# Pydantic classes. One such process per tool call produced 14
# concurrent emitters at ~270% CPU on the operator Mac. The hook now
# only appends to the local journal (stdlib only, sub-100ms); the
# singleton drainer (launchd ai.omninode.hook-emit-drainer) pays that
# import once and publishes the backlog.
_EMIT_DISPATCH_PY="${HOOKS_LIB}/hook_emit_append.py"
if [[ -n "${PYTHON_CMD:-}" && -f "$_EMIT_DISPATCH_PY" ]]; then
    # OMN-20110: through the bounded runner, detached (OMN-19998, 2026-12-20):
    # the hook does not wait for the emit. A miss or failure writes one warning
    # line naming the cause to the hook log, alarms the operator once per
    # episode and never stops the hook. See
    # hooks/lib/emit_bounded.sh.
    source "${HOOKS_LIB}/emit_bounded.sh"
    onex_emit_bounded session.started "$PYTHON_CMD" "$_EMIT_DISPATCH_PY" \
            --event-type "session.started" \
            --payload "$PAYLOAD" \
            --correlation-id "${SESSION_ID:-unknown}" \
            --agent-id "$AGENT_ID" \
            --transcript-path "$TRANSCRIPT_PATH" \
            --session-id "$SESSION_ID" \
            --cwd "$CWD" \
            --actor "$HOOK_ACTOR_ARG" \
            --turn-id "$TURN_ID" \
        </dev/null
fi

# --- hook-emit delivery liveness (OMN-18471 AC4) ---------------------------
# Once per session, ask the path that actually delivers whether it is
# delivering: journal backlog depth, and the drainer's last confirmed publish.
#
# This replaces the milestone alert that used to fire out of emit_via_daemon
# in common.sh. That one read the ~/.claude/emit.sock fail-counters, which
# have been frozen since 2026-06-08 and reported the same numbers whether hook
# capture was healthy or dead -- during the 22-hour drainer outage of
# 2026-09-15/16 they produced no signal at all.
#
# Session start, not per tool call: the drainer cannot report its own death,
# so the check has to run in a different process, and OMN-17224 is the standing
# reason not to fork a Python interpreter on the per-tool-call path. Backgrounded
# and fail-open; slack_notify is rate-limited to one message per category per
# five minutes.
_EMIT_HEALTH_PY="${HOOKS_LIB}/hook_emit_health.py"
if [[ -n "${PYTHON_CMD:-}" && -f "$_EMIT_HEALTH_PY" ]]; then
    (
        _health_detail="$("$PYTHON_CMD" "$_EMIT_HEALTH_PY" --message 2>>"$LOG_FILE")"
        _health_rc=$?
        if (( _health_rc == 1 )) && [[ -n "$_health_detail" ]]; then
            slack_notify "hook_emit_delivery" \
                "[omniclaude][${_SLACK_HOST}] hook capture is not delivering: ${_health_detail}"
        fi
    ) >>"$LOG_FILE" 2>&1 &
    disown 2>/dev/null || true
fi

exit 0

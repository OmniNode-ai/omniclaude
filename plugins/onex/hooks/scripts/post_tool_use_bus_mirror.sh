#!/bin/bash
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# PostToolUse Bus-Mirror Hook (OMN-16162 S1)
#
# Direct-dispatches node_event_emit_effect (omnimarket) with a
# tool-executed event, backgrounded so this hook never waits on a Kafka
# round-trip -- the emit node's own file-spool durability owns the actual
# publish; this hook's job is a fast, best-effort hand-off. Follows the
# exact same direct-dispatch convention as session_start_bus_mirror.sh /
# session_end_bus_mirror.sh (OMN-16162 S0).
#
# Deliberately separate from post_tool_use_secret_redact_guard.sh (which
# stays registered, unmodified, matcher "Bash" only, and owns rewriting
# tool_response text via its own output-replacement envelope). This hook
# is matcher ".*" (every tool), never touches or rewrites the tool's
# output, and emits NOTHING on stdout -- plain PostToolUse stdout is
# debug-log-only (see CLAUDE.md "silence-on-pass discipline"), so this
# hook only writes to its own log file and the backgrounded dispatch
# process.
#
# Privacy invariant (CLAUDE.md "Kafka Topics & Event Schemas"): only
# preview-safe data goes to onex.evt.* topics -- the tool-executed record
# built here carries no tool_input/tool_response content, only the tool name
# and coarse outcome/timing metadata. Full content is a SEPARATE record
# (OMN-19551): hook_content_capture.py, run after the metadata append, puts the
# tool input and result on the restricted onex.cmd.omniintelligence.* family,
# scrubbed by the capture-redaction contract.
#
# Fail-open per the OMN-13244 baseline's own reasoning: a dead bus, a
# missing Python binary, or malformed stdin must never break or slow the
# user's session. This hook exits 0 unconditionally.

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
LOG_FILE="${ONEX_STATE_DIR:-/tmp}/hooks/logs/hook-post-tool-use-bus-mirror.log"
# OMN-19519: this log is appended on every event it mirrors and had no
# rotation; the helper from onex-paths.sh bounds it (sampled, never fails).
if declare -F onex_maybe_rotate_log >/dev/null 2>&1; then
    onex_maybe_rotate_log "$LOG_FILE"
fi
[[ -d "${LOG_FILE%/*}" ]] || mkdir -p "${LOG_FILE%/*}" 2>/dev/null || true

# Detect project root (same convention as session_start_bus_mirror.sh).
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
onex_hook_gate POST_TOOL_USE_BUS_MIRROR || {
    cat >/dev/null 2>/dev/null || true
    exit 0
}

INPUT="$(cat)"

if ! command -v jq >/dev/null 2>&1; then
    # No jq: cannot safely build a JSON payload. Fail-open, no emission.
    exit 0
fi
# OMN-20109: every field below is read by ONE jq, not one jq per field. This
# hook runs on every tool call, and the per-field reads were 11 of its execs.
# Each expression is the one the per-field read used. `raw` prints what
# `jq -r` printed into `$(...)`: a string minus trailing newlines, any other
# value as jq's indented JSON. A read that errors (a non-object input) yields
# the fallback its `|| VAR=...` gave. `_BM_VALID` is the old `jq -e .` test:
# absent when the input does not parse, is empty, or is null or false, which
# resets INPUT to '{}' exactly as before.
_BM_FIELDS=$(echo "$INPUT" | jq -r '
    def ind($n): [range($n) | "  "] | join("");
    def pp($n): if type == "object" then
            (if length == 0 then "{}" else "{\n" + ([to_entries[]
                | ind($n + 1) + (.key | tojson) + ": " + (.value | pp($n + 1))]
                | join(",\n")) + "\n" + ind($n) + "}" end)
        elif type == "array" then
            (if length == 0 then "[]" else "[\n" + ([.[] | ind($n + 1) + pp($n + 1)]
                | join(",\n")) + "\n" + ind($n) + "]" end)
        else tojson end;
    def raw: if type == "string"
        then (if endswith("\n") then (.[:-1] | raw) else . end)
        else pp(0) end;
    (if . == null or . == false then "" else "_BM_VALID=1\n" end)
    + @sh "SESSION_ID=\(try (.session_id // .sessionId // "" | raw) catch "")\n"
    + @sh "AGENT_ID=\(try (.agent_id // .agentId // "" | raw) catch "")\n"
    + @sh "TRANSCRIPT_PATH=\(try (.transcript_path // .transcriptPath // "" | raw) catch "")\n"
    + @sh "CWD=\(try (.cwd // "" | raw) catch "")\n"
    + @sh "TURN_ID=\(try (.turn_id // "" | raw) catch "")\n"
    + @sh "TOOL_NAME=\(try (.tool_name // "unknown" | raw) catch "unknown")\n"
    + @sh "_BM_DURATION_MS=\(try (.duration_ms // 0 | raw) catch "0")\n"
    + @sh "_BM_INTERRUPTED=\(try (.tool_response.interrupted // false | raw) catch "false")\n"
    + @sh "TOOL_USE_ID=\(try (.tool_use_id // "" | raw) catch "")"
' 2>/dev/null) || _BM_FIELDS=""
_BM_VALID=""
SESSION_ID="" AGENT_ID="" TRANSCRIPT_PATH="" CWD="" TURN_ID="" TOOL_NAME="unknown"
_BM_DURATION_MS=0 _BM_INTERRUPTED="false" TOOL_USE_ID=""
[[ -n "$_BM_FIELDS" ]] && eval "$_BM_FIELDS"
if [[ "$_BM_VALID" != "1" ]]; then
    INPUT='{}'
    SESSION_ID="" AGENT_ID="" TRANSCRIPT_PATH="" CWD="" TURN_ID="" TOOL_NAME="unknown"
    _BM_DURATION_MS=0 _BM_INTERRUPTED="false" TOOL_USE_ID=""
fi
unset _BM_FIELDS _BM_VALID

# OMN-18609: the lane a hook event belongs to is resolved from the harness's
# own spawn sidecar, keyed by agent id and located from the session transcript.
# A dispatched lane's cwd is the SESSION's directory, not its worktree, so the
# worktree registry alone resolved every record to "unresolved". AGENT_ID and
# TRANSCRIPT_PATH above are those two keys.
[[ -z "$CWD" ]] && CWD="$(pwd)"
# basename(1) without the exec: trailing slashes dropped, "/" stays "/".
_BM_WD="$CWD"
while [[ "$_BM_WD" == */ && "$_BM_WD" != "/" ]]; do _BM_WD="${_BM_WD%/}"; done
[[ "$_BM_WD" == "/" ]] && WORKING_DIRECTORY="/" || WORKING_DIRECTORY="${_BM_WD##*/}"
unset _BM_WD
# OMN-18704: Codex supplies a per-turn identifier (TURN_ID above); Claude Code
# does not. Absent yields the empty string, which the appender records as an
# explicit null rather than omitting the field.
#
# OMN-18704: Codex's PostToolUse input carries neither a duration nor an
# interrupt flag -- verified against the live 0.154.0 wire format, whose
# required fields are cwd, hook_event_name, model, permission_mode,
# session_id, tool_input, tool_name, tool_response, tool_use_id,
# transcript_path and turn_id. Emitting 0/false for the two it omits would
# record a measurement the host never made, and a measured zero is
# indistinguishable from a missing one once it reaches a projection. They are
# explicitly null for that actor, and hooks/contracts/hook_actor_envelope.yaml
# carries the reason. The Claude branch is byte-identical to the pre-ticket
# code: this adds an actor, it does not change what the Claude host records.
# The actor compare is case-insensitive, as the `tr` lowercase it replaces was.
case "${HOOK_ACTOR_ARG:-}" in
    [Cc][Oo][Dd][Ee][Xx]) _BM_IS_CODEX=1 ;;
    *) _BM_IS_CODEX=0 ;;
esac
if [[ "$_BM_IS_CODEX" == "1" ]]; then
    DURATION_MS="null"
    INTERRUPTED="null"
else
    DURATION_MS="$_BM_DURATION_MS"
    [[ "$DURATION_MS" =~ ^[0-9]+$ ]] || DURATION_MS=0
    INTERRUPTED="$_BM_INTERRUPTED"
    [[ "$INTERRUPTED" == "true" ]] || INTERRUPTED="false"
fi
unset _BM_IS_CODEX _BM_DURATION_MS _BM_INTERRUPTED

# OMN-19513: the harness's tool-call id (TOOL_USE_ID above) and the id of the
# agent that made the call. A subagent shares its parent's session_id, so
# without agent_id a subagent's tool rows were indistinguishable from the main
# thread's, and without tool_use_id a row could not be joined to the hook-event
# lineage (parent tool_use_id, spawn depth) that claude_hook_capture.sh
# publishes. Both are opaque harness ids; an absent one is an explicit null.

PAYLOAD=$(jq -nc \
    --arg session_id "$SESSION_ID" \
    --arg working_directory "$WORKING_DIRECTORY" \
    --arg tool_name "$TOOL_NAME" \
    --arg tool_use_id "$TOOL_USE_ID" \
    --arg agent_id "$AGENT_ID" \
    --argjson duration_ms "$DURATION_MS" \
    --argjson interrupted "$INTERRUPTED" \
    '{
        session_id: $session_id,
        working_directory: $working_directory,
        tool_name: $tool_name,
        tool_use_id: (if $tool_use_id == "" then null else $tool_use_id end),
        agent_id: (if $agent_id == "" then null else $agent_id end),
        duration_ms: $duration_ms,
        interrupted: $interrupted,
        hook_source: "post_tool_use"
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
    # OMN-20110: both emits run through the bounded runner: own process group,
    # a time budget, the group killed on a miss, one warning line naming the
    # cause in the hook log and one operator alarm per episode, and never a
    # stopped tool call. OMN-19998 (operator 2026-12-20): detached, one after
    # the other, so the hook does not wait for them (emit_bounded.sh). Never a
    # bare background job -- that is how ten thousand stuck emitters were
    # orphaned to ppid 1 on 2026-09-29 with nothing reporting it.
    source "${HOOKS_LIB}/emit_bounded.sh"
    onex_emit_bounded tool.executed "$PYTHON_CMD" "$_EMIT_DISPATCH_PY" \
            --event-type "tool.executed" \
            --payload "$PAYLOAD" \
            --correlation-id "${SESSION_ID:-unknown}" \
            --agent-id "$AGENT_ID" \
            --transcript-path "$TRANSCRIPT_PATH" \
            --session-id "$SESSION_ID" \
            --cwd "$CWD" \
            --actor "$HOOK_ACTOR_ARG" \
            --turn-id "$TURN_ID" \
        </dev/null
        # OMN-19551: full-content capture, AFTER the metadata append above and
        # in the same backgrounded subshell, so the content record reads the
        # turn that append just stamped. The hook input goes on stdin, never on
        # argv (a tool result can be megabytes). The module redacts through the
        # capture-redaction contract before anything is journalled, and it
        # journals nothing when the local drainer cannot publish the event
        # type or OMNICLAUDE_CONTENT_CAPTURE is off.
        _CONTENT_CAPTURE_PY="${HOOKS_LIB}/hook_content_capture.py"
        if [[ -f "$_CONTENT_CAPTURE_PY" ]]; then
            printf '%s' "$INPUT" | onex_emit_bounded content.captured \
                "$PYTHON_CMD" "$_CONTENT_CAPTURE_PY" \
                --kind tool \
                --correlation-id "${SESSION_ID:-unknown}" \
                --agent-id "$AGENT_ID" \
                --transcript-path "$TRANSCRIPT_PATH" \
                --session-id "$SESSION_ID" \
                --cwd "$CWD" \
                --actor "$HOOK_ACTOR_ARG" \
                --turn-id "$TURN_ID"
        fi
fi

exit 0

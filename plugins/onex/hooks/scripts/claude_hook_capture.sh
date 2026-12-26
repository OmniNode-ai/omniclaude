#!/bin/bash
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# All-hooks capture hook (OMN-19513).
#
# Registered for every Claude Code hook event the capture contract covers
# (src/omniclaude/hooks/contracts/contract_hook_claude_capture.yaml), except
# UserPromptSubmit, whose capture runs inside user_prompt_submit_bus_mirror.sh
# after that hook opens the turn, and the three hooks
# hook_claude_capture.NEVER_REGISTERED names with their reasons. The operator
# ruling it serves: "we need all hooks captured" (ledger RULING row by lane
# all-hooks-capture-83-ruling).
#
# This script only gates and hands the raw stdin to hook_claude_capture.py,
# which maps it through the contract, scrubs every content field before
# hashing it, and journals one hook.event record for the emit drainer. No jq:
# every field is read in Python, so the foreground cost is the gates alone.
#
# An observer: it never blocks anything, never prints on stdout (a Stop,
# SubagentStop or UserPromptSubmit hook that prints becomes a message the
# model answers, and a PermissionRequest hook that prints can decide the
# request), and exits 0 on every path. The boilerplate is
# stop_content_capture.sh's, unchanged apart from the log name, the gate name
# and the dispatch.

set -uo pipefail

# OMN-19537: a SessionEnd capture returns before the preamble, not after it.
# A headless session gives its SessionEnd hooks about 1.5 s and then kills a
# hook still running; the preamble below (repo guard, .env and common.sh
# sourcing, the lane gate) can take longer than that on a loaded host, which
# is how session_end_bus_mirror.sh lost session-ended events. For SessionEnd
# only, stdin is handed to a detached copy of this script, which runs every
# gate unchanged. Other hooks keep the preamble in the foreground so the
# capture reads the turn that is current when the hook fires.
if [[ -z "${_ONEX_CAPTURE_DETACHED:-}" ]]; then
    # OMN-20109: the payload is read once, with the read builtin (no cat exec, no
    # command-substitution fork) and kept in _ONEX_CAPTURE_INPUT, so stdin is not
    # restored through a process substitution and read a second time below.
    IFS= read -r -d '' _ONEX_CAPTURE_INPUT || true
    while [[ "$_ONEX_CAPTURE_INPUT" == *$'\n' ]]; do
        _ONEX_CAPTURE_INPUT="${_ONEX_CAPTURE_INPUT%$'\n'}"
    done
    if [[ "$_ONEX_CAPTURE_INPUT" =~ \"hook_event_name\"[[:space:]]*:[[:space:]]*\"SessionEnd\" ]]; then
        (
            printf '%s' "$_ONEX_CAPTURE_INPUT" \
                | _ONEX_CAPTURE_DETACHED=1 "${BASH:-bash}" "${BASH_SOURCE[0]}" "$@"
        ) >/dev/null 2>&1 </dev/null &
        disown 2>/dev/null || true
        exit 0
    fi
fi

# OMN-20109: this script's directory, resolved once without a dirname exec.
_ONEX_HOOK_SELF_DIR="${BASH_SOURCE[0]%/*}"; [[ "${BASH_SOURCE[0]}" == */* ]] || _ONEX_HOOK_SELF_DIR=.; [[ -n "$_ONEX_HOOK_SELF_DIR" ]] || _ONEX_HOOK_SELF_DIR=/
_OMNICLAUDE_HOOK_NAME="${BASH_SOURCE[0]##*/}"

_OMNICLAUDE_CALLER_CWD="${CLAUDE_PROJECT_DIR:-$PWD}"
# shellcheck source=../lib/repo_guard.sh
. "${_ONEX_HOOK_SELF_DIR}/../lib/repo_guard.sh" 2>/dev/null || true
# OMN-18603: a lane the launcher declared (ONEX_LANE) is this workspace's process whatever
# its cwd holds. The merge sweep's diagnose lane is planned with no repository, so it runs in a
# scratch directory that carries no OmniNode marker; the repo question below answered "not ours"
# for it, and none of its hook events was ever captured (65 lanes in the ledger on 2026-10-13,
# no row in claude_hook_events for any). The environment is the launcher's, not the model's:
# nothing a tool call runs can change what this hook inherits.
# OMN-19513: contract outside_repo_capture. The host overlay line is the only switch.
_OUTSIDE_REPO=0 _OVERLAY=""
IFS= read -r -d '' _OVERLAY 2>/dev/null <"${HOME:-}/.omninode/hooks/capture.yaml" || true
if [[ -z "${ONEX_LANE:-}" ]] && declare -F is_omninode_repo >/dev/null 2>&1; then
    CLAUDE_PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$_OMNICLAUDE_CALLER_CWD}" \
        is_omninode_repo || {
        [[ $'\n'"$_OVERLAY"$'\n' == *$'\ncapture_outside_repos: true\n'* ]] || { cat >/dev/null 2>&1; exit 0; }
        _OUTSIDE_REPO=1
    }
fi

# Lite mode: no bus mirroring in lite mode (generic dev tooling only).
_SCRIPT_DIR="$(cd "${_ONEX_HOOK_SELF_DIR}" && pwd)"
_MODE_SH="${_SCRIPT_DIR}/../../lib/mode.sh"
if [[ "$_OUTSIDE_REPO" == 0 && -f "$_MODE_SH" ]]; then
    # shellcheck disable=SC1090
    source "$_MODE_SH"
    if [[ "$(omniclaude_mode)" == "lite" ]]; then
        cat >/dev/null 2>/dev/null || true
        exit 0
    fi
fi
unset _MODE_SH

# Session intent (OMN-18368's resolver), the same predicate
# session_start_bus_mirror.sh applies: a session opened as quiet (to
# re-authenticate, check connectivity, or do one thing that is not this
# workspace's process) is not captured, and tick is, because a scheduled
# session is this workspace's process and its hooks are part of that run's
# record. This hook prints nothing, so the consultation gates the work, not
# output.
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
LOG_FILE="${ONEX_STATE_DIR:-/tmp}/hooks/logs/hook-claude-hook-capture.log"
# OMN-19519: this log is appended on every event it mirrors and had no
# rotation; the helper from onex-paths.sh bounds it (sampled, never fails).
if declare -F onex_maybe_rotate_log >/dev/null 2>&1; then
    onex_maybe_rotate_log "$LOG_FILE"
fi
[[ -d "${LOG_FILE%/*}" ]] || mkdir -p "${LOG_FILE%/*}" 2>/dev/null || true

# Detect project root (same convention as session-end.sh).
PROJECT_ROOT="${PLUGIN_ROOT}/../.."
if [[ "$_OUTSIDE_REPO" == 1 ]]; then
    # An unknown folder: never source its .env or import from it.
    PROJECT_ROOT="$PLUGIN_ROOT"; cd "$PLUGIN_ROOT" || exit 0
elif [[ -f "${PROJECT_ROOT}/.env" ]]; then
    PROJECT_ROOT="$(cd "${PROJECT_ROOT}" && pwd)"
elif [[ -n "${CLAUDE_PROJECT_DIR:-}" ]]; then
    PROJECT_ROOT="${CLAUDE_PROJECT_DIR}"
else
    PROJECT_ROOT="$(pwd)"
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
onex_hook_gate CLAUDE_HOOK_CAPTURE || {
    cat >/dev/null 2>/dev/null || true
    exit 0
}


if [[ -n "${_ONEX_CAPTURE_DETACHED:-}" ]]; then
    INPUT="$(cat)"
else
    INPUT="$_ONEX_CAPTURE_INPUT"
fi
[[ -z "$INPUT" ]] && exit 0

_HOOK_CAPTURE_PY="${HOOKS_LIB}/hook_claude_capture.py"
[[ -n "${PYTHON_CMD:-}" && -f "$_HOOK_CAPTURE_PY" ]] || exit 0

# OMN-20110: the capture runs through the bounded runner. The appender writes
# only to the local journal; the resident drainer owns bus publication. The
# runner supplies a separate process group and a time budget. A miss kills the
# group, drops the event with one warning line naming the cause in the hook log
# and raises one operator alarm per episode; the hook still exits 0, because
# telemetry capture never stops work. OMN-19998 (operator 2026-12-20): the
# emit is detached (emit_bounded.sh), so the hook does not wait for it. The
# unbounded disowned capture it replaced is how thousands of stuck captures
# were orphaned to ppid 1 on 2026-09-29 with nothing reporting it.
source "${HOOKS_LIB}/emit_bounded.sh"
printf '%s' "$INPUT" | onex_emit_bounded hook.event \
    "$PYTHON_CMD" "$_HOOK_CAPTURE_PY" --actor "$HOOK_ACTOR_ARG"

# OMN-27481: start the journal sender with no supervisor job; the node holds the
# single-sender lock. Background, bounded at 120 s; a host without the node logs one line.
( [[ "$INPUT" =~ \"hook_event_name\"[[:space:]]*:[[:space:]]*\"SessionStart\" ]] && perl -e 'alarm shift; exec @ARGV' 120 "$PYTHON_CMD" -m omnimarket.nodes.node_outbox_sender_ensure_effect ) </dev/null >>"$LOG_FILE" 2>&1 &
# OMN-21122 (plan task TA.20b): a PostCompact also journals the installed
# compaction -- the newest compact_boundary record of transcript_path and every
# record after it -- as a `compact` content item. hook_content_capture.py owns
# the opt-out (OMNICLAUDE_CONTENT_CAPTURE), the drainer refusal and the size
# policy, and reads the transcript path off the same payload.
if [[ "$INPUT" =~ \"hook_event_name\"[[:space:]]*:[[:space:]]*\"PostCompact\" ]]; then
    printf '%s' "$INPUT" | onex_emit_bounded content.captured \
        "$PYTHON_CMD" "${HOOKS_LIB}/hook_content_capture.py" --kind compact \
        --actor "$HOOK_ACTOR_ARG"
fi

exit 0

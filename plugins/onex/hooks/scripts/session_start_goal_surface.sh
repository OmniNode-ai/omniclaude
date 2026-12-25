#!/bin/bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# SessionStart Goal-Surface Hook (OMN-17168)
# ==========================================
#
# Prints the durable session goal at session start: the `state_as_of` of
# `<KNOWLEDGE_BASE_INTERNAL_PATH>/beta/GOAL.md`, its age, and the goal rows.
# When the goal is older than 12h -- or absent entirely -- it prints the exact
# re-baseline command instead of leaving the session to guess.
#
# Why this exists (memory `feedback_session_goal_from_ground_state_reconciled_
# to_plan`): every session is supposed to open from ground state reconciled
# against the rolling plan. That only happens if the goal is visible without
# being remembered. An artifact that has to be recalled to be read is the same
# failure class as a hook that sits on disk unregistered
# (`docs/tracking/2026-08-29-beta-off-the-rails-analysis.md`, RC-A(a)).
#
# INTERIM BY DESIGN. The workflow this hook names is the Claude-workflow
# stopgap. OMN-17169 re-baselines the whole process as ONEX nodes
# (ground-state EFFECTs -> reconcile COMPUTE -> goal projection REDUCER ->
# ORCHESTRATOR); at that point this hook reads the projection, not a file, and
# the `_GOAL_REL_PATH` branch below is replaced rather than deleted.
#
# Contract
# --------
#   Reads:   $KNOWLEDGE_BASE_INTERNAL_PATH/beta/GOAL.md
#            $ONEX_STATE_DIR/morning-workflows/lab-fill-latest.json
#              (or $OMNI_HOME/.onex_state/morning-workflows/ when unset)
#            $OMNI_HOME/.onex_state/morning-workflows/notifications/
#              morning-ground-state.failure.json  (only when the goal is STALE)
#            $OMNI_HOME/.onex_state/morning-workflows/deferred/
#              morning-ground-state.json          (only when the goal is STALE)
#            On a compact start (payload source=compact, OMN-27699) also, first:
#            what omnimarket's node_compact_live_state_effect prints for
#            $ONEX_ACTIVE_WORK_PATH and $ORCHESTRATOR_LANE (no defaults; the lines
#            that only name an empty one are left out, OMN-28152) from the
#            work-ledger reader node; then the goal
#            file's age as stale, not the source, and nothing more of it.
#   Writes:  stdout only. No files, no state, no network, ever.
#   Blocks:  never. Exit 0 on every user-visible outcome, including a missing
#            file and an unset env var.
#   Exit 3:  internal error only (an existing GOAL.md that cannot be read),
#            reported with the full absolute path of both the hook and the
#            unreadable file. Exit 3 is non-blocking for SessionStart -- only
#            exit 2 blocks -- so even the error path cannot stall a session.
#
# Fail-fast on config (CLAUDE.md rule 8)
# --------------------------------------
# `KNOWLEDGE_BASE_INTERNAL_PATH` has NO default. A silent fallback to a guessed
# clone path is exactly the cross-machine breakage rule 8 exists to prevent: it
# would surface a stale goal from some other checkout and the session would
# never know. Unset => print the variable name and the expected value, and stop.
#
# Interpreter
# -----------
# Pure bash. No Python, no jq, no interpreter spin-up at all -- which is the
# strongest form of compliance with CLAUDE.md rule 11 (one project Python /
# macOS LAN grant): a hook with no interpreter cannot resolve to the wrong one.
# This also sidesteps the OMN-16996 regression class, where hook Python
# resolved to the uv-managed adhoc-signed `omniclaude/.venv`.
# The one exception is the compact start (OMN-27699): it runs omnimarket's
# node_compact_live_state_effect under the work-ledger reader's interpreter
# (ONEX_LEDGER_READER_PYTHON, else $OMNI_HOME/.onex-dispatch-venv, as the hook
# libraries resolve it); a node that does not run prints one UNREADABLE line.
# Every other start stays pure bash.
#
# Deliberate omissions, each with a reason
# ----------------------------------------
#   * No `error-guard.sh`. Its EXIT trap converts every non-zero exit to 0,
#     which would silently swallow the exit-3 internal-error path this hook is
#     contracted to surface. The same trap is why the OMN-8928/8929 claim pair
#     cannot block (see OMN-17005).
#   * No `onex_hook_gate` mask bit. The three most recent OMN-13244 carve-outs
#     (`pre_tool_use_lane_open.sh`, `pre_tool_use_lane_liveness_guard.sh`,
#     `subagent_stop_report_contract_guard.sh`) call no gate either. Sharing the
#     `SESSION_START` bit with `session_start_bus_mirror.sh` would mean muting
#     event mirroring also blinds the session to its own goal, and inventing an
#     unassigned bit name would resolve to a no-op pass-through against the
#     generated `hook_bits.sh` table. hooks.json registration is the switch.
#   * No `common.sh`. Nothing here needs its helpers, and it sources the
#     error-guard trap above.

set -u

_HOOK_PATH="${BASH_SOURCE[0]}"
_GOAL_REL_PATH="beta/GOAL.md"
_STALE_HOURS=12
# Raised from 15 by OMN-18954. The goal file's header grew by the five-line
# dropped-work block; at 15 the raw dump would be almost all header and the
# goal rows -- the thing this hook exists to surface -- would fall off it.
_GOAL_ROWS=20
_PREFIX="[session-goal]"
_WORKFLOW_NAME="morning-ground-state"

# The six dropped-work headline keys the morning workflow writes into the goal
# file's header (OMN-18954, sixth key added by OMN-18948). Spelled here and in
# omnibase_internal/src/omnibase_internal/handlers/morning_ground_state/morning-ground-state.js, as
# DROPPED_HEADLINE_KEYS;
# each side pins its own copy, because neither repo's CI checks out the other.
#
# The counts they carry are the five sections that name work NOBODY is driving
# -- a red integration head, a plan that stopped moving, a ticket minted and
# never started, a lane report nobody opened, and the dispatch candidates
# ranked from those. Every other morning surface measures work somebody
# already has; those go unseen unless a session opens on them.
#
# A key the workflow writes and this list omits is printed NOWHERE: the section
# would be measured every morning and read by no one, which is the same failure
# the section itself exists to report.
_DROPPED_KEYS=(
    "dropped_work"
    "red_on_dev_head"
    "stale_plans"
    "unstarted_work_by_age"
    "unread_lane_reports"
    "proposed_dispatch"
)

# Where the launchd tick records a run that did not complete. A tick that could
# not run at all (the 2026-09-20 session-limit outage took all three) writes
# this file and clears it on the next clean completion, so its presence beside
# a stale goal is the CAUSE of the staleness rather than a second mystery.
_TICK_NOTICE_REL=".onex_state/morning-workflows/notifications/${_WORKFLOW_NAME}.failure.json"

# Where the tick records a re-fire it has scheduled against an announced
# usage-limit reset (OMN-18961). A stale goal with a pending re-fire is a
# DIFFERENT state from a stale goal nobody is coming back to, and telling
# them apart is the difference between waiting and re-baselining by hand.
_TICK_DEFERRAL_REL=".onex_state/morning-workflows/deferred/${_WORKFLOW_NAME}.json"

# SessionStart delivers a JSON payload on stdin; it is read whole (so the
# caller never sees an EPIPE) for the session id the opt-in gate needs.
# OMN-21149: session start is opt-in. This hook prints only for a session that
# opted in (onex_session_start_output_enabled in lib/intent.sh); every other
# session gets nothing from it.
_ONEX_SS_PAYLOAD=""
IFS= read -r -d '' _ONEX_SS_PAYLOAD 2>/dev/null || true
_ONEX_SS_DIR="${BASH_SOURCE[0]%/*}"; [[ "${BASH_SOURCE[0]}" == */* ]] || _ONEX_SS_DIR=.
# shellcheck source=../../lib/intent.sh
if ! source "${_ONEX_SS_DIR}/../../lib/intent.sh" 2>/dev/null \
    || ! onex_session_start_output_enabled "$_ONEX_SS_PAYLOAD"; then
    exit 0
fi
# OMN-27699: a compact start (payload source=compact) prints the live state first.
_SS_COMPACT=0; [[ "$_ONEX_SS_PAYLOAD" =~ \"source\"[[:space:]]*:[[:space:]]*\"compact\" ]] && _SS_COMPACT=1; unset _ONEX_SS_PAYLOAD

say() { printf '%s %s\n' "$_PREFIX" "$*"; }

# Lite mode: an external contributor using this plugin in an unrelated repo has
# no knowledge-base-internal clone and must never see ONEX-specific output.
# OMN-20109: this script's directory, resolved once without a dirname exec (the
# opt-in gate above computed it as _ONEX_SS_DIR; an empty one is the root).
_SCRIPT_DIR="$(cd "${_ONEX_SS_DIR:-/}" 2>/dev/null && pwd)" || _SCRIPT_DIR="."
_MODE_SH="${_SCRIPT_DIR}/../../lib/mode.sh"
if [[ -f "$_MODE_SH" ]]; then
    # shellcheck disable=SC1090
    source "$_MODE_SH" 2>/dev/null || true
    if declare -F omniclaude_mode >/dev/null 2>&1 && [[ "$(omniclaude_mode)" == "lite" ]]; then
        exit 0
    fi
fi

# Session intent (OMN-18368): the goal surface is the largest output in the
# session-start chain, and it is exactly the output a re-authentication session
# does not want. Under `quiet` and under `tick` it prints nothing at all; the
# full surface moves behind an explicit ask, which is the preflight skill.
#
# Mode cannot express this. A session opened inside the workspace clone resolves
# to `full` by auto-detection, which is precisely the re-authentication session,
# so `lite` above never fires for it. Intent is the third axis for that reason.
#
# There is no blocker carve-out here. An unset knowledge-base path is a
# preflight check with a fix line, not a reason to print five lines at a session
# that asked for none. lib/intent.sh is already sourced by the opt-in gate above,
# which exits when it cannot be, so it is not sourced a second time here.
if declare -F omniclaude_session_intent_is_silent >/dev/null 2>&1 \
    && omniclaude_session_intent_is_silent; then
    exit 0
fi

# Reads one string field out of a small JSON file the tick wrote with python's
# json.dump -- the failure notice, or the deferral record. Field extraction is
# `grep` plus `sed` rather than a JSON parser, because this hook spins up no
# interpreter (see the header) -- so the escapes json.dump emits have to be
# undone here.
#
# The three that actually occur are handled and the rest are LEFT LITERAL on
# purpose: a wrong decoding is worse than a visible backslash, and the field is
# a human-read cause line, not a value anything parses. `\u00b7` is the one that
# showed up live -- the harness writes the separator into its own failure text.
_json_field() {
    local key="$1" file="$2"
    grep -m1 -E "\"${key}\"[[:space:]]*:" "$file" \
        | sed -E 's/^[^:]*:[[:space:]]*//; s/^"//; s/",?[[:space:]]*$//; s/,[[:space:]]*$//' \
        | sed -E 's/\\u00b7/·/g; s/\\"/"/g; s/\\\\/\\/g'
}

# OMN-17427: the lab fill publishes its validated measured observation.
# Show it even when GOAL.md is missing, so an absent goal cannot hide idle lab
# capacity. Keep the hook read-only and interpreter-free. Forty minutes is two
# fill intervals; an older observation cannot establish that the lab is idle now.
# OMN-28152: with no observation, or one older than a day, nothing is writing the
# file on this host, so no line is printed. A present but malformed file is named.
_LAB_STATE_ROOT="${ONEX_STATE_DIR:-${OMNI_HOME:+$OMNI_HOME/.onex_state}}"
_LAB_FILE="${_LAB_STATE_ROOT}/morning-workflows/lab-fill-latest.json"
if [[ -n "$_LAB_STATE_ROOT" && -r "$_LAB_FILE" ]]; then
    _LAB_LINE="$(_json_field session_line "$_LAB_FILE")"
    _LAB_OBSERVED="$(_json_field observed_at "$_LAB_FILE")"
    _LAB_VERSION="$(_json_field version "$_LAB_FILE")"
    _LAB_WORKFLOW="$(_json_field workflow "$_LAB_FILE")"
    _LAB_EPOCH="$(date -u -d "$_LAB_OBSERVED" +%s 2>/dev/null)" \
        || _LAB_EPOCH="$(date -j -u -f '%Y-%m-%dT%H:%M:%SZ' "$_LAB_OBSERVED" +%s 2>/dev/null)" \
        || _LAB_EPOCH=""
    if [[ "$_LAB_VERSION" == 1 && "$_LAB_WORKFLOW" == lab-fill && "$_LAB_LINE" == lab\ * && "$_LAB_OBSERVED" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z$ && "$_LAB_EPOCH" =~ ^[0-9]+$ ]]; then
        _LAB_AGE=$(( $(date +%s) - _LAB_EPOCH ))
        if (( _LAB_AGE < 0 )) || (( _LAB_AGE > 2400 && _LAB_AGE <= 86400 )); then
            say "${_LAB_LINE% IDLE} STALE observed=${_LAB_OBSERVED}"
        elif (( _LAB_AGE <= 2400 )); then
            say "$_LAB_LINE"
        fi
    else
        say "lab load: unreadable, ${_LAB_FILE} is not a valid lab-fill observation"
    fi
fi

# OMN-27699: after a compaction GOAL.md was the only thing printed, and it was days
# old. A compact start first prints the live state from omnimarket's
# node_compact_live_state_effect (Goal 0 and the newest open rows of the active-work
# list, the lane's open inbox, the rulings of the day); the goal file's age follows
# as "stale, not the source" and its rows are not printed (after "source:" below).
if (( _SS_COMPACT )); then
    # OMN-28152: an input this host never declared is left out, not printed as a
    # line. The node's other lines pass through, and its own exit status is kept.
    "${ONEX_LEDGER_READER_PYTHON:-${OMNI_HOME:-OMNI_HOME-unset}/.onex-dispatch-venv/bin/python}" -P -m omnimarket.nodes.node_compact_live_state_effect --prefix "$_PREFIX" \
        --active-work-path "${ONEX_ACTIVE_WORK_PATH:-}" --lane "${ORCHESTRATOR_LANE:-}" 2>/dev/null | grep -vE '^\[session-goal\] (active-work|inbox): UNSET:'
    _SS_RC=${PIPESTATUS[0]}; (( _SS_RC == 0 )) || say "live state: UNREADABLE (exit ${_SS_RC}): node_compact_live_state_effect did not run under ONEX_LEDGER_READER_PYTHON or \$OMNI_HOME/.onex-dispatch-venv"
fi

_TODAY="$(date +%F)"

print_rebaseline_command() {
    say "  Re-baseline first:"
    say "    Workflow({ name: '${_WORKFLOW_NAME}', args: { date: '${_TODAY}' } })"
}

# --------------------------------------------------------------------------- #
# Config: fail fast, no default (CLAUDE.md rule 8)
# --------------------------------------------------------------------------- #
if [[ -z "${KNOWLEDGE_BASE_INTERNAL_PATH:-}" ]]; then
    say "UNSET: cannot locate the session goal."
    say "  Missing env var: KNOWLEDGE_BASE_INTERNAL_PATH"
    say "  Expected value:  absolute path to the knowledge-base-internal clone,"
    say "                   e.g. \$OMNI_HOME/omni_worktrees/<ticket>/knowledge-base-internal"
    say "  The hook reads <that path>/${_GOAL_REL_PATH}. No default is applied, because a"
    say "  guessed clone would surface another checkout's goal as if it were this one."
    exit 0
fi

_KB_ROOT="${KNOWLEDGE_BASE_INTERNAL_PATH}"
_GOAL_FILE="${_KB_ROOT}/${_GOAL_REL_PATH}"

if [[ ! -d "$_KB_ROOT" ]]; then
    say "UNRESOLVED: KNOWLEDGE_BASE_INTERNAL_PATH points at no directory."
    say "  KNOWLEDGE_BASE_INTERNAL_PATH=${_KB_ROOT}"
    say "  Expected: an existing knowledge-base-internal clone containing ${_GOAL_REL_PATH}"
    exit 0
fi

if [[ ! -e "$_GOAL_FILE" ]]; then
    say "MISSING: no session goal at ${_GOAL_FILE}"
    print_rebaseline_command
    exit 0
fi

if [[ ! -r "$_GOAL_FILE" ]]; then
    # Internal error: the file is there and cannot be read. Full paths for both
    # the artifact and the hook, per the hook's own contract.
    say "INTERNAL ERROR: ${_GOAL_FILE} exists but is not readable."
    say "  Hook: ${_HOOK_PATH}"
    exit 3
fi

# --------------------------------------------------------------------------- #
# state_as_of -> epoch
# --------------------------------------------------------------------------- #
# Accepts `state_as_of: <ts>` anywhere in the head of the file (YAML frontmatter
# or a body line), first match wins. A timestamp with an explicit offset or `Z`
# is honoured exactly; a naked timestamp is read as UTC.
_declared_ts="$(
    grep -m1 -iE '^[[:space:]]*[-*]?[[:space:]]*state_as_of[[:space:]]*:' "$_GOAL_FILE" 2>/dev/null \
        | sed -E 's/^[^:]*:[[:space:]]*//; s/^["'"'"']//; s/["'"'"'][[:space:]]*$//; s/[[:space:]]*$//'
)"

# Prints epoch seconds for a UTC wall-clock string "YYYY-MM-DD HH:MM:SS".
# Handles GNU date (Linux/CI) and BSD date (macOS) without probing `uname`.
_wallclock_utc_to_epoch() {
    local wc="$1" out
    out="$(date -u -d "$wc UTC" +%s 2>/dev/null)" && [[ -n "$out" ]] && { printf '%s' "$out"; return 0; }
    out="$(date -u -j -f '%Y-%m-%d %H:%M:%S' "$wc" +%s 2>/dev/null)" && [[ -n "$out" ]] && { printf '%s' "$out"; return 0; }
    return 1
}

# Prints epoch seconds for an ISO-8601-ish timestamp, or returns 1.
_iso_to_epoch() {
    local raw="${1//T/ }" wall rest sign hh mm offset base
    [[ ${#raw} -lt 10 ]] && return 1

    if [[ ${#raw} -ge 19 ]]; then
        wall="${raw:0:19}"
        rest="${raw:19}"
    else
        wall="${raw:0:10} 00:00:00"
        rest="${raw:10}"
        # OMN-20661: a date-only value covers its whole UTC day, so age runs from its end.
        [[ ${#raw} -eq 10 ]] && wall="$raw 23:59:59"
    fi
    [[ "$wall" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\ [0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || return 1

    base="$(_wallclock_utc_to_epoch "$wall")" || return 1

    # Offset: "", "Z", "+HH:MM", "-HHMM", possibly after fractional seconds.
    [[ "$rest" =~ ^\.[0-9]+(.*)$ ]] && rest="${BASH_REMATCH[1]}"
    [[ "$rest" =~ ^[[:space:]]*(.*)$ ]] && rest="${BASH_REMATCH[1]}"
    offset=0
    if [[ "$rest" =~ ^([+-])([0-9]{2}):?([0-9]{2})$ ]]; then
        sign="${BASH_REMATCH[1]}"
        hh="${BASH_REMATCH[2]}"
        mm="${BASH_REMATCH[3]}"
        offset=$(( (10#$hh * 3600) + (10#$mm * 60) ))
        [[ "$sign" == "-" ]] && offset=$(( -offset ))
    fi

    printf '%s' $(( base - offset ))
}

_now_epoch="$(date -u +%s)"
_goal_epoch=""
_ts_label=""
_ts_source=""

if [[ -n "$_declared_ts" ]]; then
    if _goal_epoch="$(_iso_to_epoch "$_declared_ts")" && [[ -n "$_goal_epoch" ]]; then
        _ts_label="$_declared_ts"
        [[ ${#_declared_ts} -eq 10 ]] && _ts_label+=" (date only: age measured from the end of that UTC day)"
        _ts_source="declared"
    fi
fi

if [[ -z "$_goal_epoch" ]]; then
    # No parseable `state_as_of`. Fall back to mtime and SAY SO -- an unlabelled
    # fallback would report file-touch time as if the goal itself were that
    # fresh, which is the failure this whole hook exists to prevent.
    _goal_epoch="$(date -u -r "$_GOAL_FILE" +%s 2>/dev/null || stat -c %Y "$_GOAL_FILE" 2>/dev/null || echo "")"
    if [[ -n "$_declared_ts" ]]; then
        _ts_source="unparsable"
        _ts_label="$_declared_ts"
    else
        _ts_source="absent"
        _ts_label=""
    fi
fi

# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
_stale=0
if [[ -n "$_goal_epoch" ]]; then
    _age_secs=$(( _now_epoch - _goal_epoch ))
    (( _age_secs < 0 )) && _age_secs=0
    _age_hours=$(( _age_secs / 3600 ))
    _age_mins=$(( (_age_secs % 3600) / 60 ))
    (( _age_secs > _STALE_HOURS * 3600 )) && _stale=1

    case "$_ts_source" in
        declared)
            say "state_as_of ${_ts_label} — age ${_age_hours}h${_age_mins}m"
            ;;
        unparsable)
            say "state_as_of ${_ts_label} is unparsable — age ${_age_hours}h${_age_mins}m from file mtime"
            ;;
        *)
            say "no state_as_of line — age ${_age_hours}h${_age_mins}m from file mtime"
            ;;
    esac
else
    # Neither a parseable state_as_of nor a readable mtime: age is unknown, so
    # treat it as stale. An unknown age must never render as fresh.
    _stale=1
    say "age UNKNOWN (no parseable state_as_of, no readable mtime) — treating as stale"
fi

say "source: ${_GOAL_FILE}"
(( _SS_COMPACT )) && { say "GOAL.md age ${_age_hours:-UNKNOWN}${_age_hours:+h${_age_mins}m}: stale, not the source; the live state above is."; exit 0; }

# --------------------------------------------------------------------------- #
# Dropped work -- the four sections nobody is driving (OMN-18954)
# --------------------------------------------------------------------------- #
# Printed as its own block rather than left to the raw head dump below: the
# dump is positional and truncates, so a header that grows by one line would
# silently drop a count. Grepping the keys by name survives that.
#
# An ABSENT block is printed, not skipped. A goal file written by a run whose
# DroppedWork phase produced nothing looks identical to one written before the
# sections existed, and both look identical to a clean zero -- which is the
# exact failure class these sections were added to close.
_dropped_found=0
for _key in "${_DROPPED_KEYS[@]}"; do
    _line="$(
        grep -m1 -E "^[[:space:]]*[-*]?[[:space:]]*${_key}[[:space:]]*:" "$_GOAL_FILE" 2>/dev/null \
            | sed -E 's/^[[:space:]]*[-*]?[[:space:]]*//; s/[[:space:]]*$//'
    )"
    if [[ -n "$_line" ]]; then
        if (( _dropped_found == 0 )); then
            say "--- dropped work (nobody is driving these) ---"
        fi
        _dropped_found=$(( _dropped_found + 1 ))
        printf '  %s\n' "$_line"
    fi
done
if (( _dropped_found == 0 )); then
    say "dropped work: NO COUNTS in this goal file — it predates the four sections, or the run that wrote it produced none."
fi

_total_lines="$(wc -l <"$_GOAL_FILE" 2>/dev/null | tr -d '[:space:]')"
[[ -z "$_total_lines" ]] && _total_lines=0

if (( _total_lines > _GOAL_ROWS )); then
    say "--- goal (first ${_GOAL_ROWS} of ${_total_lines} lines) ---"
else
    say "--- goal (${_total_lines} lines) ---"
fi
while IFS= read -r _line || [[ -n "$_line" ]]; do
    printf '  %s\n' "$_line"
done < <(head -n "$_GOAL_ROWS" "$_GOAL_FILE" 2>/dev/null)
if (( _total_lines > _GOAL_ROWS )); then
    say "--- truncated; read ${_GOAL_FILE} for the rest ---"
else
    say "--- end ---"
fi

if (( _stale == 1 )); then
    say "STALE: older than ${_STALE_HOURS}h. This goal predates today's ground state."
    # WHY it is stale, when the tick knows. On 2026-09-20 all three morning
    # timers died on a session limit and the only durable record was a receipt
    # journal nothing read; the staleness showed and the cause did not. A stale
    # goal with no cause sends the reader to re-run a workflow that will fail
    # the same way.
    if [[ -n "${OMNI_HOME:-}" && -r "${OMNI_HOME}/${_TICK_NOTICE_REL}" ]]; then
        _fail_phase="$(_json_field phase "${OMNI_HOME}/${_TICK_NOTICE_REL}")"
        _fail_ts="$(_json_field ts "${OMNI_HOME}/${_TICK_NOTICE_REL}")"
        _fail_first="$(_json_field first_line "${OMNI_HOME}/${_TICK_NOTICE_REL}")"
        say "  last tick outcome: ${_fail_phase:-unreported} at ${_fail_ts:-unknown} — ${_fail_first:-no cause recorded}"
    elif [[ -z "${OMNI_HOME:-}" ]]; then
        say "  last tick outcome: UNRESOLVED — OMNI_HOME is unset, so ${_TICK_NOTICE_REL} cannot be located. No default is applied."
    else
        # No failure notice means the tick did not fail, not that it missed its fire (OMN-17195: it fired daily while this clone sat 291 commits behind origin). Local refs only.
        say "  last tick outcome: no failure notice on disk — the tick ran. This clone is behind origin by $(git -C "$_KB_ROOT" rev-list --count 'HEAD..@{u}' 2>/dev/null || echo UNREADABLE) commit(s): above 0, a merged goal update never reached it, so run converge-canonical-clone.sh on it (never a hand checkout); at 0, the goal PR is open and unmerged or the tick did not fire."
    fi

    # A pending re-fire changes what the reader should DO. Printed after the
    # cause and before the re-baseline command, because the command below is
    # the right action when nothing is coming and the wrong one when a
    # re-fire is minutes away.
    if [[ -n "${OMNI_HOME:-}" && -r "${OMNI_HOME}/${_TICK_DEFERRAL_REL}" ]]; then
        _refire_at="$(_json_field refire_at "${OMNI_HOME}/${_TICK_DEFERRAL_REL}")"
        say "  a re-fire IS scheduled for ${_refire_at:-an unrecorded time} — the tick deferred itself to the reset its refusal announced. Re-baseline by hand only if you need the goal before then."
    fi
    print_rebaseline_command
fi

exit 0

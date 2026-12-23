#!/bin/bash
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# Bounded, loud, never-stopping hook emit (OMN-20110).
#
# On 2026-09-29 the operator Mac ran out of processes: every emitting hook
# forked its emitter into the background and disowned it, the emitters hung
# in a whole-journal directory scan, and ten thousand of them were orphaned
# to ppid 1 with nothing reporting it. Operator ruling, the same day: a hook
# may not fail silently.
#
# onex_emit_bounded runs one emit through hook_emit_bounded.py, which gives it
# its own process group and a time budget (ONEX_HOOK_EMIT_BUDGET_S, default
# 180s), SIGKILLs the whole group on a miss, prints one warning line naming the
# cause in the hook log, and raises one operator alarm per failure episode
# through alert-channel.sh.
#
# DETACHED (operator 2026-12-20 ~17:20Z: "There's no reason it needs to be 30
# seconds since it's completely asynchronous anyway"): the hook does not wait
# for the emit. onex_emit_bounded copies its stdin to a private file, starts
# the bounded runner as a detached job whose output goes to the hook log, and
# returns at once. The emit is still bounded (the runner kills its group at
# the budget), a miss is still one warning line in the hook log and one
# operator alarm per episode, and nothing is left unbounded, so this is not
# the disowned-and-unreported emitter of 2026-09-29. The emits of one hook run
# one after the other, in the order the hook made them: a content record reads
# the turn the metadata append just stamped. ONEX_HOOK_EMIT_SYNC=1 runs the
# emit in the foreground instead (the hook tests use it, to read the journal
# the moment the hook returns).
#
# Telemetry capture never stops work (2026-12-19): onex_emit_bounded returns
# 0 whatever the emit did, so the hook goes on and the tool call or the
# session it observes is never failed or ended by it. Before this, a miss
# exited 2, the blocking exit, and an emit writer stalled in disk wait on a
# loaded Mac ended the workflow worker whose tool call it was capturing.
#
# Usage:
#   onex_emit_bounded <label> <cmd> [args...]
#   printf '%s' "$INPUT" | onex_emit_bounded <label> <cmd> ...
#
# Requires PYTHON_CMD. Uses HOOKS_LIB and LOG_FILE when set.

onex_emit_bounded() {
    local label="$1" log="${LOG_FILE:-/dev/null}" lib_dir="${HOOKS_LIB:-}" runner prev inp n=0 tok=$RANDOM$RANDOM chain="${TMPDIR:-/tmp}/onex-emit-chain.$$"; shift
    [[ -n "$lib_dir" ]] || lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || lib_dir=""
    runner="${lib_dir}/hook_emit_bounded.py"
    [[ -n "${PYTHON_CMD:-}" && -f "$runner" ]] || {
        echo "WARNING: hook emit '${label}' cannot run: PYTHON_CMD='${PYTHON_CMD:-}' runner='${runner}'; the event was DROPPED and the tool call continues (OMN-20110)" >&2
        return 0
    }
    [[ "${ONEX_HOOK_EMIT_SYNC:-}" == "1" ]] && { "$PYTHON_CMD" "$runner" --label "$label" --log "$log" -- "$@" || true; return 0; }
    prev="$(cat "$chain" 2>/dev/null)"; inp="$(mktemp "${TMPDIR:-/tmp}/onex-emit-input.XXXXXX")"; cat >"$inp"
    ( while [[ -n "${prev% *}" ]] && kill -0 "${prev% *}" 2>/dev/null && (( n++ < 1000 )); do sleep 0.2; done
      "$PYTHON_CMD" "$runner" --label "$label" --log "$log" -- "$@" <"$inp" || true
      rm -f "$inp"; [[ "$(cat "$chain" 2>/dev/null)" == *" $tok" ]] && rm -f "$chain"; (( RANDOM % 50 )) || find "${chain%/*}" -maxdepth 1 -name 'onex-emit-chain.*' -mmin +60 -delete 2>/dev/null ) >>"$log" 2>&1 </dev/null &
    printf '%s %s' "$!" "$tok" >"$chain"; disown "$!" 2>/dev/null || true
}

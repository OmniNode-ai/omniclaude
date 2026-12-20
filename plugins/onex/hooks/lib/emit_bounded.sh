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
# onex_emit_bounded runs one emit in the FOREGROUND through
# hook_emit_bounded.py, which gives it its own process group and a time
# budget (ONEX_HOOK_EMIT_BUDGET_S, default 30s), SIGKILLs the whole group on a
# miss, prints one warning line naming the cause on stderr and in the hook
# log, and raises one operator alarm per failure episode through
# alert-channel.sh.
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
    local label="$1"
    shift
    local lib_dir="${HOOKS_LIB:-}"
    if [[ -z "$lib_dir" ]]; then
        lib_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || lib_dir=""
    fi
    local runner="${lib_dir}/hook_emit_bounded.py"
    if [[ -z "${PYTHON_CMD:-}" || ! -f "$runner" ]]; then
        echo "WARNING: hook emit '${label}' cannot run: PYTHON_CMD='${PYTHON_CMD:-}' runner='${runner}'; the event was DROPPED and the tool call continues (OMN-20110)" >&2
        return 0
    fi
    "$PYTHON_CMD" "$runner" --label "$label" --log "${LOG_FILE:-/dev/null}" -- "$@" || true
    return 0
}

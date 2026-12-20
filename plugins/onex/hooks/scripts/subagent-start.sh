#!/bin/bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# SubagentStart Hook — inject compact ONEX conventions into every spawned agent
# OMN-7020 / OMN-5130: Platform-agnostic context injection for team workers
# Performance target: <50ms execution time
#
# =============================================================================
# Claude Code SubagentStart JSON Schema
# =============================================================================
# Input (stdin):
# {
#   "session_id": "abc123",
#   "agent_name": "worker-1",
#   "team_name": "test-team",
#   "parent_session_id": "parent-session"
# }
#
# Output (stdout):
# {
#   "hookSpecificOutput": {
#     "additionalContext": "## ONEX Conventions ..."
#   }
# }
# =============================================================================
set -euo pipefail

TOOL_INFO=$(cat)

# OMN-22880: scoped to OmniNode repos (no output, no marker elsewhere).
. "${BASH_SOURCE[0]%/*}/../lib/repo_guard.sh" 2>/dev/null || true
! declare -F is_omninode_repo >/dev/null || is_omninode_repo || exit 0

# --- Sub-agent session marker [OMN-9140] ---
# Task()-spawned sub-agents get a distinct session_id. Record it so the
# delegation counter (post-tool-delegation-counter.sh) can short-circuit pass —
# sub-agents cannot call Agent() to satisfy the delegation rule and would
# otherwise recursive-block after a handful of tool calls.
if command -v jq >/dev/null 2>&1; then
    _SA_SESSION_ID=$(printf '%s' "$TOOL_INFO" | jq -r '.session_id // .sessionId // ""' 2>/dev/null || echo "")
    _SA_PARENT_ID=$(printf '%s' "$TOOL_INFO" | jq -r '.parent_session_id // .parentSessionId // ""' 2>/dev/null || echo "")
    if [[ -n "$_SA_SESSION_ID" ]]; then
        _SA_MARKER_DIR="${ONEX_STATE_DIR:-${HOME}/.onex_state}/hooks/subagent-sessions"
        mkdir -p "$_SA_MARKER_DIR" 2>/dev/null || true
        printf '{"session_id":"%s","parent_session_id":"%s","timestamp":"%s"}\n' \
            "$_SA_SESSION_ID" "$_SA_PARENT_ID" "$(date -u +%FT%TZ)" \
            > "${_SA_MARKER_DIR}/${_SA_SESSION_ID}.marker" 2>/dev/null || true
        unset _SA_MARKER_DIR
    fi
    unset _SA_SESSION_ID _SA_PARENT_ID
fi

# Build compact conventions bundle (~50 lines, high-signal)
CONVENTIONS="## ONEX Conventions (injected by SubagentStart)

### Architecture
- Node types: Effect/Compute/Reducer/Orchestrator
- Naming: Node<Name><Type>, Model prefix, Enum prefix, always Pydantic BaseModel
- Contracts: YAML source of truth; handlers read from contract; never hardcode topics
- Topics: onex.{cmd|evt}.{service}.{event}.v{N}
- All config from Infisical or env vars — never hardcode connection strings

### Code Standards
- Python 3.12+, uv for all commands (uv run pytest, uv run mypy, uv run ruff)
- PEP 604 unions: X | Y (not Optional[X] or Union[X, Y])
- No datetime.now() defaults, no @dataclass, no backwards compat shims

### Testing & Quality
- Pre-commit hooks must pass; never use --no-verify
- mypy --strict target; ruff for linting/formatting

### Lane reads (OMN-22880: each refusal below teaches one shape; this is the whole rule)
- No git fetch, git pull, git ls-remote or git remote update against GitHub. Read origin/<branch> as it is; for a merge from the last minutes or a PR head branch run: python3 \$OMNI_HOME/omniclaude/plugins/onex/hooks/lib/canonical_clone_sync.py refresh OmniNode-ai/<repo> --branch <branch> --wait, then git -C <worktree> show origin/<branch>:<path>
- No gh/GitHub MCP reads (gh pr view|list|checks, gh api, curl). python3 \"\$OMNI_PLUGIN_ROOT\"/skills/merge-drain/scripts/pr_state_local.py --pr OmniNode-ai/<repo>#<n>; onex scm pr-view|pr-checks|pr-list <owner>/<repo>#<n>; onex scm job-log <owner>/<repo> --job-id <id>; writes go through onex scm pr-create|pr-edit|pr-ready|pr-comment; a bare gh write is refused from a lane; files: git -C \"\$OMNI_HOME/<repo>\" show origin/<base>:<path>
- Worktrees only under \$OMNI_HOME/omni_worktrees/<ticket>/<repo>, one literal absolute command: git -C \"\$OMNI_HOME/<repo>\" worktree add \"\$OMNI_HOME/omni_worktrees/<ticket>/<repo>\" -b <branch> <sha>; never redefine OMNI_HOME, never commit, checkout, stash, reset or merge inside a canonical clone
- Heavy runs (more than one focused test file, a build, lint or mypy over a tree) go to the lab, not this host: python3 \"\$OMNI_PLUGIN_ROOT\"/scripts/onex_lab_run.py --lane <lane> --repo <repo> --sha <sha> -- <command>; it refuses above 0.75 load per core (exit 75: report it, never run the command here); a single test file still runs on the host
- A path argument of git checkout, git restore, git worktree add, pytest or mypy is a literal path and never a shell variable: the guards do not expand \$VAR, \$(...) or loop variables, and refuse what they cannot resolve

### Safety
- Never disable safety guardrails (pre-commit, CI gates, review requirements)
- Never write to ~/.claude/ — state goes in omni_home/.onex_state/
- Two-strike diagnosis: after 2 failed fixes, write diagnosis doc before continuing"

# Emit JSON with additionalContext
echo "$TOOL_INFO" | jq --arg ctx "$CONVENTIONS" \
  '{hookSpecificOutput: {hookEventName: "SubagentStart", additionalContext: $ctx}}'
exit 0

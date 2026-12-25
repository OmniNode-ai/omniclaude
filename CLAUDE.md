# CLAUDE.md

> **Python**: 3.12+ | **Plugin**: Claude Code hooks/agents | **Shared standards**: `~/.claude/CLAUDE.md` (Python, uv, Git, testing, infra config). Workspace-wide rules — worktrees, PR CI requirements, merge policy, repo layering, `.200` push rule — live in `omni_home/CLAUDE.md` and are not repeated here.

---

## First time on a new Mac / after a session reset

Restore session crons (merge-sweep, dispatch-engine, overseer-verify):

```bash
bash omniclaude/scripts/setup-session-crons.sh
```

Then paste the printed one-liner into the Claude Code session.

---

## Hook registration state (read before assuming hooks fire)

`plugins/onex/hooks/hooks.json` is the single registration surface. Current state is the
OMN-13244 measurement baseline **with carve-outs** — every context-injection/measurement hook
stays DISABLED; the only registered hooks are:

- PreToolUse: `pre_tool_use_done_flip_guard.sh` (OMN-13856 Done-flip durable-evidence guard), `pre_tool_use_worktree_guard.sh` (OMN-14330 worktree canonical-root guard), `pre_tool_use_agent_model_guard.sh` (matcher `^(Workflow|Agent)$`, OMN-17499 background-agent model guard — see below; registered **ahead of** the lane-open recorder so a refused dispatch never writes a phantom OPEN lane record), `pre_tool_use_lane_open.sh` (matcher `^(Task|Agent|Workflow)$`, OMN-16471 — writes a durable OPEN lane record at the dispatch seam. A pure **observer**: always exits 0 and always emits nothing, so it can neither refuse a dispatch nor inject context into the launching turn), `pre_tool_use_lane_liveness_guard.sh` (OMN-16478 lane-liveness guard, matcher `^SendMessage$` — refuses a bare harness ref used as an address, and blocks a message declaring another lane dead or authorizing a takeover of its work unless `lane_liveness.py` independently returns `DEAD`. `UNREACHABLE` is a distinct verdict that blocks as hard as `ALIVE`: a lane you cannot reach may be mid-push. Closes friction F-10, where a lane was declared dead and its in-flight OMN-16432 push nearly taken over while it was alive), and `pre_tool_use_actor_line_guard.sh` (matcher `^mcp__linear-server__(save_comment|save_diff_comment)$`, OMN-13856 item 4 — refuses an agent-posted Linear comment or diff-review comment whose body does not open with a well-formed actor line, `actor: <lane or agent> (<model>)`; a shape check, not a truth check, same posture as the rule-18 OPERATOR-CONSENT ledger-row guard. Does not cover Codex CLI's own Linear tool calls or any script calling the Linear API directly — see `actor_line_guard.py`'s module docstring)
- PreToolUse (matcher `^(Bash|mcp__.*[Gg]it[Hh]ub.*)$`): `pre_tool_use_bash_guards.sh`, the one entrypoint for the seven Bash guards. Ahead of them it runs the lane GitHub read check (OMN-20916, RULING 2026-10-10T18:17:36Z): a call that could read GitHub around the gh shim (a GitHub MCP tool, a command naming `api.github.com`, a `gh` run by its path) goes to `node_lane_github_read_guard_effect`, which refuses a read from a lane and names the local reader (`pr_state_local.py`, the canonical clones, pr-state-observed). A lane is an `ONEX_LANE`/agent/Codex env marker, a subagent call (`agent_id`) or a headless (`sdk-*`) entrypoint, never in lite mode; the operator's interactive session and every write pass. A GitHub MCP call runs that check alone and never reaches the seven Bash guards. The same entrypoint also takes the Linear write tools (OMN-27989): a lane's direct write is refused by `node_linear_effect`'s write guard, which names the `onex ticket` verb, and the operator's interactive session passes
- SubagentStart: `subagent-start.sh` (OMN-22880 — injects one lane-reads block into every spawned subagent: no git fetch/pull/ls-remote against GitHub, no gh or GitHub MCP reads, worktrees only under `$OMNI_HOME/omni_worktrees/<ticket>/<repo>`, each with its replacement route; scoped by `is_omninode_repo`, observer, always exits 0), registered ahead of the capture observer
- PostToolUse (matcher `Bash`): `post_tool_use_secret_redact_guard.sh` (OMN-16277 — masks secret-shaped patterns in raw Bash `tool_response` text via `hookSpecificOutput.updatedToolOutput` before it lands in the transcript; two-strike fix for the 2026-08-19 kubectl-jsonpath `clientSecret` leak + `env|grep`-sed-gap Postgres-URL leak. Runs on every Bash call unconditionally — no size/command-type/exit-code gate, unlike the on-disk-but-unregistered token-budget backstop `post_tool_use_output_suppressor.sh`/OMN-13089, which this hook's wire protocol was modeled on)
- SubagentStop: `subagent_stop_secret_leak_guard.sh` (OMN-15062), `subagent_stop_report_contract_guard.sh` (OMN-15213 golden-chain report-contract guard — bare-Done-class final returns block the lane RED), and `subagent_stop_lane_termination_guard.sh` (OMN-16471 lane-death guard — classifies *how* the lane ended from transcript evidence and writes the terminal half of the lane record)

**Lane deaths (OMN-16471).** The report-contract guard checks whether a final return *looks like a report*; it never asks whether the lane did any work, and its documented fail posture on a lane with no extractable final message is ALLOW. Friction F-09 measured the consequence: `verify-build-drive` terminated at 0 tool calls / 285 ms — the mandated adversarial verify of a 7-agent build drive never ran, and the workflow scored the stage as complete. The lane-termination guard computes tool-call count and wall duration (facts a dying lane cannot author) plus the F-09 death signatures, and assigns a terminal state: `DIED_ZERO_WORK`, `DIED_USAGE_LIMIT`, `DIED_AUTH_FAILED`, `DIED_API_ERROR`, `NOT_RESUMABLE`, or `COMPLETED`. Explicit signatures outrank the zero-work heuristic because they explain it. Every state is written to a durable record under `$ONEX_STATE_DIR/hooks/lanes/`; `plugins/onex/hooks/scripts/onex-lane-reconcile.sh` reconciles those records and **exits 1** when any lane failed — including a dispatched lane that never reported a terminal state at all, which is a failure and not a pending. `DIED_ZERO_WORK` blocks once (a forced continuation is a free retry for a lane that did nothing); every other death class allows, because the lane is already gone and only the record can carry the signal.

**Lane-name attribution at close time (OMN-18690).** `SubagentStop` carries no `tool_input`, so the closer used to fall through to `agent_id` — the harness spells a named teammate's id as `a` + the lane name + `-` + 16 hex — which matches no OPEN record by name, sending every death to a synthetic `unattributed-*` id while the real dispatch record aged into `died_no_terminal`. One lane, two failure rows, neither carrying its tickets. The guard now reads the dispatch-time name off the harness's own `agent-<agent id>.meta.json` sidecar beside the transcript (`name`, then `agentType`, then `description` — the same precedence `extract_lane_name` uses at dispatch), and `lane_registry` additionally matches the name an agent id *spells* against names already recorded. Both are lookups against recorded truth: an id naming no open lane still falls through to `unattributed-*`, which is why neither can close the wrong record. Historical pairs are repaired by `plugins/onex/hooks/scripts/onex-lane-pair-reconcile.sh` — dry-run by default, and it **appends** a resolution to `$ONEX_STATE_DIR/hooks/lanes/resolutions.jsonl` that `reconcile` applies as a read-time overlay. It never edits a lane record: those are governed evidence, and a repair that rewrote them would be indistinguishable from the corruption it repairs. It also refuses to resolve an open record still inside its TTL, because a twin can be written at a usage-limit pause the lane later resumes from.

**Failure posture (OMN-17427).** Claude Code 2.1.295 added the hook handler setting `onFailure: "block"`: a hook that cannot start, times out, or exits with a code the harness does not read as a verdict blocks the action instead of letting it through (the default, spelt `"continue"`, lets it through). Every PreToolUse **guard** that refuses an unsafe action carries it — the Done-flip guard, the ticket-creation gate, the Bash guards entrypoint (worktree, PR-ownership, credential-rotation, git-stash, shared-tree git, PR-body-stamp and prose-sink gates), the background-agent model guard, the lane-liveness guard, the overseer foreground-block guard and the Linear actor-line guard — and **no observer does**: the lane-open recorder, the Skill-started and all-hooks capture, and every PostToolUse/SubagentStop/Stop/Session* hook stay fail-open so a broken recorder never stops work. PostToolUse and SubagentStop enforcement hooks are deliberately not included (the action has already run; a SubagentStop block forces a continuation loop) and each declares why in `on_failure_reason`. The declaration is `on_failure: block|open` per entry in `plugins/onex/hooks/contracts/hook_inventory.yaml`; `hook-inventory-gate` fails on `GUARD_FAILS_OPEN`, `OBSERVER_FAILS_CLOSED`, `ON_FAILURE_MISMATCH` and `ON_FAILURE_UNKNOWN_VALUE`, and `tests/hooks/test_hooks_baseline_omn_13244.py` pins the seven guard commands as literals so editing the inventory and `hooks.json` together cannot drop one. A guard that exits anything but 0 or 2 on a normal path now blocks — keep guard pass paths at exit 0. The `Plugin Validate (OMN-17427)` CI job (and the `claude-plugin-validate` pre-commit hook) run `claude plugin validate` over every plugin and marketplace manifest with the CLI pinned in `ci.yml`'s `CLAUDE_CODE_VERSION`; `claude plugin test` (hooks-module `*.test.ts` only) and `claude plugin eval` (`evals/` only) are not wired because no plugin here has either.

A SubagentStop hook that emits output on its **pass** path becomes the end-of-turn
notification the agent replies to, and that short reply is captured as the lane's final
return, clobbering the real report 1-2 turns earlier (OMN-15213, reproduced 3/5 and 3/3).
Non-blocking SubagentStop verdicts must therefore stay silent — never add a "clean"
`additionalContext`. The PostToolUse guard above follows the same silence-on-pass
discipline for a different reason: plain PostToolUse stdout is debug-log-only and a
non-empty emission there is schema-rejected as `updatedToolOutput` unless it matches the
exact envelope shape (OMN-13090 probe), so a "clean" emission would be worse than useless.

All other hook scripts (`plugins/onex/hooks/scripts/`) and handler modules
(`plugins/onex/hooks/lib/`) remain on disk; re-registration is a pure config change.
Verify live: `jq '.hooks' plugins/onex/hooks/hooks.json`.

### Ticket creation by an in-session helper

A lane's direct Linear tool write, a helper's included, is refused (OMN-27989);
helpers create through `onex ticket create`. The creation gate's own rules are:

A helper can submit its owning session's prepared Linear create while that
session's registered lane holds an open CLAIM. The harness must supply the
helper's `agent_id`, its sidecar identity and the exact parent `session_id`.
The description stamp does not establish authority.

The guard resolves identity in this order:

1. A declared `ONEX_LANE` or `ONEX_REMOTE_LANE` names the lane.
2. Otherwise, a helper's harness sidecar names a lane with its own open CLAIM.
3. Otherwise, an interactive session helper can use its exact parent session's
   registered lane, provided that lane holds an open CLAIM.

The parent registry is `lane-liveness-sessions.json` under
`OMNI_LANE_LIVENESS_STATE_DIR`, then `OMNI_SESSION_START_STATE_DIR`, then
`~/.local/state/omni/session-start`. An unreadable or malformed registry, an
unrelated session binding, a missing sidecar or a missing or closed parent CLAIM
cannot authorize the helper. Headless entrypoints and node callers cannot
borrow parent authority.

The create still needs the intake label, a first-line stamp naming the resolved
lane, an available daily budget, a parent and a Gate binding. A create that sets
a project is refused. A stamp naming another claimed lane is also refused.

An admitted parent-authorized create records `lane`, `helper`,
`parent_session_id` and `lane_source: parent-session+claim` in the intake row.
A refused create spends no intake budget.

Run the documented paths through the real guard and the registered shell hook:

```bash
PYTHONDONTWRITEBYTECODE=1 uv run pytest tests/hooks/test_ticket_creation_guard_lane_intake.py -q --no-cov -k 'session_helper or headless_session_cannot or node_cannot_borrow'
```

### Background-agent model guard (OMN-17499)

**The rule: every background agent names its own model.** A `Workflow` dispatch is refused
unless *every* `agent()` call in the script carries an explicit `model:` whose value is a
quoted string literal in the allowlist. An `Agent` dispatch is refused unless it carries an
allowed `model`, and `subagent_type: "fork"` is refused outright — a fork resumes the parent
conversation and therefore always inherits the parent's model, so no value of `model` can make
the choice explicit.

**Why it is a hook and not a validator.** Workflow scripts live under
`~/.claude/projects/<project>/workflows/scripts/` and are in **no repository**, so no
pre-commit hook and no repo CI job ever sees them. On 2026-09-01 one session dispatched 41
workflow scripts whose `agent()` calls omitted `model:`; every one inherited the parent
session's model, which is banned for background work. The control in place was a memory entry,
and it failed 41 times silently in that single session — 131 `agent()` call sites across 101
scripts, 38 with no explicit model on a structural re-count, a 29 percent miss rate that
surfaced only in a forensics pass hours later. The dispatch seam is the only place the
omission is observable before the cost is paid.

**Allowlist file**: `plugins/onex/hooks/config/agent_model_allowlist.json` — ships `fable`,
`haiku`, `opus`, `sonnet`. Haiku joined by RULING 2026-11-16T19:43:11Z (OMN-24977) and only for band
B1 of the routing contract: the list says which models may run at all, the contract says where. It is JSON, not YAML like its neighbours, on purpose: the checker sits on a
fail-closed path and must parse its own policy with the standard library alone, or a missing
PyYAML would refuse every dispatch on the machine. There is deliberately **no `inherit`
entry** — an inherited model is the defect, so no spelling of it passes.

**Mask bit**: `PRE_TOOL_AGENT_DISPATCH_GATE` (`0x80000000`, ordinal 31). Disable with
`onex hooks disable PRE_TOOL_AGENT_DISPATCH_GATE`. It borrows that bit rather than minting its
own: `EnumHookBit` lives in `omnibase_core`, all 60 default-mask ordinals are allocated, 60–62
are the disabled-by-default trio, and bit-governance rule 7 forbids ordinal 63
outright (it is the sign bit of a signed 64-bit integer), so a new bit is a cross-repo release
chain plus an architecture review. This is the same constraint and the same resolution
`pre_tool_use_pr_ownership_guard.sh` recorded for `BASH_GUARD`; the borrowed bit's contract
description is "Validates dispatch envelope before any `Agent()` call is made", and its own
script (`pre_tool_use_agent_dispatch_gate.sh`) is unregistered under the OMN-13244 baseline, so
nothing else is gated by it.

**What the parser guarantees (OMN-17499 follow-up).** The scan is structural, and the first
shipped revision's stated residual — "a regex literal the scanner does not tokenise ... yields an
unresolvable_call finding, it fails closed" — was **false**, so it is corrected here rather than
left standing. A regex is ordinary code to a scanner that cannot see it: `/^https?:\/\//` read
as a line comment and blanked the rest of its line (the `agent(` token with it), and `/[^'"]+/`
opened a "string" at the quote in the character class that ran until some later line's quote,
blanking every `agent(` in between. Both exited **0**. The claim held only when the
desynchronisation landed *inside* an argument list; when it landed before the call, the call
stopped existing. The guard now:

- tokenises regular-expression literals, with character classes and escapes, and classifies `/`
  the way a JavaScript lexer does (pattern in expression position, division after a value);
- refuses the **whole script** when the scan cannot be trusted — an ambiguous `/` after `)`, `]`
  or `}` whose two readings disagree about the rest of the file, an unterminated string,
  template or block comment. A desynchronised mask does not lose one construct, it reclassifies
  every byte after it, so the refusal is of the scan, not of the calls it happened to see;
- refuses a *reference* to the `agent` helper that is not a call (`const a = agent`, `[agent]`,
  a destructure) — a dispatch through an alias is invisible to a scanner looking for `agent(`;
- checks **both** `script` and `scriptPath` when a payload carries both. The shipped revision
  preferred the inline body and never opened the path, so a clean inline script was a cover for
  a dirty one on disk.

Calibrated against the live corpus of 1895 workflow scripts: the new refusals fire on **zero** of
them, and exactly one script's verdict changes — `pr-backlog-drain`, which the shipped revision
wrongly refused as `<unparsed>` because of a real `.replace(/'/g, '')`.

**Routing contract (OMN-17427).** A named model must also be a justified one. Every `agent()`
options object and every `Agent` input carries one line in its prompt or label:
`ROUTE: band=<B> score=<n> dims=S<s>A<a>R<r>V<v>N<n>C<c>J<j> dest=<d> model=<m> effort=<e>`.
The dimensions, bands (allowed models, efforts, timeout, max_concurrent) and hard floors
(R=3 or J=3 means band B4 or above) live in `plugins/onex/hooks/config/contract_agent_routing.yaml` (beside the allowlist, which keeps
only `allowed_models`), parsed by a strict in-module YAML-subset parser with the standard library only. A missing or unparsable ROUTE, a model or effort outside the band's
set, a score that is not the sum of its dims, a floor-triggered band below B4, and a band below
the one the score implies are all refused. Bands B0 and B1c dispatch no Claude agent, so an
`agent()` call carrying one is refused. **Band B1 allows model `haiku` only, at effort `low` or
`medium`** (score 0 to 4, low-score mechanical work: run one script and return its output, post a
given text, read a file and list fields); the band sets only the two efforts that mechanical work
needs (the lab harness admitted both; a retry on 2026-11-17 reached the account weekly-limit refusal again, so no completed haiku run at either effort is recorded). A haiku ROUTE in B2 and above is refused with
the band's own allowed models named ("band B3 allows only: sonnet"), and so is a haiku ROUTE whose
score implies B2 or above but claims B1.

**How to see a block.** Feed the hook a violating payload directly:

```bash
cat <<'PAYLOAD' | CLAUDE_PLUGIN_ROOT="$PWD/plugins/onex" CLAUDE_PROJECT_DIR="$PWD" \
  bash plugins/onex/hooks/scripts/pre_tool_use_agent_model_guard.sh; echo "exit=$?"
{"tool_name":"Workflow","tool_input":{"script":"await agent(`x`, { label: 'demo' })"}}
PAYLOAD
```

Exit 2 with a `{"decision": "block", ...}` payload naming every offending call — label, line,
reason — plus the one-line fix. A clean dispatch exits 0 and prints **nothing**: the Workflow
payload carries the whole script body, and echoing it back would copy every prompt into the
hook output stream. Anything the guard cannot evaluate (unparseable payload, missing decision
core, unreadable `scriptPath`, unresolvable interpreter, unreadable allowlist) also blocks —
an unverified model choice is refused, never assumed. Tools other than `Workflow`/`Agent`, and
non-OmniNode repos, are passed through untouched.


---

### Claude Code delegation switch (OMN-22498, OMN-23413)

A customer has one plugin: `onex@omninode-tools` (`plugins/onex-delegate`) carries the `delegate`
skill and the delegation prompt hook, and no hook code. `hooks/hooks.json` declares one
`UserPromptSubmit` command that runs `onex delegation-hook` from the installed `onex` (omnimarket
owns the handler) and stays quiet when `onex` is missing or too old. The `onex` release with that
command must be out before the plugin version that calls it. A plain `scripts/install-delegation.sh
--apply` registers nothing in Claude Code and removes an earlier install once, keeping the delegation
store.

A developer setup keeps `onex@omninode-tools-dev`, which has no delegation hook of its own, and
asks for one with `install-delegation.sh --apply --developer-hooks`. That registers the
`onex-delegation@onex-delegation-local` plugin, whose `turn.step` module (`src/index.ts`) calls
`pre_tool_use_delegation.sh`. Claude's subagents stay with Claude. Use `onex delegation on|off|status`.

- **One switch**: `onex hooks disable POST_SKILL_DELEGATION_ENFORCER` turns it off; with the bit off
  the runner passes every prompt to Claude unchanged. `onex delegation on --no-prompts` keeps
  the plugin installed but paused (`~/.onex/delegation.json`), with the same effect. The bit
  (`0x800`, ordinal 11) is **borrowed**, as Jake ruled on OMN-22498: no free `EnumHookBit` ordinal
  exists, the same reason as `PRE_TOOL_AGENT_DISPATCH_GATE` above. It is not the delegation hooks'
  own bit, and disabling it also turns off the delegation enforcer.
- **Developer install**: the installer writes `~/.omninode/delegation/hooks-delegation.json`. When it
  exists, neither the lite default nor the OmniNode-repo guard silences the hook; without it a
  plugin user keeps the lite no-op. ONEX installation/status checks verify the native
  interpreter binding and closure. Adapter failures leave the prompt with Claude.
- **Exit 2 is kept**: the script's subagents mode, no longer registered, clears `error-guard.sh`'s
  EXIT trap before `exit 2`, or the trap turns it into exit 0 and Claude Code runs the agent natively
  after delegating it. Keep that if the mode is ever registered again.
- Tests: `uv run pytest tests/unit/hooks/scripts/test_delegation_switch_omn22498.py
  tests/scripts/test_install_delegation_one_plugin_omn26620.py
  plugins/onex-delegate/tests -q`.

---

## Emergency: disable omniclaude hooks (kill-switch)

Two kill-switch spellings exist in the codebase — they are **not** interchangeable:

- `OMNICLAUDE_HOOKS_DISABLE=1` (or marker file: `touch ~/.claude/omniclaude-hooks-disabled`) — honored by the hook runtime daemon (`src/omniclaude/hook_runtime/server.py`) and the delegation counter/enforcer + skill-substitution-guard scripts, before any threshold logic runs. This is the escape hatch if the DELEGATION ENFORCER recursively blocks a session — no uninstall, no restart. Re-enable: `unset OMNICLAUDE_HOOKS_DISABLE; rm -f ~/.claude/omniclaude-hooks-disabled`.
- `OMNICLAUDE_HOOKS_DISABLED=1` (trailing D) — honored by most other standalone hook wrappers (ci-reminder, ruff, cost-accounting, trajectory, scope-gate, ...).

**Neither env switch covers the currently-registered security-carve-out guards**: the
worktree guard is gated only by the `ONEX_HOOKS_MASK` `WORKTREE_GUARD` bit;
both secret-leak guards (SubagentStop + the OMN-16277 PostToolUse Bash-output guard), and
the report-contract guard short-circuit only on lite mode / non-OmniNode repo (or, for the
PostToolUse guard, lite mode only — it is deliberately applicable to every repo, not gated
by `is_omninode_repo`, since a credential can leak in any tool's output). None of the
security-class guards participate in `ONEX_HOOKS_MASK` at all — a stale saved mask literal
must never silently disable a leak-prevention control. Read the specific script's header
before assuming a switch applies. The Done-flip guard always runs, regardless of cwd,
lite mode or hooks mask, and blocks on its own errors (OMN-20368). Task()-spawned sub-agents are independently exempt from
delegation thresholds via per-session markers under `$ONEX_STATE_DIR/hooks/subagent-sessions/`
(written by `subagent-start.sh`).

---

## Per-hook gating: ONEX_HOOKS_MASK

Hook wrappers read `ONEX_HOOKS_MASK` and exit silently (exit 0, no side effect) when their bit
is cleared. Bit positions: `EnumHookBit` in
`omnibase_core/src/omnibase_core/enums/enum_hook_bit.py`, which is the authority for both
name and ordinal; the bit-governance reference that records the allocation policy is not part
of this repository. Default is all bits on, recomputed from the current enum width.

- **Trap:** once a hex literal is saved to `~/.omnibase/.env` it is fixed — hooks added later are OFF for you. Run `onex hooks enable <NAME>` or delete the `ONEX_HOOKS_MASK` line to restore the all-on default.
- CLI: `onex hooks list | mask [--format dec|bin] | enable <NAME> | disable <NAME>` — reads/writes `~/.omnibase/.env` (or `OMNIBASE_ENV_FILE`). `disable` persists; `export ONEX_HOOKS_MASK=0x...` is session-only.
- **Append-only forever.** Never insert a bit mid-enum; removed hooks keep tombstone entries; renamed hooks append a new bit. Full policy: `omni_home/docs/plans/2026-04-24-hook-bitmask-enum.md` § Bit Governance Rules.
- Legacy `OMNICLAUDE_HOOK_<NAME>=0/1` per-hook env vars are a **no-op** (superseded by the mask). Do not add new ones.
- A malformed mask fails OPEN to the contract default — deliberate (hook continuity over broken config).

Precedence: kill-switch (where the script honors one) → mask bit → hook logic.

---

## Repo Boundaries

This repo owns Claude Code hooks, agent YAML definitions (`plugins/onex/agents/configs/`),
skills (`plugins/onex/skills/`), event emission through the hook-emit journal, context injection,
and agent routing. Intelligence processing → omniintelligence; ONEX runtime/contracts →
omnibase_core; deploy/infra → omnibase_infra. Full charter: knowledge-base `architecture/omniclaude-repo-charter.md`.

---

## Repository Invariants

**No backwards compatibility**: this repo has no external consumers. Schemas, APIs, and
interfaces change without deprecation periods.

| Invariant | Rationale |
|-----------|-----------|
| Hook scripts must **never block** on Kafka (the replacing and additive exceptions are under *Turn-holding*, below) | Blocking hooks freeze Claude Code UI |
| Only preview-safe data goes to `onex.evt.*` topics | Observability topics have broad access |
| Full prompts ride command topics only, and the table under *Command topics that carry full prompts* is the list | Access is the broker's per-topic ACL entry, not the topic family name |
| All event schemas are **frozen** (`frozen=True`, `extra="ignore"`, `from_attributes=True`) | Events are immutable after emission |
| `emitted_at` timestamps **explicitly injected** — no `datetime.now()` defaults | Deterministic testing |
| SessionStart must be **idempotent** | May be called multiple times on reconnect |
| Hooks exit 0 unless blocking is intentional | Non-zero exit blocks the tool/prompt; a failed journal emit blocks on purpose (OMN-20110) |
| Migration freeze is marker-driven (`.migration_freeze`, checked by `scripts/check_migration_freeze.sh --ci`) | No new schema migrations while the marker exists |

`prompt_preview` auto-redacts secrets (OpenAI/AWS/GitHub/Slack keys, PEM, Bearer tokens,
passwords in URLs) and caps at 100 chars.

### Turn-holding

The rule stays: a hook never blocks on Kafka, because a blocking hook freezes the Claude Code UI.
Three kinds of hook are told apart: one that replaces a turn-holding operation, one that only observes,
and one that is additive.

**Replacing.** Operator ruling 2026-10-02T11:28:23Z (lane=context-service-plan, decision D2 of the context
service plan), on holding the turn for remote work: "yes, for compact absolutely. the current compact
already does this." A hook that replaces an operation which already holds the turn (native compaction;
a foreground Agent call, which holds the turn for its whole native run) may hold it for that operation's
contracted deadline, with a fixed fallback when the deadline passes. It is equivalent to the operation it
replaces, and it adds no wait the operation did not already have.

**Observing.** A hook that only observes replaces nothing, so it adds work to an operation it does not
hold, and it never waits on Kafka. An observe-mode hook journals its command through the non-blocking
route and returns at once.

**Additive.** Operator ruling stamped 2026-10-02T14:58:44Z (decision D8, "OK let's go with your
recommendations"): an additive hook, one that injects a context package and replaces nothing, may wait on
the lab bus for its package within its profile's latency budget (`session_start` at most 5 s at p95,
`agent_spawn` at most 3 s, `per_prompt` at most 500 ms). When the budget runs out it injects nothing and
writes one journalled miss record. `per_prompt` is promoted only after its measured p95 is within 500 ms.
No additive hook waits without its budget.

The foreground, time-boxed journal emit and its fail-loud block are a separate rule, under *Failure
Modes*. They are not the authority for any of the above.

### Command topics that carry full prompts

The old rule ("Full prompts go only to `onex.cmd.omniintelligence.*`") was false: the delegation chain and
the ledger path also carry full text on other command families. This list is read from the content
transport audit (knowledge-base `beta/deep-dives/2026-10-15-content-transport-audit.md`, T0.6, sections
4.1 to 4.3 and 11.4), whose broker reads were taken on the dev lane on 2026-10-15. Access control is the
ACL entry per topic: "superuser only" means no ACL entry for any other principal, and the superuser
(the lab's one broker principal) is the one identity of every lab Kafka client. The `omniintelligence` family name
restricts nothing by itself. The broker authenticates each operator device and enforces ACLs, but no
consumer receives the producing principal, so there is no per-user read check downstream.

| Command topic | Carries | Access control as read |
|---|---|---|
| `onex.cmd.omniintelligence.content-captured.v1` | operator prompt, tool input and result, assistant reply (65,536-char chunks) | WRITE: 3 operator-device principals; READ and WRITE: the studio CLI principal; superuser only otherwise |
| `onex.cmd.omniintelligence.tool-content.v1` | 2,000-char preview of Read, Write, Edit content and Bash commands (0 records) | superuser only |
| `onex.cmd.omniintelligence.compliance-evaluate.v1` | text of the file just written, up to 32,768 bytes, no scrub (0 records) | superuser only |
| `onex.cmd.omnimarket.delegate-skill.v1` | full prompt and system prompt | WRITE: 4 operator-device principals, studio CLI, 2 lab principals; READ: the readback principal |
| `onex.cmd.omnibase-infra.delegation-request.v1` | full prompt, system prompt, context pack | READ: the readback principal; superuser only otherwise |
| `onex.cmd.omnibase-infra.delegation-routing-request.v1` | the whole delegation request: prompt, system prompt, context pack | READ: the readback principal |
| `onex.cmd.omnibase-infra.delegation-inference-request.v1` | full prompt with the context pack prepended, system prompt | superuser only |
| `onex.cmd.omnibase-infra.delegation-quality-gate-request.v1` | the full answer and the prompt as grounding source | superuser only |
| `onex.cmd.omnimarket.delegation-acceptance-judge-requested.v1` | `task_text` and `answer_text` (text fields not found in the sampled record) | superuser only |
| `onex.cmd.omnimarket.delegation-execute.v1` | prompt and system prompt (0 records) | superuser only |
| `onex.cmd.omnimarket.delegation-fanout-requested.v1` | `items[].prompt` (0 records) | superuser only |
| `onex.cmd.omnibase-infra.llm-inference-request.v1` | `messages` and optional `prompt` (0 records) | superuser only |
| `onex.cmd.omnibase-infra.remote-agent-invoke.v1` | free `payload` dict (0 records retained) | superuser only |
| `onex.cmd.omninode.routing-requested.v1` | the operator's request text (0 records) | superuser only |
| `onex.cmd.omnimarket.operator-capture-decision-requested.v1` | one operator message | topic absent from the broker; no ACL entry |
| `onex.cmd.omnimarket.work-ledger-append-requested.v1` | full ledger rows, including the operator's words on ruling and consent rows | writer topic `work-ledger-append-from-<principal>`: WRITE by its own principal only, studio CLI READ by prefix (the audit gives one reading for the pair) |
| `onex.cmd.omnimarket.work-ledger-emit.v1` | the full ledger row (0 records) | superuser only |
| `onex.cmd.omniclaude.delegate-task.v1` | skill request `args`, `prompt` among them (0 records; legacy stub) | superuser only |

Not covered by the table: the same audit reads full prompts and answers on `onex.evt.*` topics as well
(the delegation terminals, `inference-response.v1`, and, after the raw-capture ruling of 2026-10-15T04:24:42Z,
`onex.evt.omniclaude.hook-event.v1`), so the `evt` row above states the design target, not the measured
state. `onex.cmd.omnimarket.node-generation-requested.v1` (a context pack) and the `cloud_delegate`
payloads were not read by the audit.

### Naming conventions

Models: `Model` prefix, Pydantic `BaseModel`, `ConfigDict(frozen=True, extra="forbid")`
(event schemas use `extra="ignore"` per the invariant above). Enums: `Enum` prefix, `StrEnum`.
No `@dataclass`; no `str` literals for finite sets.

### Autonomous-mode rails (repo-specific)

- Never write state/logs to `~/.claude/` — use `omni_home/.onex_state/` (friction logs to `omni_home/.onex_state/friction/` so monitoring can see them).
- Kafka topics, event schemas, and subscriptions belong in contract YAML (`event_bus.publish_topics` / `subscribe_topics`), loaded via the contract loader. Never hardcode topic strings like `"onex.evt.foo.bar.v1"` in Python.

---

## Failure Modes

**Hook emits fail loud (OMN-20110, operator ruling 2026-09-29).** Every journal emit runs in the
foreground through `plugins/onex/hooks/lib/hook_emit_bounded.py` (sourced as
`hooks/lib/emit_bounded.sh`): its own process group, a time budget (`ONEX_HOOK_EMIT_BUDGET_S`,
default 30s), the whole group SIGKILLed on a miss, exit 2 with the cause on stderr so the tool
call is blocked, and one operator alarm per failure episode through `alert-channel.sh` plus a
local notification. No spool, no fail-open branch, no kill switch, never a disowned emit (the
2026-09-29 incident: ~10k disowned emitters stuck in a journal scan exhausted the per-user process
limit). SessionEnd is the one detached emit, because the harness ignores its exit code; it is
still bounded and still alarms. A Stop hook already re-running on a block exits 1 rather than 2.

**The alarm itself cannot go quiet (OMN-20109, operator ruling 2026-09-29).** Every alarm path
(the foreground emit runner, the launchd drainer's drop alarm, the canary on the Mac and on the cron host)
sends through `alert_channel_alarm` in `alert-channel.sh`. launchd and cron do not inherit
`SLACK_BOT_TOKEN` or `SLACK_CHANNEL_ID`, so the sender resolves the two named keys from the
environment first and then by reading, never sourcing, the operator env file
(`OMNIBASE_OPERATOR_ENV_FILE`, default `~/.omnibase/.env`), the same surface and parse rules as
`hook_edge_lane.read_operator_env_file`. A credential it cannot resolve, or a dead channel, is a
delivery failure, not a no-op: non-zero exit, a local notification, a line in
`~/.omnibase/alert_delivery_failures.log`, and a ledger `STATUS state=ALERT` row. An undelivered
emit or drop alarm is retried after 5 minutes rather than swallowed for the episode. Plain status
notices keep `alert_channel_send`'s three states. Tests never reach Slack: the autouse fixture in
`tests/conftest.py` points the operator env file, the ledger and the local notifier at nothing.

For everything other than journal emits, the older principle holds: on infrastructure failure
(Kafka unavailable, Postgres down, routing/injection timeout, malformed stdin) hooks exit 0 and
degrade. Failures log to `~/.claude/hooks.log` when `LOG_FILE` is set.

**Exception — Python resolution** (`find_python()` in `plugins/onex/hooks/scripts/common.sh`):
strict priority chain (`PLUGIN_PYTHON_BIN` → `CLAUDE_PLUGIN_DATA/.venv` → repo `.venv` →
`ONEX_REGISTRY_ROOT/omniclaude/.venv` → `OMNICLAUDE_PROJECT_ROOT/.venv` → lite-mode system
python). If nothing resolves, **critical hooks hard-fail (exit 1)** with an actionable message —
running against the wrong interpreter produces non-reproducible bugs. Advisory hooks
(session-end, stop, post-tool-use-quality with `OMNICLAUDE_HOOK_CRITICALITY=advisory`)
exit 0 gracefully instead.

---

## Performance Budgets

Synchronous path only (Kafka emit / Postgres log are backgrounded): SessionStart and SessionEnd
<50ms; PostToolUse <100ms; UserPromptSubmit <500ms typical (timeout safety nets push the
worst case to seconds — see the timeout constants in `plugins/onex/hooks/lib/` and
`src/omniclaude/hooks/`).

**Tuning trap — `api_timeout_ms`**: context injection has a 1s wall-clock budget; the internal
HTTP timeout (`api_timeout_ms`, default 900ms, range 100–10000) must stay well below it — the
~100ms gap covers executor scheduling and result processing. Do **not** raise it to 1000ms or
higher; the injection step will breach its budget whenever the API responds at the boundary.

---

## Git/CI Standards

Commit format `type(scope): description` (`feat`, `fix`, `chore`, `refactor`, `docs`).
Workspace-wide PR requirements (title ticket ref, Receipt Gate, deploy-gate,
merge policy) are in `omni_home/CLAUDE.md`.

Do **not** trust any hand-maintained CI job list — the consolidated workflow
(`.github/workflows/ci.yml`) plus standalone gate workflows change frequently. Read live state
instead:

```bash
# Required status checks on a branch:
gh api repos/OmniNode-ai/omniclaude/branches/dev/protection/required_status_checks --jq '.contexts'
# Jobs in the consolidated workflow:
python3 -c "import yaml; print(list(yaml.safe_load(open('.github/workflows/ci.yml'))['jobs']))"
```

- Branch protection aggregates through gate jobs (**Quality Gate**, **Tests Gate**, **Security Gate**, CI Summary) declared in `.github/required-checks.yaml`. Gate names are API-stable — do not rename without the Branch Protection Migration Safety procedure in knowledge-base `reference/omniclaude-ci-cd-standards.md`.
- Standalone lint gates (hook log paths, skill MCP references, verification evidence, plan verified-state) live in their own workflows AND run as pre-commit hooks; if one fires, fix the underlying issue, never bypass.
- PRs do not bump the onex plugin version (OMN-20710, port of OMN-20497). After a change lands on dev,
  `.github/workflows/plugin-version-bump.yml` raises `plugins/onex/.claude-plugin/plugin.json` and the onex entry in
  `plugins/*-marketplace/.claude-plugin/marketplace.json` together in one bot PR (`automation/omn-20710-plugin-version-bump`).
  The same workflow raises the customer plugin, `plugins/onex-delegate/.claude-plugin/plugin.json` with
  `.claude-plugin/marketplace.json` (OMN-16913).
  The Plugin Version Bump Gate refuses only a lowered or non-numeric version or the two files disagreeing;
  resolve a version-line conflict by taking dev's value.
- CI uv version: read the pin from `.github/workflows/ci.yml` before lock-file changes; ruff behavior may differ local vs CI.
- Never remove branch-protection rules after adding them; flag temporary rules to the user.

### Verification Doctrine

Prove claims against a **live truth surface**: `origin/dev` for existence (not a local clone),
the live materialized projection for runtime/data state (not ticket prose), `gh pr checks` for
PR verdicts (not `statusCheckRollup`). Full rules: knowledge-base `reference/omniclaude-verification-doctrine.md`
(mechanically enforced by the verification-evidence lint).

---

## Workflow Principles

### Hook development

Hooks do **not** necessarily deploy via the plugin cache — `~/.claude/plugins/cache/` and
`installed_plugins.json` are recorded paths, not resolved ones, and reading either to answer
"is this hook deployed?" is reasoning from a tree Claude Code may never open (OMN-15274).
Edit here → `pytest tests/ -m unit -v` → **read back the load path** → verify in a live session:

```bash
python3 plugins/onex/hooks/lib/plugin_deploy_readback.py
```

It resolves `${CLAUDE_PLUGIN_ROOT}` through the marketplace source chain and reports, per agent
class (main session / `Task()` subagent / Workflow `agent()` subagent), the loaded `hooks.json`
version, every registration with an EXEC-OK check, and whether the load-path tree is behind its
upstream — the merged-not-deployed signal. `MERGED_NOT_DEPLOYED` means a merged hook is not a
live hook; where the load path is a working tree, `git pull` in that tree *is* the deploy — but
it updates files, it does not reload a running session. The readback reports **config** state,
not what an already-running process holds in memory; a **new session** is the only surface
guaranteed to have re-read `hooks.json`. Scope: `local_macos_claude_hooks` profile. Background:
`omni_home/docs/reference/hook-load-path-and-deploy-readback.md`.

### Automation surfaces

For parallel background work use the **Workflow tool** (multi-agent fan-out) per
`omni_home/CLAUDE.md` — the async named-teammate `Agent(name=...)`/TeamCreate surface referenced
in older docs is **not available** in this harness. For overnight/cron work use headless
`claude -p` with checkpoint-resume. For verification and simple tasks, delegate to local LLMs.
Routing model: knowledge-base `architecture/agent-routing-architecture.md`. The agent config
schema reference is not part of this repository; the configs it describes are under
`plugins/onex/agents/configs/`.

### Headless mode (`claude -p`)

Full env tables, invocation examples, resume-after-rate-limit, and trigger surfaces are not
part of this repository. The two things people get wrong:

- `ONEX_RUN_ID` is **mandatory** — it is the correlation key for pipeline state and duplicate prevention; the pipeline refuses to start without it.
- `ANTHROPIC_API_KEY` is **NOT required** — Claude Code sessions (including `claude -p`) authenticate via OAuth. Do not add it as a required env var or preflight check.

### Anti-patterns (recurring, from session analysis)

| Anti-pattern | Correct approach |
|---|---|
| Treating skills as separate from the node system | Skills are orchestration instructions that drive node execution and event emission — not an alternative architecture. |
| Making `consumer.run()` block the Kafka event loop | Async patterns or background threads. |
| Routing a ticket to a repo based on title alone | Verify the `repo` field in the Linear ticket metadata before starting. |
| Inventing raw Kafka topic strings outside contract YAML | Topic names come from `ContractConfig` / event contract YAML only. |
| Writing "call helper X()" in a skill without a real implementation | Logic must be a tool, node, or handler — never a phantom callable in markdown. |
| Manually adding onex plugin hooks to `~/.claude/settings.json` | Plugin hook registration lives exclusively in `plugins/onex/hooks/hooks.json` (loaded by the plugin manifest). Duplicate entries fire every event twice (doubled logs, doubled Kafka emissions). Sole sanctioned exception: `scripts/install-delegation.sh` (OMN-10626) merges its own delegation hooks block for customer installs. |
| Editing `~/.claude/hooks/canonical-clone-guard.py` in place, or converging a dirty canonical clone with plumbing (`update-ref`, `read-tree`) or shell writes | The tracked source is `scripts/user-hooks/canonical-clone-guard.py` (tests: `tests/scripts/test_canonical_clone_guard.py`); change it there and re-install with `bash scripts/install-canonical-clone-guard.sh --apply`. It is a user-level hook on purpose — `deploy_local_plugin` does not touch it. A dirty canonical clone is converged ONLY by `bash scripts/converge-canonical-clone.sh <repo> --execute` (preserves the diff, writes a ledger row) — OMN-16496. |
| Iterating plans beyond the adversarial review cap | 3-round severity-graded convergence, then present remaining CRITICAL/MAJOR findings to the user. |

---

## Debugging

```bash
python plugins/onex/hooks/lib/hook_emit_health.py                    # Journal backlog + drainer state
jq . plugins/onex/hooks/hooks.json                                  # Validate hook config
ls -la plugins/onex/hooks/scripts/*.sh                              # Script permissions
```

| Symptom | Likely cause / fix |
|---------|--------------------|
| Events not emitting | Journal backlog rising or drainer stalled — run `hook_emit_health.py` |
| Hook fails exit 1 | Wrong Python — see `find_python()`; set `PLUGIN_PYTHON_BIN` |
| Routing returns no match | Routing service timeout (fail-fast, no fallback) |
| Context injection empty | No `INTELLIGENCE_SERVICE_URL`/`OMNICLAUDE_CONTEXT_API_URL` configured (API auto-disables), or timeout |

### Workspace tooling

`scripts/prune-worktrees.sh` removes worktrees whose PR merged or remote branch is gone
(dry-run by default; `--execute` to remove; `--worktrees-root` to override). Run after batch
merge sweeps.

---

## Where to Change Things

| Change | Location |
|--------|----------|
| Event schemas | `src/omniclaude/hooks/schemas.py` (frozen Pydantic models) |
| Kafka topics | `src/omniclaude/hooks/topics.py` (TopicBase enum) |
| Hook configuration | `plugins/onex/hooks/hooks.json` |
| Hook scripts | `plugins/onex/hooks/scripts/*.sh` |
| Handler modules | `plugins/onex/hooks/lib/*.py` |
| Agent definitions | `plugins/onex/agents/configs/*.yaml` |
| Skills | `plugins/onex/skills/*/SKILL.md` |

**Public entrypoints** (stable API) in `plugins/onex/hooks/lib/`: `emit_client_wrapper.py`,
`context_injection_wrapper.py`, `route_via_events_wrapper.py`, `correlation_manager.py`.
Everything else in that directory is internal.

---

## Environment Variables

| Variable | Purpose |
|----------|---------|
| `KAFKA_BOOTSTRAP_SERVERS` | Kafka connection (required for events) |
| `KAFKA_ENVIRONMENT` | Label for logging/observability only — NOT topic prefixing |
| `POSTGRES_HOST/PORT/DATABASE/USER/PASSWORD`, `ENABLE_POSTGRES` | DB logging (default off) |
| `USE_EVENT_ROUTING` | Agent routing via Kafka (default off) |
| `ENFORCEMENT_MODE` | Quality enforcement: `warn` (default), `block`, `silent` |
| `PLUGIN_PYTHON_BIN` | Explicit hook interpreter override (escape hatch) |
| `OMNICLAUDE_PROJECT_ROOT` | Dev-mode venv resolution only (`find_python()` priority chain). **No longer used for hook path/root resolution** — `CLAUDE_PLUGIN_ROOT` is set exclusively by Claude Code's plugin system (the old root-resolution use caused hooks to resolve through the bare clone instead of the plugin cache). |
| `INTELLIGENCE_SERVICE_URL` / `OMNICLAUDE_CONTEXT_API_URL` | Context-injection API base URL. **No localhost fallback** (OMN-7227) — when neither is set, the API pattern source auto-disables. |
| `OMNICLAUDE_CONTEXT_API_ENABLED` | Explicit enable/disable of the API pattern source (default: inferred from URL presence) |
| `OMNICLAUDE_CONTEXT_API_TIMEOUT_MS` | API timeout, default 900 — see the `api_timeout_ms` trap above |
| `OMNICLAUDE_INTENT_<CLASS>_{MODEL,TEMPERATURE,VALIDATORS,SANDBOX}` | Per-intent-class overrides (`plugins/onex/hooks/lib/intent_model_hints.py`) |

Tombstone: `OMNICLAUDE_INTENT_API_URL` never worked — the HTTP classify endpoint never existed;
intent classification flows through the Kafka event bus.

### ONEX state directory

All ONEX runtime state lives under `ONEX_STATE_DIR`. **The env var MUST be set — there is no
default** (set on first plugin install, persisted in `~/.omnibase/.env`). Python:
`from plugins.onex.hooks.lib.onex_state import state_path, ensure_state_dir`; shell:
`source onex-paths.sh`. Use `state_path()` for read-only path calculation; `ensure_state_dir()`
only where writes are expected; never create directories at import time.

---

## Hook Data Flow (when hooks are registered)

Hooks receive JSON on stdin (`sessionId` + event-specific fields) and return JSON
(`hookSpecificOutput.additionalContext` for UserPromptSubmit). UserPromptSubmit sync path:
agent detection → routing candidates (`route_via_events_wrapper.py`) → context injection
(`context_injection_wrapper.py`); Kafka dual-emission is async (preview → `onex.evt.*`, full
prompt → the command topics under *Command topics that carry full prompts*). Agent YAML loading is NOT on the sync path — Claude
loads the selected agent's YAML on demand.

---

## Kafka Topics & Event Schemas

Naming: `onex.{kind}.{producer}.{event-name}.v{n}` — `kind` is `evt` (observability, broad
access) or `cmd` (commands, restricted). Authoritative list: `src/omniclaude/hooks/topics.py`.
The privacy split is the invariant to protect: previews/metrics on `onex.evt.omniclaude.*`;
full prompts and file contents on command topics only, as listed under *Command topics that carry full
prompts*. The dev-lane broker requires SASL and enforces per-topic ACLs (756 entries read 2026-10-15), over
a plaintext listener; other lanes differ (one lab lane runs without SASL, per `hook_edge_lane.yaml`).

Event payload models (`ModelHook*Payload`): `src/omniclaude/hooks/schemas.py`. Treat
`working_directory`, `git_branch`, and `summary` fields as privacy-sensitive in analytics.

---

## Agents & Skills

Agents: `plugins/onex/agents/configs/*.yaml` — selected by matching `activation_patterns`
against prompts; the schema reference is not part of this repository. Skills:
`plugins/onex/skills/*/SKILL.md`.

---

## Install / Test / Lint

```bash
uv sync --group dev                                 # deps
pytest tests/ -m unit -v                            # unit (no services; Kafka mocked)
KAFKA_INTEGRATION_TESTS=1 pytest -m integration     # integration (needs Kafka)
ruff check src/ tests/ && ruff format src/ tests/
mypy src/omniclaude/ && bandit -r src/omniclaude/
mypy src/omniclaude/hooks/ src/omniclaude/config/       # hook/config surfaces, targeted
pre-commit run --all-files
```

Plugin install (marketplace reads the canonical clone):

```bash
git -C "$OMNI_HOME/omniclaude" pull --ff-only
claude plugin marketplace update omninode-tools
claude plugin uninstall onex@omninode-tools && claude plugin install onex@omninode-tools
# restart the Claude Code session to pick up hooks/skills
```

Marketplace config: `plugins/.claude-plugin/marketplace.json`.

**Done means**: unit tests pass, hooks respect performance budgets and exit 0 on infra
failure, CI green (verify via `gh pr checks`, not a memorized job count), no secrets on
`evt.*` topics.

## SPDX Headers

All source files in `src/`, `tests/`, `scripts/`, `examples/` require MIT SPDX headers
(spec: `omnibase_core/docs/conventions/FILE_HEADERS.md`). Stamp: `onex spdx fix src tests
scripts examples` (`--check` to verify); bypass per-file with `# spdx-skip: <reason>` in the
first 10 lines.

---

**Last Updated**: 2026-07-26 (OMN-15200 slim pass; stale facts corrected against live source)

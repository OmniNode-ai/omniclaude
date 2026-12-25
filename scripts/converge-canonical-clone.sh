#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
#
# converge-canonical-clone.sh — the ONE sanctioned way to bring a dirty canonical
# clone under $OMNI_HOME back to its upstream (OMN-16496, guard gap G4).
#
# Why this exists: the canonical-clone guard (scripts/user-hooks/
# canonical-clone-guard.py) blanket-denies checkout/restore/reset/stash inside
# $OMNI_HOME/<repo>, so once a canonical clone is dirty no agent can converge it.
# The 2026-08-24 omnimarket forensics counted 13 denied attempts on one clone and
# one plumbing bypass (`git update-ref`, 2026-08-23T21:06:54Z) that made things
# worse. This script is what the guard's deny message points at. It PRESERVES
# first (per-area patches, the full diff vs HEAD, copies of untracked files,
# reflog, sha256 manifest), then performs exactly `git reset --hard <upstream
# sha>`, verifies the result, and appends a ledger row.
#
# Usage:
#   converge-canonical-clone.sh <repo-name | clone-path | .>                 # dry-run report
#   converge-canonical-clone.sh <repo> --execute [--clean-untracked]
#                               [--to-branch <name>]
#                               [--ticket OMN-XXXX] [--lane <name>] [--note <text>]
#   converge-canonical-clone.sh <repo> --branch <name> [--execute]
#                               [--ticket OMN-XXXX] [--lane <name>]
#   converge-canonical-clone.sh <repo> --to-sha <commit> [--execute]
#                               [--ticket OMN-XXXX] [--lane <name>]
#   converge-canonical-clone.sh "$OMNI_HOME" --registry-root --saved-bundle <file> [--execute]
#                               [--ticket OMN-XXXX] [--lane <name>] [--note <text>]
#
# --registry-root (OMN-19912) moves the workspace root itself, and only it, when its local
# commits on main are saved in a git bundle outside the root. It holds the registry commit lock
# (.onex_state/commit.lock), moves the branch and index with `git reset --mixed`, then writes or
# removes only the files that equalled the old HEAD; every locally changed or untracked file is
# left byte for byte. No patch, diff or content of the local commits is written: shas and counts.
#
# --note <text> (OMN-21821) is appended to the ledger row as "saved: <text>". The sync engine's
# dirty-clone auto-converge uses it to name the rescue branch and the archive-only paths it
# saved before this script resets the clone, so the one row says what was kept and where.
#
# --to-sha <commit> (OMN-20961) is the ROLLBACK: the clone is moved BACK to an
# earlier commit of its own upstream, the same preserve-then-reset as the
# default mode with that commit as the target. It exists for the canonical-clone
# sync engine, which parses every hook script after a fast-forward and, when one
# does not parse under macOS /bin/bash 3.2, returns the clone to the commit it
# served before (on 2026-10-11 one such fast-forward refused every Bash call on
# the Mac for about two hours). The commit must be an ancestor of the upstream,
# so a rollback can only step back along the line the clone already follows;
# HEAD must be on its tracking branch (not detached, not the wrong branch).
# Verified as HEAD == <commit>, attached, an ancestor of @{u}, clean tracked
# tree; the ledger row says ROLLED_BACK.
#
# --branch <name> (OMN-16500) converges a NON-checked-out local branch to its
# configured upstream without touching the working tree or the index: it
# preserves the branch's unique commits first (log + per-commit patches +
# branch reflog + sha256 manifest), then performs exactly
# `git branch -f <name> <upstream sha>`. Built for the release-synced-main
# policy, where origin/main is rewritten to the release tag and a canonical
# clone's local main -- still holding the pre-rewrite promotion commits -- can
# never fast-forward again.
#
# DETACHED HEAD (OMN-17313) is converged, not refused. Before this ticket the
# default mode refused it outright -- and that refusal was a dead end, because
# the canonical-clone guard (scripts/user-hooks/canonical-clone-guard.py) also
# blanket-denies `checkout`/`switch` inside a canonical clone and points the
# operator AT THIS SCRIPT. A clone left detached by a stray `git checkout
# FETCH_HEAD` therefore had no sanctioned repair path at all, and pull-all.sh
# inherited the same dead end because its drift-repair stage delegates here.
# Live case: $OMNI_HOME/omnimarket sat detached at an unmerged PR-branch commit
# for two days, which is what re-broke the OMN-6790 GLM endpoint on the client
# path -- both BIFROST_CONTRACT_PATH and the reconciled venv (pinned to the
# clone HEAD by OMN-16366) faithfully served that frozen tree.
#
# The re-attachment target is DERIVED, never guessed, from two ordered sources:
# first the most recent `checkout: moving from <branch> to ...` entry in the
# clone's HEAD reflog, then -- OMN-18567 -- the default branch the remote itself
# publishes at `refs/remotes/<remote>/HEAD`. Either is accepted only when it
# names a local branch that still exists AND has an upstream. The reflog wins
# when both resolve, because it names the branch THIS clone was on. The second
# source exists because a reflog is local, mutable and expiring: a long-lived
# machine tree whose reflog aged out past its first detachment had no derivable
# target at all and needed a human to type --to-branch. --to-branch overrides
# both. When none resolves the script refuses rather than picking a default.
#
# Commits reachable only from the detached HEAD are preserved as patches first,
# exactly like branch mode's ahead-commits.
#
# WRONG BRANCH (OMN-16497) is the third drift class, and until this ticket it was
# the invisible one. A clone left ATTACHED to a feature branch -- `gh pr checkout`
# is the spelling that did it, since every git spelling was already guard-denied
# -- has a perfectly good upstream of its own, so the default mode resolved
# branch=auto/..., upstream=origin/auto/..., found them equal, and reported a
# no-op SUCCESS while the clone went on serving that branch to every lane that
# resolved it. Live case: $OMNI_HOME/onex_change_control sat on
# `auto/omninode-ai-omnibase_infra-pr-3469-occ-autobind`, 175 commits behind
# origin/dev, from 2026-09-12T23:09:04Z until it was found two days later.
#
# The correct branch is DERIVED, never guessed: `refs/remotes/<remote>/HEAD` is
# the default branch the REMOTE itself publishes. --to-branch overrides it and is
# now honoured on an attached HEAD, not only a detached one. When the remote
# publishes no default branch and none was named, the script REFUSES -- a clone
# whose right branch cannot be established is exactly the case a confident no-op
# must not cover. The branch the clone was parked on is left intact; commits
# reachable only from the old HEAD are preserved as patches first.
#
# Refuses (exit 2): a target that is not a direct child of $OMNI_HOME with a .git
# DIRECTORY (worktrees carry a .git file and are never converged here), a branch
# without an upstream, a detached HEAD whose re-attachment target cannot be
# derived and was not named, an attached HEAD whose clone cannot be judged
# against a published remote default branch, unknown options. With --branch, also
# refuses the currently checked-out branch (use the default mode for that), a
# nonexistent local branch, and the --clean-untracked combination (the working
# tree is out of scope in branch mode). Exit 0 on success or when
# the clone is already converged; exit 1 on a failed git step.
#
# Evidence: $OMNI_HOME/.onex_state/canonical-clone-converge/<repo>-<utc>/
# Ledger:   the row is appended over the bus, through the packaged ledger CLI
#           (uv run --project <the ledger CLI project beside the registry root> onex-ledger append-rows -), with the
#           row on stdin; the CLI names the ledger of record itself and no ledger file is opened
#           or named here. With no writer, the row goes to
#           .onex_state/canonical-clone-converge/pending-ledger-rows.md under the registry root
#           (untracked) and stderr says so. Never a raw edit of a tracked file.
# Never prints file contents or secrets; only paths, SHAs, counts and hashes.

set -euo pipefail

usage() {
  sed -n '/^# Usage:/,/^# Refuses/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' | sed '$d'
}

refuse() { echo "REFUSED: $*" >&2; exit 2; }
fail() { echo "ERROR: $*" >&2; exit 1; }

abs_dir() { (cd -P -- "$1" 2>/dev/null && pwd -P); }

sha256_of() { { if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi; } | awk '{print $1}'; }

count_lines() { printf '%s' "$1" | grep -c . || true; }

# MANIFEST lines: one per named file under $evidence, and one per file under a directory.
hash_files() { local f; for f in "$@"; do [[ ! -f "$evidence/$f" ]] || echo "sha256 $(sha256_of "$evidence/$f")  $f"; done; }
hash_tree() {
  [[ -d "$evidence/$1" ]] || return 0
  find "$evidence/$1" -type f | sort | while IFS= read -r f; do hash_files "${f#"$evidence/"}"; done
}

OMNI_HOME="${OMNI_HOME:?set OMNI_HOME to the omni_home registry path}"

target=""
execute=0
clean_untracked=0
ticket=""
lane="converge-canonical-clone"
branch_opt=""
to_branch_opt=""
to_sha_opt=""
branch_source=""
registry_root=0
saved_bundle=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --execute) execute=1 ;;
    --clean-untracked) clean_untracked=1 ;;
    --branch) [[ $# -ge 2 ]] || refuse "--branch needs a value"; branch_opt="$2"; shift ;;
    --to-branch) [[ $# -ge 2 ]] || refuse "--to-branch needs a value"; to_branch_opt="$2"; shift ;;
    --to-sha) [[ $# -ge 2 ]] || refuse "--to-sha needs a value"; to_sha_opt="$2"; shift ;;
    --ticket) [[ $# -ge 2 ]] || refuse "--ticket needs a value"; ticket="$2"; shift ;;
    --lane) [[ $# -ge 2 ]] || refuse "--lane needs a value"; lane="$2"; shift ;;
    --registry-root) registry_root=1 ;;
    --saved-bundle) [[ $# -ge 2 ]] || refuse "--saved-bundle needs a value"; saved_bundle="$2"; shift ;;
    --note) [[ $# -ge 2 ]] || refuse "--note needs a value"; note_opt="$2"; shift ;;
    -h|--help) usage; exit 0 ;;
    -*) refuse "unknown option: $1" ;;
    *) [[ -z "$target" ]] || refuse "exactly one target is accepted (got '$target' and '$1')"; target="$1" ;;
  esac
  shift
done
[[ -n "$target" ]] || { usage >&2; exit 2; }
[[ -z "$branch_opt" || "$clean_untracked" != "1" ]] || refuse "--clean-untracked cannot be combined with --branch: branch mode never touches the working tree"
[[ -z "$to_sha_opt" || -z "$branch_opt$to_branch_opt" ]] || refuse "--to-sha cannot be combined with --branch or --to-branch: a rollback moves the checked-out branch back along its own upstream"
[[ -z "$branch_opt" || -z "$to_branch_opt" ]] || refuse "--to-branch cannot be combined with --branch: --branch converges a non-checked-out ref and never moves HEAD, --to-branch names where a DETACHED HEAD re-attaches"

# --- target must be a canonical clone: direct child of $OMNI_HOME with a .git DIRECTORY
omni_home_abs="$(abs_dir "$OMNI_HOME")" || fail "OMNI_HOME does not exist: $OMNI_HOME"
if [[ "$target" == */* || "$target" == "." ]]; then
  clone="$(abs_dir "$target")" || refuse "not a directory: $target"
else
  clone="$(abs_dir "$OMNI_HOME/$target")" || refuse "no such canonical clone: \$OMNI_HOME/$target"
fi
if (( registry_root )); then
  [[ "$clone" == "$omni_home_abs" ]] || refuse "--registry-root accepts only the workspace root itself ($omni_home_abs)"
  [[ -z "$branch_opt$to_branch_opt$to_sha_opt" && "$clean_untracked" == "0" ]] || refuse "--registry-root takes no other mode option"
  [[ -n "$saved_bundle" ]] || refuse "--registry-root needs --saved-bundle <file>"
else
  [[ -z "$saved_bundle" ]] || refuse "--saved-bundle is only for --registry-root"
fi
(( registry_root )) || [[ "$(dirname "$clone")" == "$omni_home_abs" ]] || refuse "$clone is not a direct child of \$OMNI_HOME ($omni_home_abs); only canonical clones are converged, never worktrees or nested paths"
repo="$(basename "$clone")"
[[ "$repo" != "omni_worktrees" ]] || refuse "omni_worktrees is the work root, not a clone"
[[ -d "$clone/.git" ]] || refuse "$clone has no .git directory (a worktree has a .git FILE; worktrees are mutable and are not converged by this script)"

# The OMN-16497 layer-1 `reference-transaction` hook refuses EVERY HEAD move and
# every non-fast-forward ref update inside a canonical clone, and its header
# names exactly one door: this variable, "exported by converge-canonical-clone.sh
# for its own re-attach and reset". It was not, in fact, exported here — so on
# every host where that hook is installed this script's own re-attach was
# refused by the guard that points at it. It is not a skip flag: everything
# above has already been preserved as patches and hashed, and a ledger row is
# appended below.
export ONEX_CANONICAL_CONVERGE=1

g() { git -C "$clone" "$@"; }

# The row never lands in a tracked file of a canonical clone (OMN-18971). The old
# body appended to the tracked docs/tracking/ROLLING_WORK_LEDGER.md, by
# ledger_lock.py or by a raw `>>`. On a lab host that file is a tracked file of the
# registry's own clone, so the first STATUS row made that clone dirty and every later
# fast-forward of it refused (measured on a lab host, 448 commits behind). The row now
# goes to the ledger of record over the bus, through the sanctioned typed writer
# (`onex-ledger append-rows -`, the row on stdin); a host with no writer keeps the row
# in an untracked state file, and says so on stderr.
pending_rows_file() { printf '%s\n' "$omni_home_abs/.onex_state/canonical-clone-converge/pending-ledger-rows.md"; }

keep_row_untracked() {
  local row="$1" why="$2" pending
  pending="$(pending_rows_file)"
  mkdir -p "$(dirname "$pending")"
  printf '%s\n' "$row" >> "$pending"
  echo "NOTE: $why; the STATUS row was written to the untracked state file $pending, not to a ledger" >&2
}

append_ledger_row() {
  local row="$1"
  # One packaged writer; inherit bus mode and never fall back to an old copy.
  local internal="${OMNIBASE_INTERNAL_HOME:-$omni_home_abs/../omnibase_internal}"
  if [[ "$internal" != /* || ! -f "$internal/pyproject.toml" ]] || ! command -v uv >/dev/null 2>&1; then
    keep_row_untracked "$row" "no sanctioned ledger writer on this host (omnibase_internal project and uv required)"
    return 0
  fi
  local -a writer=(uv run --quiet --project "$internal" onex-ledger append-rows --timeout 30s -)
  if ! printf '%s\n' "$row" | "${writer[@]}"; then
    keep_row_untracked "$row" "the ledger writer refused the row"
    fail "ledger append via ${writer[*]} failed (the ref IS converged; evidence at $evidence)"
  fi
}

# --- registry root mode (OMN-19912) -------------------------------------------
# "<mode> <blob>" of a path in a commit or on disk; empty when there is no file.
tree_state() { g ls-tree "$1" -- "$2" | awk '$2 != "tree" {print $1, $3}'; }

disk_state() {
  local f="$clone/$1" up="$1" mode=100644
  while [[ "$up" == */* ]]; do
    up="${up%/*}"
    [[ ! -L "$clone/$up" && ( -d "$clone/$up" || ! -e "$clone/$up" ) ]] || { echo blocked; return; }
  done
  if [[ -L "$f" ]]; then
    printf '120000 %s\n' "$(printf '%s' "$(readlink "$f")" | g hash-object --stdin)"
  elif [[ -f "$f" ]]; then
    [[ ! -x "$f" ]] || mode=100755
    printf '%s %s\n' "$mode" "$(g hash-object --path="$1" "$f")"
  elif [[ -e "$f" ]]; then
    echo blocked
  fi
}

if (( registry_root )); then
  export GIT_LITERAL_PATHSPECS=1
  if (( execute )); then
    mkdir -p "$clone/.onex_state"
    exec 9>>"$clone/.onex_state/commit.lock"
    # The same fcntl lock onex-commit-lock takes; it stays held while fd 9 is open.
    python3 -c 'import fcntl, signal, sys; signal.alarm(int(sys.argv[1])); fcntl.flock(9, fcntl.LOCK_EX)' "${ONEX_CONVERGE_LOCK_WAIT_S:-120}" || refuse "the registry commit lock is held: $clone/.onex_state/commit.lock"
  fi
  [[ "$(g symbolic-ref -q --short HEAD)" == "main" ]] || refuse "HEAD is not on main in $clone"
  upstream="$(g rev-parse --abbrev-ref --symbolic-full-name 'main@{u}' 2>/dev/null)" || refuse "main has no upstream"
  [[ ! -e "$clone/.git/index.lock" ]] || refuse "$clone/.git/index.lock exists"
  for f in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD BISECT_LOG rebase-merge rebase-apply sequencer; do
    [[ ! -e "$clone/.git/$f" ]] || refuse "a git operation is in progress in $clone ($f)"
  done
  [[ -z "$(g ls-files -u)" ]] || refuse "unmerged paths: an operation is in progress in $clone"
  g fetch --quiet "${upstream%%/*}" 9>&- || fail "git fetch ${upstream%%/*} failed in $clone"
  head_before="$(g rev-parse HEAD)"
  target_sha="$(g rev-parse --verify "${upstream}^{commit}")" || fail "cannot resolve $upstream"

  [[ -f "$saved_bundle" && ! -L "$saved_bundle" ]] || refuse "--saved-bundle is not a regular file: $saved_bundle"
  bundle="$(abs_dir "$(dirname "$saved_bundle")")/$(basename "$saved_bundle")"
  [[ "$bundle" != "$clone/"* ]] || refuse "the bundle lies inside the root: $bundle"
  g bundle verify "$bundle" >/dev/null 2>&1 || refuse "git bundle verify failed: $bundle"
  header_bytes="$(LC_ALL=C sed -n '1,/^$/p' "$bundle" | wc -c)"
  # -n reads and checksums the whole pack and writes no object.
  tail -c "+$((header_bytes + 1))" "$bundle" | g unpack-objects -n -q >/dev/null 2>&1 || refuse "the bundle pack is damaged: $bundle"
  held="$( { LC_ALL=C sed -n '/^$/q; s/^-\([0-9a-f]\{40,\}\).*/^\1/p' "$bundle"
             g bundle list-heads "$bundle" | while read -r sha _; do ! g cat-file -e "$sha" 2>/dev/null || echo "$sha"; done
           } | g rev-list --stdin )" || refuse "cannot list the commits the bundle holds: $bundle"
  local_commits="$(g rev-list "$upstream..HEAD")"
  for sha in $local_commits; do
    grep -qxF "$sha" <<< "$held" || refuse "the bundle does not hold local commit $sha"
  done

  while IFS= read -r -d '' f; do
    staged_state="$(g ls-files -s -- "$f" | awk '{print $1, $2}')"
    [[ "$staged_state" == "$(tree_state "$target_sha" "$f")" || "$staged_state" == "$(disk_state "$f")" ]] || refuse "a staged path holds content that is in neither HEAD, $upstream nor the file on disk: $f"
  done < <(g diff-index --cached --name-only --no-renames -z HEAD)

  ahead="$(count_lines "$local_commits")"
  behind="$(g rev-list --count "HEAD..$upstream")"
  (( execute )) || { echo "DRY-RUN: would move the registry root $clone main $head_before -> $target_sha (ahead $ahead, behind $behind, all ahead commits in the bundle). Nothing was changed. Re-run with --execute to perform it."; exit 0; }

  evidence="$clone/.onex_state/canonical-clone-converge/registry-root-$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$evidence"
  printf '%s\n' "mode=registry-root" "head_before=$head_before" "target=$target_sha" "ahead=$ahead behind=$behind" \
    "bundle_sha256=$(sha256_of "$bundle")" "local_commits:" "$local_commits" > "$evidence/MANIFEST.txt"
  g reset --mixed --quiet "$target_sha" || fail "git reset --mixed $target_sha failed"

  # Removals go first so a directory that upstream turns into a file is empty by then.
  written=0 removed=0 kept=0
  for pass in D AMT; do
    while IFS= read -r -d '' f; do
      old="$(tree_state "$head_before" "$f")"
      new="$(tree_state "$target_sha" "$f")"
      [[ "$old" != 160000* && "$new" != 160000* ]] || continue
      if [[ "$(disk_state "$f")" != "$old" ]]; then
        kept=$((kept + 1))
      elif [[ -z "$new" ]]; then
        rm -f -- "${clone:?}/${f:?}"
        (cd "$clone" && rmdir -p -- "$(dirname "$f")" 2>/dev/null) || true
        removed=$((removed + 1))
      else
        g checkout-index -f -- "$f" || fail "cannot write $f (evidence at $evidence)"
        written=$((written + 1))
      fi
    done < <(g diff-tree -r -z --no-renames --name-only "--diff-filter=$pass" "$head_before" "$target_sha")
  done

  [[ "$(g symbolic-ref -q --short HEAD)" == "main" && "$(g rev-parse HEAD)" == "$target_sha" ]] || fail "main is not at $target_sha"
  counts="$written written, $removed removed, $kept left as they were"
  echo "$counts" >> "$evidence/MANIFEST.txt"
  append_ledger_row "$(date -u +%Y-%m-%dT%H:%M:%SZ) | STATUS | lane=$lane | ticket=${ticket:-$repo} | event=REGISTRY-ROOT-CONVERGED | converge-canonical-clone.sh --registry-root: main ${head_before:0:7} -> ${target_sha:0:7} ($ahead ahead / $behind behind); ahead commits held by the saved bundle; $counts; git reset --mixed; evidence $evidence.${note_opt:+ saved: ${note_opt//|/;}.} No secrets printed."
  echo "REGISTRY-ROOT-CONVERGED: main $head_before -> $target_sha; $counts; evidence $evidence"
  exit 0
fi

# --- branch mode (OMN-16500): converge a NON-checked-out branch ref -----------
if [[ -n "$branch_opt" ]]; then
  checked_out="$(g symbolic-ref -q --short HEAD 2>/dev/null || true)"
  [[ "$branch_opt" != "$checked_out" ]] || refuse "'$branch_opt' is the checked-out branch in $clone; branch mode never moves HEAD -- use the default mode (preserve + reset --hard) for the checked-out branch"
  g show-ref --verify --quiet "refs/heads/$branch_opt" || refuse "no local branch '$branch_opt' in $clone"
  upstream="$(g rev-parse --abbrev-ref --symbolic-full-name "${branch_opt}@{u}" 2>/dev/null)" || refuse "branch '$branch_opt' in $clone has no upstream configured; refusing to guess a convergence target"
  remote="${upstream%%/*}"

  g fetch --quiet "$remote" || fail "git fetch $remote failed in $clone"

  branch_before="$(g rev-parse "refs/heads/$branch_opt")"
  target_sha="$(g rev-parse --verify "${upstream}^{commit}")" || fail "cannot resolve $upstream"
  ahead="$(g rev-list --count "$upstream..refs/heads/$branch_opt")"
  behind="$(g rev-list --count "refs/heads/$branch_opt..$upstream")"

  if [[ "$branch_before" == "$target_sha" ]]; then
    echo "already converged: $repo ($clone) $branch_opt == $upstream ($target_sha)"
    exit 0
  fi

  evidence_root="$OMNI_HOME/.onex_state/canonical-clone-converge"

  if (( ! execute )); then
    printf '%s\n' "DRY-RUN: would converge branch '$branch_opt' of canonical clone '$repo' ($clone)" "  upstream=$upstream (checked-out branch '$checked_out' and working tree untouched)" "  $branch_opt $branch_before -> $target_sha (ahead $ahead, behind $behind)" \
      "  would preserve ahead-commit log/patches/branch-reflog/MANIFEST under $evidence_root/$repo-branch-$branch_opt-<utc>/" "  then run: git -C $clone branch -f $branch_opt $target_sha" "Nothing was changed. Re-run with --execute to perform it."
    exit 0
  fi

  # --- preserve: the branch's unique commits, as log + per-commit patches ----
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  evidence="$evidence_root/${repo}-branch-${branch_opt}-${ts}"
  mkdir -p "$evidence/ahead-patches"
  g log --format='%H %ci %s' "$upstream..refs/heads/$branch_opt" \
    > "$evidence/ahead-commits.log"
  (( ahead == 0 )) || g format-patch --quiet -o "$evidence/ahead-patches" "$upstream..refs/heads/$branch_opt" >/dev/null
  g reflog show "$branch_opt" -n 20 > "$evidence/branch-reflog.txt" 2>/dev/null || true

  {
    printf '%s\n' "mode=branch" "repo=$repo" "clone=$clone" "branch=$branch_opt" "upstream=$upstream" \
      "branch_before=$branch_before" "target=$target_sha" "utc=$ts" "ahead=$ahead behind=$behind" \
      "checked_out=${checked_out:-<detached>}" "ticket=${ticket:-none}" "lane=$lane"
    hash_files ahead-commits.log branch-reflog.txt
    hash_tree ahead-patches
  } > "$evidence/MANIFEST.txt"

  # --- converge: exactly one ref move, nothing else --------------------------
  g branch -f "$branch_opt" "$target_sha" || fail "git branch -f $branch_opt $target_sha failed (evidence kept at $evidence)"
  branch_after="$(g rev-parse "refs/heads/$branch_opt")"
  [[ "$branch_after" == "$target_sha" ]] || fail "$branch_opt is $branch_after after branch -f, expected $target_sha"

  # --- record -----------------------------------------------------------------
  row="$(date -u +%Y-%m-%dT%H:%M:%SZ) | STATUS | lane=$lane | ticket=${ticket:-$repo} | event=BRANCH-CONVERGED | converge-canonical-clone.sh $repo ($clone): branch $branch_opt upstream $upstream; $branch_opt ${branch_before:0:7} -> ${branch_after:0:7} ($ahead ahead / $behind behind); unique commits preserved at $evidence (ahead-commits.log + per-commit patches); git branch -f $branch_opt $target_sha; checked-out branch '${checked_out:-<detached>}' and working tree untouched. No secrets printed."
  append_ledger_row "$row"

  printf '%s\n' "BRANCH-CONVERGED: $repo ($clone)" "  branch=$branch_opt upstream=$upstream" "  $branch_opt $branch_before -> $branch_after (was ahead $ahead, behind $behind)" \
    "  preserved: $evidence" "  checked-out branch '${checked_out:-<detached>}' and working tree untouched"
  exit 0
fi
# --- end branch mode ----------------------------------------------------------

# --- resolve the branch HEAD is on, or the one a detached HEAD re-attaches to.
#
# OMN-17313: a detached HEAD used to be refused here, which left the clone with
# no sanctioned repair path at all (the guard denies checkout/switch and points
# at this script; pull-all.sh delegates to this script). It is now converged,
# with the re-attachment target DERIVED from the reflog rather than guessed.
#
# OMN-16497: a clone ATTACHED TO THE WRONG BRANCH is the third drift class and
# used to be invisible here. `gh pr checkout` left the canonical
# onex_change_control clone on an autobind feature branch, 175 commits behind
# origin/dev, on 2026-09-12. That branch had an upstream of its own, so this
# script resolved branch=auto/..., upstream=origin/auto/..., found them equal
# and reported a no-op — SUCCESS, with the clone still serving a feature branch
# to every lane that resolves it. That is worse than a refusal.
#
# The correct branch is DERIVED, never guessed: `refs/remotes/<remote>/HEAD` is
# the default branch the REMOTE itself publishes. `--to-branch` overrides it.
# When neither resolves, the script refuses rather than picking one.
detached=0
off_branch=0
current_branch=""
branch="$(g symbolic-ref -q --short HEAD 2>/dev/null || true)"
if [[ -z "$branch" ]]; then
  detached=1
  if [[ -n "$to_branch_opt" ]]; then
    branch="$to_branch_opt"
    branch_source="--to-branch"
  else
    # The most recent "checkout: moving from <X> to <Y>" in HEAD's reflog names
    # the branch this clone was on before it was detached. Walk newest-first and
    # take the first <X> that is still a local branch WITH an upstream; a name
    # that no longer resolves is skipped rather than accepted, so a stale entry
    # can never select a dead target.
    while IFS= read -r cand; do
      [[ -n "$cand" ]] || continue
      g show-ref --verify --quiet "refs/heads/$cand" || continue
      g rev-parse --abbrev-ref --symbolic-full-name "${cand}@{u}" >/dev/null 2>&1 || continue
      branch="$cand"
      break
    done < <(g reflog show HEAD --format='%gs' 2>/dev/null \
               | sed -n 's/^checkout: moving from \([^ ]*\) to .*$/\1/p')
    branch_source="derived from HEAD reflog"

    # OMN-18567: the reflog is the FIRST source, not the only one. It names the
    # branch this clone was actually on, which is why it is consulted first and
    # why it still wins when both resolve. But a reflog is local, mutable and
    # expiring: a long-lived machine-driven tree whose HEAD reflog has aged out
    # past the checkout that detached it had no derivable target at all, so it
    # refused and needed a human to type --to-branch -- the same dead end
    # OMN-17313 set out to remove, arriving through the passage of time instead
    # of through a guard.
    #
    # `refs/remotes/<remote>/HEAD` is the default branch the REMOTE ITSELF
    # publishes, and the attached path of this same script already treats it as
    # authoritative (OMN-16497). Using it here is a derived published fact, not
    # a default: it is accepted only when it names a local branch that still
    # exists AND has an upstream -- the same two conditions every reflog
    # candidate must pass -- so a clone whose branch was deleted still refuses.
    fallback_remote="$(g remote | head -n1)"
    if [[ -z "$branch" && -n "$fallback_remote" ]]; then
      cand="$(g symbolic-ref -q --short "refs/remotes/$fallback_remote/HEAD" 2>/dev/null || true)"
      cand="${cand#"$fallback_remote/"}"
      if [[ -n "$cand" ]] && g show-ref --verify --quiet "refs/heads/$cand" && g rev-parse --abbrev-ref --symbolic-full-name "${cand}@{u}" >/dev/null 2>&1; then
        branch="$cand"
        branch_source="derived from refs/remotes/$fallback_remote/HEAD"
      fi
    fi
  fi
  [[ -n "$branch" ]] || refuse "detached HEAD in $clone and no re-attachment target could be derived: the HEAD reflog names no local branch that still exists and has an upstream, and refs/remotes/<remote>/HEAD does not resolve to one either. Name one explicitly: --to-branch <name>"
  g show-ref --verify --quiet "refs/heads/$branch" || refuse "detached HEAD in $clone; re-attachment target '$branch' ($branch_source) is not a local branch"
else
  current_branch="$branch"
  # The remote this clone answers to: the current branch's own upstream remote
  # when it has one, otherwise the single configured remote. Never hardcoded.
  probe_remote="$(g rev-parse --abbrev-ref --symbolic-full-name "${branch}@{u}" 2>/dev/null || true)"
  probe_remote="${probe_remote%%/*}"
  [[ -n "$probe_remote" ]] || probe_remote="$(g remote | head -n1)"
  default_branch=""
  if [[ -n "$to_branch_opt" ]]; then
    default_branch="$to_branch_opt"
    branch_source="--to-branch"
  elif [[ -n "$probe_remote" ]]; then
    default_branch="$(g symbolic-ref -q --short "refs/remotes/$probe_remote/HEAD" 2>/dev/null || true)"
    default_branch="${default_branch#"$probe_remote/"}"
    branch_source="derived from refs/remotes/$probe_remote/HEAD"
  fi
  if [[ -n "$default_branch" && "$default_branch" != "$current_branch" ]]; then
    off_branch=1
    branch="$default_branch"
    g show-ref --verify --quiet "refs/heads/$branch" || refuse "clone $clone is on '$current_branch', not its own branch '$branch' ($branch_source), and '$branch' is not a local branch here. Name the target explicitly: --to-branch <name>"
    g rev-parse --abbrev-ref --symbolic-full-name "${branch}@{u}" >/dev/null 2>&1 || refuse "clone $clone is on '$current_branch', not '$branch' ($branch_source), but '$branch' has no upstream configured; refusing to guess a convergence target. Name one explicitly: --to-branch <name>"
  elif [[ -z "$default_branch" ]]; then
    # Fail CLOSED. Without a published default branch there is no derived fact
    # that says which branch this clone belongs on, and the failure mode being
    # removed here is precisely a confident no-op success on the wrong one.
    # `git remote set-head <remote> -a` republishes it; --to-branch names it.
    refuse "cannot determine which branch $clone belongs on: it is on '$branch' and refs/remotes/${probe_remote:-<no remote>}/HEAD does not resolve, so no derived fact says whether that is the right branch. Republish it with: git -C $clone remote set-head ${probe_remote:-origin} -a   — or name the target explicitly: --to-branch <name>"
  fi
fi

upstream="$(g rev-parse --abbrev-ref --symbolic-full-name "${branch}@{u}" 2>/dev/null)" || refuse "branch '$branch' in $clone has no upstream configured; refusing to guess a convergence target"
remote="${upstream%%/*}"

g fetch --quiet "$remote" || fail "git fetch $remote failed in $clone"

head_before="$(g rev-parse HEAD)"
target_sha="$(g rev-parse --verify "${upstream}^{commit}")" || fail "cannot resolve $upstream"
rollback=0
if [[ -n "$to_sha_opt" ]]; then
  (( ! detached )) || refuse "--to-sha needs HEAD on its own tracking branch; $clone is detached. Converge it with the default mode first"
  (( ! off_branch )) || refuse "--to-sha needs HEAD on its own tracking branch; $clone is on '$current_branch', not '$branch'. Converge it with the default mode first"
  rollback_sha="$(g rev-parse --verify --quiet "${to_sha_opt}^{commit}")" || refuse "--to-sha $to_sha_opt is not a commit in $clone"
  g merge-base --is-ancestor "$rollback_sha" "$target_sha" || refuse "--to-sha $rollback_sha is not an ancestor of $upstream ($target_sha); a rollback only steps back along the clone's own upstream"
  target_sha="$rollback_sha"
  rollback=1
fi
status="$(g status --porcelain --untracked-files=all)"
untracked_list="$(g ls-files --others --exclude-standard)"
dirty_total="$(count_lines "$status")"
staged="$(count_lines "$(g diff --cached --name-only)")"
unstaged="$(count_lines "$(g diff --name-only)")"
untracked="$(count_lines "$untracked_list")"

# A DETACHED HEAD is never "already converged", even when its sha happens to
# equal the upstream tip: the clone still has no branch, so the next `git pull`
# has nothing to fast-forward and every downstream consumer stays frozen.
if (( ! detached )) && (( ! off_branch )) && [[ -z "$status" && "$head_before" == "$target_sha" ]]; then
  done_note="already converged: $repo ($clone) HEAD == $upstream ($target_sha), clean tree"
  (( ! rollback )) || done_note="already rolled back: $repo ($clone) HEAD == --to-sha ($target_sha), clean tree"
  echo "$done_note"
  exit 0
fi

evidence_root="$OMNI_HOME/.onex_state/canonical-clone-converge"

# Commits reachable only from the detached HEAD. These live nowhere else once
# HEAD moves (the reflog expires), so they are preserved as patches before the
# re-attach -- the same guarantee branch mode gives a branch's ahead-commits.
detached_ahead=0
(( ! detached && ! off_branch )) || detached_ahead="$(g rev-list --count "${upstream}..HEAD" 2>/dev/null || echo 0)"

if (( ! execute )); then
  printf '%s\n' "DRY-RUN: would converge canonical clone '$repo' ($clone)" \
    "  HEAD state: $( (( detached )) && printf 'DETACHED at %s; would re-attach to %s (%s)' "${head_before:0:12}" "$branch" "$branch_source" || { (( off_branch )) && printf "WRONG BRANCH '%s'; would return the clone to '%s' (%s)" "$current_branch" "$branch" "$branch_source" || printf 'on branch %s' "$branch"; })" \
    "  branch=$branch upstream=$upstream" "  HEAD $head_before -> $target_sha" \
    "  dirty paths: $dirty_total ($staged staged, $unstaged worktree-modified, $untracked untracked)$( (( detached || off_branch )) && printf '\n  commits reachable only from the current HEAD: %s (preserved as patches)' "$detached_ahead" || true)" \
    "  would preserve status/patches/untracked copies/reflog/MANIFEST under $evidence_root/$repo-<utc>/" \
    "  then run: $( (( detached || off_branch )) && printf 'git -C %s checkout --force %s && ' "$clone" "$branch" || true)git -C $clone reset --hard $target_sha$( (( clean_untracked )) && printf ' && git clean -fd' || true )" \
    "Nothing was changed. Re-run with --execute to perform it."
  exit 0
fi

# --- preserve ---------------------------------------------------------------
ts="$(date -u +%Y%m%dT%H%M%SZ)"
evidence="$evidence_root/${repo}-${ts}"
mkdir -p "$evidence/untracked"
printf '%s\n' "$status" > "$evidence/status.txt"
g diff --cached --binary > "$evidence/staged.patch"
g diff --binary > "$evidence/unstaged.patch"
g diff --binary HEAD > "$evidence/full-vs-HEAD.patch"
g reflog -n 20 > "$evidence/reflog.txt" || true
if (( detached || off_branch )); then
  mkdir -p "$evidence/detached-patches"
  g log --format='%H %ci %s' "${upstream}..HEAD" > "$evidence/detached-commits.log" 2>/dev/null || true
  (( detached_ahead == 0 )) || g format-patch --quiet -o "$evidence/detached-patches" "${upstream}..HEAD" >/dev/null || true
fi
while IFS= read -r f; do
  [[ -n "$f" ]] || continue
  mkdir -p "$evidence/untracked/$(dirname "$f")"
  cp -p "$clone/$f" "$evidence/untracked/$f"
done <<< "$untracked_list"

{
  printf '%s\n' "repo=$repo" "clone=$clone" "branch=$branch" "detached_before=$detached" "off_branch_before=$off_branch"
  (( ! off_branch )) || echo "branch_before=$current_branch"
  (( ! detached && ! off_branch )) || printf '%s\n' "reattach_target_source=$branch_source" "detached_only_commits=$detached_ahead"
  printf '%s\n' "upstream=$upstream" "head_before=$head_before" "target=$target_sha" "rollback=$rollback" "utc=$ts" \
    "dirty_paths=$dirty_total staged=$staged unstaged=$unstaged untracked=$untracked" \
    "clean_untracked=$clean_untracked" "ticket=${ticket:-none}" "lane=$lane"
  hash_files status.txt staged.patch unstaged.patch full-vs-HEAD.patch reflog.txt
  hash_tree untracked
  hash_files detached-commits.log
  hash_tree detached-patches
} > "$evidence/MANIFEST.txt"
patch_sha="$(sha256_of "$evidence/full-vs-HEAD.patch")"

# --- converge ----------------------------------------------------------------
# Re-attach BEFORE the reset so the reset moves a real branch ref, not a
# detached HEAD. --force is safe here and only here: every tracked modification
# and every untracked file was copied into $evidence immediately above, and the
# detached-only commits were written out as patches. Without --force the
# checkout aborts on the same dirty tree this script exists to converge.
if (( detached || off_branch )); then
  g checkout --force --quiet "$branch" || fail "git checkout --force $branch failed while moving HEAD to $branch (evidence kept at $evidence)"
  [[ "$(g symbolic-ref -q --short HEAD)" == "$branch" ]] || fail "HEAD is not on $branch after checkout (evidence kept at $evidence)"
fi
g reset --hard --quiet "$target_sha" || fail "git reset --hard $target_sha failed (evidence kept at $evidence)"
clean_note=""
(( ! clean_untracked )) || { g clean -fd --quiet || fail "git clean -fd failed (evidence kept at $evidence)"; clean_note=" + git clean -fd"; }

head_after="$(g rev-parse HEAD)"
[[ "$head_after" == "$target_sha" ]] || fail "HEAD is $head_after after reset, expected $target_sha"
# Assert ATTACHMENT explicitly, not just the sha: a detached HEAD sitting on the
# upstream tip looks converged by sha and is not -- that is the exact state this
# ticket exists to repair, and a sha-only check would let it survive.
[[ "$(g symbolic-ref -q --short HEAD)" == "$branch" ]] || fail "HEAD is not attached to $branch after converge"
event="CONVERGED"
verified_note="HEAD==@{u}"
if (( rollback )); then
  g merge-base --is-ancestor "$head_after" '@{u}' || fail "HEAD is not an ancestor of @{u} after the rollback"
  event="ROLLED_BACK"
  verified_note="HEAD==--to-sha, an ancestor of @{u}"
else
  [[ "$(g rev-parse '@{u}')" == "$head_after" ]] || fail "HEAD != @{u} after reset"
fi
[[ -z "$(g status --porcelain --untracked-files=no)" ]] || fail "tracked tree still dirty after reset"

# --- record ------------------------------------------------------------------
detached_note=""
if (( detached )); then
  detached_note=" re-attached DETACHED HEAD to $branch ($branch_source), $detached_ahead detached-only commit(s) preserved as patches;"
elif (( off_branch )); then
  detached_note=" returned clone from WRONG BRANCH '$current_branch' to '$branch' ($branch_source), $detached_ahead commit(s) reachable only from the old HEAD preserved as patches, branch '$current_branch' left intact;"
fi
row="$(date -u +%Y-%m-%dT%H:%M:%SZ) | STATUS | lane=$lane | ticket=${ticket:-$repo} | event=$event | converge-canonical-clone.sh $repo ($clone): branch $branch upstream $upstream;$detached_note HEAD ${head_before:0:7} -> ${head_after:0:7}; $dirty_total dirty paths ($staged staged, $unstaged worktree-modified, $untracked untracked) preserved at $evidence (full-vs-HEAD.patch sha256 ${patch_sha:0:12}); git reset --hard $target_sha$clean_note; verified $verified_note and clean tracked tree.${note_opt:+ saved: ${note_opt//|/;}.} No secrets printed."
append_ledger_row "$row"

printf '%s\n' "$event: $repo ($clone)" \
  "  branch=$branch upstream=$upstream$( (( detached )) && printf '\n  re-attached DETACHED HEAD to %s (%s); %s detached-only commit(s) preserved' "$branch" "$branch_source" "$detached_ahead" || true)$( (( off_branch )) && printf "\n  returned clone from WRONG BRANCH '%s' to '%s' (%s); %s commit(s) reachable only from the old HEAD preserved; branch '%s' left intact" "$current_branch" "$branch" "$branch_source" "$detached_ahead" "$current_branch" || true)" \
  "  HEAD $head_before -> $head_after" "  preserved: $evidence (full-vs-HEAD.patch sha256 $patch_sha)" \
  "  dirty paths: $dirty_total ($staged staged, $unstaged worktree-modified, $untracked untracked)${clean_note:+; untracked removed after preservation}"

#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# install-hook-emit-drainer.sh — install the hook-emit journal drainer
# KeepAlive LaunchAgent (OMN-17224).
#
# This is the *operator's deploy step* — it is NOT run by the worker that
# ships the code PR. The worker ships the plist + drainer; the operator runs
# this on the Mac to load the resident daemon.
#
# Context: before OMN-17224 every Claude Code tool call forked a Python that
# imported the omnimarket handler stack and published to Kafka inline —
# 31.08s of a 31.65s handle() was a lazily-imported omnibase_infra chain
# building ~2,497 Pydantic classes. Fourteen ran concurrently at ~270% CPU.
# The hook now appends to a local journal in sub-100ms; this daemon pays the
# import once and drains it.
#
# The shipped plist declares Disabled=true so it is inert until this
# installer renders it (expanding __OMNI_HOME__ / __HOME__ / __PYTHON__),
# flips Disabled=false, and loads it via launchctl bootstrap.
#
# Linux (OMN-20309): the same script installs a systemd --user unit
# (scripts/systemd/ai.omninode.hook-emit-drainer.service) on a host that has
# systemctl and no launchctl. No root: the unit lands under
# ~/.config/systemd/user/. The flags below mean the same on both supervisors.
#
# Usage:
#   bash omniclaude/scripts/install-hook-emit-drainer.sh            # install + load
#   bash omniclaude/scripts/install-hook-emit-drainer.sh --uninstall
#   bash omniclaude/scripts/install-hook-emit-drainer.sh --status
#   bash omniclaude/scripts/install-hook-emit-drainer.sh --dry-run  # render only
#   bash omniclaude/scripts/install-hook-emit-drainer.sh --revision <pushed branch|commit> [--dry-run]
#     Linux only (OMN-23976): run the unit from an export of that revision and
#     record it in the unit, so a drainer change is read before it merges. The
#     interpreter and dependencies stay the clone's venv. A plain reinstall goes
#     back to the clone.
#   ONEX_HOOK_EMIT_PRESERVE_BACKLOG=1 bash omniclaude/scripts/install-hook-emit-drainer.sh
#     Recover an overflowing queue without evicting retained events. Reinstall
#     without this setting after the queue drains to restore the normal bound.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
OMNICLAUDE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
OMNI_HOME_RESOLVED="${OMNI_HOME:-$(cd "${OMNICLAUDE_ROOT}/.." && pwd)}"
PLUGIN_ROOT="${OMNICLAUDE_ROOT}/plugins/onex"
PLUGIN_DATA="${CLAUDE_PLUGIN_DATA:-${HOME}/.claude/plugins/data/onex-omninode-tools}"
DAEMON_PYTHON="${PLUGIN_DATA}/.venv/bin/python3"
LABEL="ai.omninode.hook-emit-drainer"
SRC_PLIST="${SCRIPT_DIR}/launchd/${LABEL}.plist"
LAUNCH_AGENTS="${HOME}/Library/LaunchAgents"
DST_PLIST="${LAUNCH_AGENTS}/${LABEL}.plist"
UID_GUI="$(id -u)"
REVISION=""
if [[ "${1:-}" == "--revision" ]]; then
  REVISION="${2:?--revision needs a pushed branch or commit}"
  shift 2
fi

# OMN-20309: pick the supervisor by what the host has. launchctl wins, so every
# existing macOS path (and the tests that stub launchctl) is unchanged.
if command -v launchctl >/dev/null 2>&1; then
  SUPERVISOR=launchd
elif command -v systemctl >/dev/null 2>&1; then
  SUPERVISOR=systemd
else
  echo "ERROR: neither launchctl nor systemctl is on PATH; nothing can supervise the drainer." >&2
  exit 1
fi

# Both backlogs under the state root, printed the same way by both supervisors.
print_backlog() {
  local state_dir="${ONEX_STATE_DIR:-${OMNI_HOME_RESOLVED}/.onex_state}"
  local journal="${state_dir}/hook_emit_journal"
  echo "Journal: ${journal}"
  shopt -s nullglob
  local pending=("${journal}"/*.json)
  echo "Pending: ${#pending[@]}"
  local spool="${state_dir}/emit_spool"
  local spooled=("${spool}"/*.json)
  echo "Spool:   ${spool} (emit_spool)"
  echo "Spooled: ${#spooled[@]}"
  shopt -u nullglob
}

fail() { echo "ERROR: $1" >&2; exit 1; }

# Both supervisors end an install the same way. OMN-19513: Codex reads its own
# user hooks file, so the shipped capture entries are merged into it here. The
# omnimarket node appends only missing commands, keeps every other entry, backs
# the file up first and exits non-zero on a file it cannot read.
finish_install() {
  local codex_home="${CODEX_HOME:-${HOME}/.codex}"
  if [[ -d "${codex_home}" ]]; then
    env -u PYTHONPATH "$1" -m omnimarket.nodes.node_codex_hook_registration_effect.handlers.handler_codex_hook_registration \
      --plugin-root "${PLUGIN_ROOT}" --codex-home "${codex_home}" --apply
    echo "Codex runs a new hook only after you trust it: open codex and run /hooks."
  fi
  echo
  echo "Verify:"
  echo "  bash omniclaude/scripts/install-hook-emit-drainer.sh --status"
  echo "  tail -f $2"
}

# OMN-20109: the drainer must watch the folder the hooks write to. The hooks'
# folder is the last ONEX_STATE_DIR in the operator env file; this install's is
# ONEX_STATE_DIR from the environment, else the workspace default. A declared
# folder that differs is refused and alarmed, never installed.
check_state_dir_matches_hooks() {
  local hooks mine msg
  hooks="$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?ONEX_STATE_DIR[[:space:]]*=[[:space:]]*//p' "${OMNIBASE_OPERATOR_ENV_FILE:-${HOME}/.omnibase/.env}" 2>/dev/null | tail -n 1 | tr -d "'\"")" || hooks=""
  mine="${ONEX_STATE_DIR:-${OMNI_HOME_RESOLVED}/.onex_state}"
  hooks="${hooks//\$\{OMNI_HOME\}/${OMNI_HOME_RESOLVED}}"
  hooks="${hooks//\$OMNI_HOME/${OMNI_HOME_RESOLVED}}"
  [[ -z "${hooks}" || "${hooks%/}" == "${mine%/}" ]] && return 0
  msg="state folder mismatch: the hooks write to ${hooks} but this install would watch ${mine}; set ONEX_STATE_DIR=${hooks} and rerun."
  echo "ERROR: ${msg}" >&2
  bash "${SCRIPT_DIR}/hook_canary_notify.sh" "hook-emit-drainer install refused" "${msg}" || true
  exit 1
}

# Read-only status and uninstall do not consume recovery settings.
if [[ "${1:-}" != "--status" && "${1:-}" != "--uninstall" ]]; then
  if [[ -n "${ONEX_STATE_DIR:-}" && "${ONEX_STATE_DIR}" != /* ]]; then
    fail "ONEX_STATE_DIR must be absolute."
  fi
  case "${ONEX_HOOK_EMIT_PRESERVE_BACKLOG:-0}" in
    0|1) ;;
    *) echo "ERROR: ONEX_HOOK_EMIT_PRESERVE_BACKLOG must be 0 or 1." >&2; exit 1 ;;
  esac
  # From 2026-11-25 the plist named another state folder than the hooks', so
  # about 603k events piled up unwatched (OMN-20109).
  check_state_dir_matches_hooks
fi

[[ -z "${REVISION}" || "${SUPERVISOR}" == "systemd" ]] || fail "--revision is supported on the systemd unit only."

if [[ "${SUPERVISOR}" == "systemd" ]]; then
  UNIT="${LABEL}.service"
  SRC_UNIT="${SCRIPT_DIR}/systemd/${UNIT}"
  UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
  DST_UNIT="${UNIT_DIR}/${UNIT}"
  # The omniclaude project venv carries omnibase_infra and omnimarket; the
  # brew-backed plugin venv the plist uses is macOS-only.
  LINUX_PYTHON="${OMNI_HOME_RESOLVED}/omniclaude/.venv/bin/python3"

  case "${1:-}" in
    --uninstall)
      echo "Uninstalling ${UNIT} (systemd --user)..."
      systemctl --user disable --now "${UNIT}" 2>/dev/null || true
      rm -f "${DST_UNIT}"
      systemctl --user daemon-reload 2>/dev/null || true
      echo "Done. ${UNIT} uninstalled."
      echo "NOTE: hooks keep appending to the journal. It is bounded (oldest"
      echo "      dropped and counted), so nothing grows without limit, but"
      echo "      nothing publishes until a drainer runs again."
      exit 0
      ;;
    --status)
      echo "Unit:    ${UNIT}"
      echo "Path:    ${DST_UNIT}"
      echo "Revision: $(sed -n 's/^Environment=ONEX_HOOK_EMIT_DRAINER_REVISION=//p' "${DST_UNIT}" 2>/dev/null | grep . || echo "none recorded (runs the clone)")"
      systemctl --user status "${UNIT}" --no-pager 2>/dev/null | sed -n '1,12p' \
        || echo "state:   NOT LOADED"
      print_backlog
      if [[ ! -f "${DST_UNIT}" ]]; then
        echo "ERROR: ${DST_UNIT} is missing. Install it:" >&2
        echo "         bash omniclaude/scripts/install-hook-emit-drainer.sh" >&2
        exit 1
      fi
      if command -v loginctl >/dev/null 2>&1; then
        echo "Linger:  $(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null || echo unknown) (yes = survives logout)"
      fi
      exit 0
      ;;
    ""|--dry-run) ;;
    *)
      echo "Usage: $0 [--revision <ref>] [--dry-run|--uninstall|--status]" >&2
      exit 2
      ;;
  esac

  if [[ ! -x "${LINUX_PYTHON}" ]]; then
    echo "ERROR: ${LINUX_PYTHON} not found." >&2
    echo "       Build the omniclaude project venv first: (cd ${OMNI_HOME_RESOLVED}/omniclaude && uv sync)" >&2
    exit 1
  fi
  if [[ "${1:-}" != "--dry-run" ]] \
    && ! "${LINUX_PYTHON}" -c 'import omnibase_infra, omnimarket' 2>/dev/null; then
    echo "ERROR: ${LINUX_PYTHON} cannot import omnibase_infra and omnimarket." >&2
    echo "       Rebuild the venv: (cd ${OMNI_HOME_RESOLVED}/omniclaude && uv sync)" >&2
    exit 1
  fi

  RENDERED="$(mktemp)"
  trap 'rm -f "${RENDERED}"' EXIT
  PYTHONPATH="${OMNICLAUDE_ROOT}/src" "${LINUX_PYTHON}" \
    -m omniclaude.nodes.node_hook_refusal_record_effect.runtime_drainer_unit_render \
    "${SRC_UNIT}" "${OMNI_HOME_RESOLVED}" "${LINUX_PYTHON}" "${ONEX_STATE_DIR:-${OMNI_HOME_RESOLVED}/.onex_state}" \
    --revision "${REVISION}" --preserve-backlog "${ONEX_HOOK_EMIT_PRESERVE_BACKLOG:-0}" --mode="${1:-}" > "${RENDERED}"
  if command -v systemd-analyze >/dev/null 2>&1 \
    && ! systemd-analyze --user verify "${RENDERED}" >/dev/null 2>&1; then
    # verify also checks that ExecStart exists, so only a unit that systemd
    # itself cannot parse is refused here; re-run it for the detail.
    if systemd-analyze --user verify "${RENDERED}" 2>&1 | grep -qi "unknown section\|unknown key\|failed to parse\|bad unit"; then
      echo "ERROR: rendered unit is not valid:" >&2
      systemd-analyze --user verify "${RENDERED}" >&2 || true
      exit 1
    fi
  fi

  if [[ "${1:-}" == "--dry-run" ]]; then
    echo "--- rendered unit (not installed) ---"
    cat "${RENDERED}"
    exit 0
  fi

  mkdir -p "${UNIT_DIR}" "${OMNI_HOME_RESOLVED}/.onex_state/hooks/logs"
  cp "${RENDERED}" "${DST_UNIT}"
  systemctl --user daemon-reload
  systemctl --user enable --now "${UNIT}"
  # `enable --now` on an already-running unit leaves the old process; a
  # reinstall must pick up the new unit text.
  systemctl --user restart "${UNIT}"

  if command -v loginctl >/dev/null 2>&1 \
    && [[ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != "yes" ]]; then
    loginctl enable-linger "$(id -un)" 2>/dev/null \
      || echo "WARN: could not enable linger; the drainer stops when ${USER:-this user} logs out." >&2
  fi

  echo "Loaded ${UNIT}."
  finish_install "${LINUX_PYTHON}" "${OMNI_HOME_RESOLVED}/.onex_state/hooks/logs/hook-emit-drainer.log"
  exit 0
fi

if [[ "${1:-}" == "--uninstall" ]]; then
  echo "Uninstalling ${LABEL} LaunchAgent..."
  launchctl bootout "gui/${UID_GUI}/${LABEL}" 2>/dev/null || true
  launchctl unload "${DST_PLIST}" 2>/dev/null || true
  rm -f "${DST_PLIST}"
  echo "Done. ${LABEL} uninstalled."
  echo "NOTE: hooks keep appending to the journal. It is bounded (oldest"
  echo "      dropped and counted), so nothing grows without limit, but"
  echo "      nothing publishes until a drainer runs again."
  exit 0
fi

if [[ "${1:-}" == "--status" ]]; then
  echo "Label:   ${LABEL}"
  echo "Plist:   ${DST_PLIST}"
  launchctl print "gui/${UID_GUI}/${LABEL}" 2>/dev/null | sed -n '1,12p' \
    || echo "state:   NOT LOADED"

  print_backlog

  # Validate the plist this command just named. `launchctl print` reports
  # launchd's IN-MEMORY copy, which can be a previous, good version of a file
  # that has since been overwritten -- exactly the state measured on
  # 2026-09-15, where the service looked healthy for two days while the file on
  # disk was a bare JSON array with no KeepAlive. Liveness is not validity.
  #
  # plistlib rather than `plutil` on purpose: it is stdlib, so this check runs
  # wherever python3 does, which is what gives this path a CI home.
  echo "Plist checks:"
  if ! PLIST_PATH="${DST_PLIST}" python3 - <<'PY'
import os
import plistlib
import sys

path = os.environ["PLIST_PATH"]
try:
    with open(path, "rb") as handle:
        payload = plistlib.load(handle)
except FileNotFoundError:
    print("  MISSING: no plist at this path")
    sys.exit(1)
except Exception as exc:  # plistlib raises several unrelated types
    print(f"  INVALID: {type(exc).__name__}: {exc}")
    sys.exit(1)

if not isinstance(payload, dict):
    print(f"  INVALID: top level is {type(payload).__name__}, expected a dict")
    sys.exit(1)

failures = []
if not payload.get("ProgramArguments"):
    failures.append("  MISSING KEY: ProgramArguments")
# KeepAlive is the property that makes a wedged or exited drainer self-healing.
# Without it launchd never restarts the process and the backlog grows silently.
if payload.get("KeepAlive") is not True:
    failures.append("  MISSING KEY: KeepAlive (drainer is NOT self-healing)")
if payload.get("RunAtLoad") is not True:
    failures.append("  MISSING KEY: RunAtLoad")
if payload.get("Label") != "ai.omninode.hook-emit-drainer":
    failures.append(f"  WRONG Label: {payload.get('Label')!r}")

for failure in failures:
    print(failure)
if failures:
    sys.exit(1)
print("  OK: parses, Label/ProgramArguments/KeepAlive/RunAtLoad all present")
PY
  then
    echo "" >&2
    echo "ERROR: the installed plist is invalid or has lost KeepAlive." >&2
    echo "       Reinstall it:" >&2
    echo "         bash omniclaude/scripts/install-hook-emit-drainer.sh" >&2
    exit 1
  fi
  exit 0
fi

# CLAUDE.md rule 11: the literal brew interpreter path. launchd runs with a
# restricted PATH so $(brew --prefix) is unavailable, and the macOS Local
# Network grant is per-binary — a uv-managed interpreter silently
# EHOSTUNREACHes on the LAN publish to the broker.
#
# Resolved here rather than at the top of the file: --uninstall and --status
# launch nothing, so requiring the interpreter for a read-only query is what
# kept this script's tests off every runner in the fleet (ci.yml ignore list,
# OMN-18357).
if [[ -x "/opt/homebrew/bin/python3.13" ]]; then
  BREW_PYTHON="/opt/homebrew/bin/python3.13"   # local-path-ok: rule 11 literal (ARM)
elif [[ -x "/usr/local/bin/python3.13" ]]; then
  BREW_PYTHON="/usr/local/bin/python3.13"      # local-path-ok: rule 11 literal (Intel)
else
  echo "ERROR: brew python3.13 not found at either rule-11 path." >&2
  echo "       Install it (brew install python@3.13) before loading this agent." >&2
  exit 1
fi

# The selected workspace config root is a host deployment fact. launchd does
# not inherit this installer's environment: losing it selects a different
# sibling clone, which may lack the hook-edge broker overlay (OMN-19513).
if [[ -n "${ONEX_WORKSPACE_CONFIG_ROOT:-}" ]] \
  && [[ ! -f "${ONEX_WORKSPACE_CONFIG_ROOT}/config/lab/hook_edge_lane.yaml" ]]; then
  fail "ONEX_WORKSPACE_CONFIG_ROOT lacks config/lab/hook_edge_lane.yaml: ${ONEX_WORKSPACE_CONFIG_ROOT}"
fi

if [[ "${1:-}" != "--dry-run" ]]; then
  export OMNI_HOME="${OMNI_HOME_RESOLVED}"
  export CLAUDE_PLUGIN_DATA="${PLUGIN_DATA}"
  export CLAUDE_PLUGIN_ROOT="${PLUGIN_ROOT}"
  export ONEX_BREW_PYTHON="${BREW_PYTHON}"
  bash "${PLUGIN_ROOT}/hooks/scripts/ensure-plugin-venv.sh"
  if ! bash "${PLUGIN_ROOT}/hooks/scripts/ensure-plugin-venv.sh" --verify; then
    fail "lock-built plugin venv failed exact freshness verification."
  fi
fi

echo "Rendering ${LABEL} plist..."
echo "  OMNI_HOME:   ${OMNI_HOME_RESOLVED}"
echo "  interpreter: ${DAEMON_PYTHON} (Brew-backed plugin venv)"

RENDERED="$(mktemp)"
BACKUP_PLIST=""
trap 'rm -f "${RENDERED}" "${BACKUP_PLIST}"' EXIT

sed -e "s|__OMNI_HOME__|${OMNI_HOME_RESOLVED}|g" \
    -e "s|__HOME__|${HOME}|g" \
    -e "s|__PYTHON__|${DAEMON_PYTHON}|g" \
    "${SRC_PLIST}" \
  | "${BREW_PYTHON}" -c "
import sys
import os
import plistlib
from pathlib import Path
s = sys.stdin.read()
# Flip the shipped Disabled=true to false. Anchored on the Disabled key so a
# stray <true/> elsewhere in the plist (KeepAlive, RunAtLoad) is untouched.
s = s.replace('<key>Disabled</key>\n  <true/>', '<key>Disabled</key>\n  <false/>', 1)
config_root = os.environ.get('ONEX_WORKSPACE_CONFIG_ROOT', '')
state_root = os.environ.get('ONEX_STATE_DIR', '')
if config_root or state_root or os.environ.get('ONEX_HOOK_EMIT_PRESERVE_BACKLOG', '0') == '1':
    payload = plistlib.loads(s.encode('utf-8'))
    if config_root:
        payload['EnvironmentVariables']['ONEX_WORKSPACE_CONFIG_ROOT'] = str(
            Path(config_root).expanduser().resolve()
        )
    if state_root:
        payload['EnvironmentVariables']['ONEX_STATE_DIR'] = state_root
    if os.environ.get('ONEX_HOOK_EMIT_PRESERVE_BACKLOG', '0') == '1':
        payload['ProgramArguments'].append('--preserve-backlog')
    s = plistlib.dumps(payload).decode('utf-8')
sys.stdout.write(s)
" > "${RENDERED}"

if ! grep -q '<key>Disabled</key>' "${RENDERED}"; then
  fail "rendered plist lost its Disabled key — refusing to install."
fi
if grep -q '__OMNI_HOME__\|__HOME__\|__PYTHON__' "${RENDERED}"; then
  fail "rendered plist still contains unexpanded tokens."
fi
if ! plutil -lint "${RENDERED}" >/dev/null; then
  fail "rendered plist is not valid."
fi

if [[ "${1:-}" == "--dry-run" ]]; then
  echo "--- rendered plist (not installed) ---"
  cat "${RENDERED}"
  exit 0
fi

mkdir -p "${LAUNCH_AGENTS}"
# launchd's xpcproxy cannot create logs on the external OMNI_HOME volume
# (sandbox deny, EX_CONFIG 78), so keep its log directory under HOME.
mkdir -p "${HOME}/.omninode/hook-emit-drainer/logs"

had_previous_plist=0
if [[ -e "${DST_PLIST}" ]]; then
  BACKUP_PLIST="$(mktemp "${LAUNCH_AGENTS}/.${LABEL}.previous.XXXXXX")"
  cp "${DST_PLIST}" "${BACKUP_PLIST}" || fail "could not preserve the current LaunchAgent plist."
  had_previous_plist=1
fi

was_loaded=0
launchctl print "gui/${UID_GUI}/${LABEL}" >/dev/null 2>&1 && was_loaded=1

# OMN-17284: `launchctl bootout` returns BEFORE the domain has released the
# label. A bootstrap issued immediately after it fails with
# `Bootstrap failed: 5: Input/output error`, the installer rolls back, and the
# rollback's own bootstrap fails for the same reason -- so a reinstall over a
# RUNNING agent left the machine with no loaded drainer and the previous plist
# restored. Measured twice in a row on 2026-09-15 while repairing this exact
# service. A first install, with nothing loaded, never hits it, which is why it
# survived: the failure only appears on the repair path.
wait_for_label_released() {
  local deadline=$((SECONDS + 30))
  while launchctl print "gui/${UID_GUI}/${LABEL}" >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      echo "ERROR: ${LABEL} still loaded 30s after bootout; refusing to race it." >&2
      return 1
    fi
    sleep 1
  done
  return 0
}

restore_previous_service() {
  launchctl bootout "gui/${UID_GUI}/${LABEL}" 2>/dev/null || true
  wait_for_label_released || return 1
  if [[ "${had_previous_plist}" == "1" ]]; then
    cp "${BACKUP_PLIST}" "${DST_PLIST}" || return 1
  else
    rm -f "${DST_PLIST}"
  fi
  if [[ "${was_loaded}" == "1" ]]; then
    launchctl bootstrap "gui/${UID_GUI}" "${DST_PLIST}" || return 1
    launchctl enable "gui/${UID_GUI}/${LABEL}" || return 1
  fi
}

if ! cp "${RENDERED}" "${DST_PLIST}"; then
  echo "ERROR: could not install the rendered LaunchAgent plist; restoring prior plist." >&2
  if [[ "${had_previous_plist}" == "1" ]]; then
    cp "${BACKUP_PLIST}" "${DST_PLIST}" || echo "ERROR: prior plist restoration failed." >&2
  else
    rm -f "${DST_PLIST}"
  fi
  exit 1
fi

# Stop the old instance only after the candidate plist and its rollback copy
# are ready. Any activation error restores the prior plist and loaded service.
fail_and_restore() {
  echo "ERROR: $1; restoring prior service." >&2
  restore_previous_service || echo "ERROR: prior LaunchAgent restoration failed." >&2
  exit 1
}

launchctl bootout "gui/${UID_GUI}/${LABEL}" 2>/dev/null || true
wait_for_label_released || fail_and_restore "could not unload the running ${LABEL}"
launchctl bootstrap "gui/${UID_GUI}" "${DST_PLIST}" || fail_and_restore "could not bootstrap ${LABEL}"
launchctl enable "gui/${UID_GUI}/${LABEL}" || fail_and_restore "could not enable ${LABEL}"

echo "Loaded ${LABEL}."
finish_install "${DAEMON_PYTHON}" "${HOME}/.omninode/hook-emit-drainer/logs/hook-emit-drainer.log"
echo
echo "Expect at most ONE hook_emit_drainer.py process:"
echo "  pgrep -fl hook_emit_drainer.py"

#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# tick-bundle-uninstall.sh — idempotent launchd uninstaller for the OMN-9036 tick bundle.
#
# Unloads and removes the tick plists under ~/Library/LaunchAgents.
#   ai.omninode.omnidash-lab-dev      (2m) [OMN-19732]
#
# Usage:
#   bash omniclaude/scripts/tick-bundle-uninstall.sh
#   bash omniclaude/scripts/tick-bundle-uninstall.sh --dry-run

set -euo pipefail

LAUNCH_AGENTS="${HOME}/Library/LaunchAgents"
DRY_RUN=false

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=true; shift ;;
    --help|-h)
      echo "Usage: $0 [--dry-run]"
      exit 0
      ;;
    *) echo "ERROR: Unknown argument: $1" >&2; exit 1 ;;
  esac
done

TICKS=(
  # Retired, no longer installed (OMN-28704). Kept here so that a machine which
  # already has this timer can still unload and remove it: removal goes by label
  # and installed file, and needs no template in this repository.
  "ai.omninode.merge-sweep"
  "ai.omninode.dispatch-engine"
  "ai.omninode.unstick-queue"
  "ai.omninode.overseer-verify"
  "ai.omninode.contract-verify"
  "ai.omninode.idle-watchdog"
  "ai.omninode.buildloop"
  "ai.omninode.quick-merge"
  "ai.omninode.baseline-health"
  "ai.omninode.cron-closeout"
  "ai.omninode.nightly-merge-sweep"
  "ai.omninode.canonical-clone-sync"
  "ai.omninode.omnidash-lab-dev"
)

UID_GUI="$(id -u)"
REMOVED=0
ABSENT=0

echo "=== tick-bundle-uninstall [OMN-9036] ==="
echo "LaunchAgents: ${LAUNCH_AGENTS}"
echo "Dry run:      ${DRY_RUN}"
echo ""

for label in "${TICKS[@]}"; do
  dst="${LAUNCH_AGENTS}/${label}.plist"
  if [[ ! -f "${dst}" ]]; then
    echo "  [${label}] absent"
    ABSENT=$((ABSENT + 1))
    continue
  fi

  if [[ "${DRY_RUN}" == "true" ]]; then
    echo "  [${label}] WOULD unload + remove"
    REMOVED=$((REMOVED + 1))
    continue
  fi

  launchctl bootout "gui/${UID_GUI}/${label}" 2>/dev/null || launchctl unload "${dst}" 2>/dev/null || true
  rm -f "${dst}"
  echo "  [${label}] removed"
  REMOVED=$((REMOVED + 1))
done

echo ""
echo "--- summary ---"
echo "  removed: ${REMOVED}"
echo "  absent:  ${ABSENT}"

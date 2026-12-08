#!/bin/bash
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

# =============================================================================
# Alert channel delivery — outcome-checked, fail-loud (OMN-15600)
# =============================================================================
# Single sender shared by every shell alert path in the plugin. Replaces the
# three duplicated, fire-and-forget `curl ... >/dev/null 2>&1` blocks that lived
# in common.sh (slack_notify, notify_hook_degraded) and error-guard.sh.
#
# Why this file exists
# --------------------
# Those three call sites branched only on whether SLACK_WEBHOOK_URL was
# non-empty and discarded the HTTP outcome. The webhook in the canonical env
# had been revoked (Slack answers HTTP 404 / `no_service`), so every hook-health
# alert delivered to nothing while looking identical to a healthy send. The only
# thing that would have reported broken alerting was the alerting.
#
# Three states, not two
# ---------------------
#   0  delivered            — a channel accepted the message
#   1  configured but DEAD   — a channel was configured and none delivered.
#                              Recorded on a durable log AND raised as a local
#                              notification on this machine.
#   2  not configured        — nothing to send through; silent no-op.
# State 1 is the state that did not exist before OMN-15600.
#
# Channel: Slack Web API with a bot token (webhook-independent). The incoming
# webhook (SLACK_WEBHOOK_URL) was retired — it was revoked and never
# regenerated, `#omninode-notifications` already receives live traffic via the
# bot token, and the operator directive is no new Slack app/webhook. Do not
# reintroduce a SLACK_WEBHOOK_URL read here.
#
# Dependencies: curl only. No Python, no jq, no common.sh — error-guard.sh
# sources this before common.sh and some hooks never source common.sh at all.
#
# Usage:
#   source "$(dirname "${BASH_SOURCE[0]}")/alert-channel.sh"
#   alert_channel_send "daemon_startup" "Emit daemon failed to start"
# =============================================================================

# Idempotent source guard — several hooks source both error-guard.sh and
# common.sh, each of which pulls this in.
if [[ -n "${_ONEX_ALERT_CHANNEL_SOURCED:-}" ]]; then
    return 0 2>/dev/null || true
fi
_ONEX_ALERT_CHANNEL_SOURCED=1

_ALERT_CHANNEL_HOST="${HOSTNAME:-$(hostname -s 2>/dev/null || echo unknown)}"

# -----------------------------------------------------------------------------
# Durable failure log
# -----------------------------------------------------------------------------
# Default lives beside the canonical env file so an operator finds it in the
# place they already look. ONEX_ALERT_DELIVERY_LOG overrides it.
alert_channel_failure_log() {
    printf '%s' "${ONEX_ALERT_DELIVERY_LOG:-${HOME}/.omnibase/alert_delivery_failures.log}"
}

# -----------------------------------------------------------------------------
# Local (on-this-machine) fallback notification
# -----------------------------------------------------------------------------
# Mirrors the pattern proven by the Steel battery notifier: a durable log alone
# is not a notification — somebody has to be told at the console. Resolution
# order: explicit override, macOS osascript, Linux notify-send.
alert_channel_local_notifier_cmd() {
    if [[ -n "${ONEX_ALERT_LOCAL_NOTIFY_CMD:-}" ]]; then printf '%s' "${ONEX_ALERT_LOCAL_NOTIFY_CMD}"; return 0; fi
    if [[ -x /usr/bin/osascript ]]; then printf '%s' /usr/bin/osascript; return 0; fi
    if command -v notify-send >/dev/null 2>&1; then command -v notify-send; return 0; fi
    return 1
}

alert_channel_notify_local() {
    local summary="$1"
    local cmd
    cmd="$(alert_channel_local_notifier_cmd)" || return 1
    [[ -n "$cmd" ]] || return 1

    case "$cmd" in
        */osascript)
            # AppleScript string literals: escape backslashes first, then quotes.
            local esc
            esc=$(printf '%s' "$summary" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')
            "$cmd" -e "display notification \"${esc}\" with title \"OmniClaude alerting BROKEN\" subtitle \"alert delivery failed\" sound name \"Sosumi\"" \
                >/dev/null 2>&1 || return 1
            ;;
        */notify-send)
            "$cmd" "OmniClaude alerting BROKEN" "$summary" >/dev/null 2>&1 || return 1
            ;;
        *)
            "$cmd" "$summary" >/dev/null 2>&1 || return 1
            ;;
    esac
    return 0
}

# Record a delivery failure loudly: durable log line + local notification.
# Never returns non-zero — reporting a broken channel must not break a hook.
#
# Usage: alert_channel_record_failure <category> <detail>
alert_channel_record_failure() {
    local category="$1"
    local detail="$2"
    local log_file stamp
    log_file="$(alert_channel_failure_log)"
    mkdir -p "$(dirname "$log_file")" 2>/dev/null || true
    stamp="$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "unknown")"

    printf '%s [alert-channel][%s] DELIVERY FAILED category=%s %s\n' \
        "$stamp" "$_ALERT_CHANNEL_HOST" "$category" "$detail" \
        >> "$log_file" 2>/dev/null || true

    # Rate-limit the console banner so a persistently dead channel does not
    # raise one on every hook invocation. The log line above is never suppressed.
    local rate_dir="${ONEX_ALERT_LOCAL_NOTIFY_RATE_DIR:-${TMPDIR:-/tmp}/omniclaude-alert-channel}"
    mkdir -p "$rate_dir" 2>/dev/null || true
    local rate_file="${rate_dir}/local-notify.last"
    local window="${ONEX_ALERT_LOCAL_NOTIFY_WINDOW_SECONDS:-900}"
    local now
    now=$(date -u +%s 2>/dev/null) || now=0

    if [[ -f "$rate_file" ]]; then
        local last_sent
        last_sent=$(cat "$rate_file" 2>/dev/null) || last_sent=0
        [[ "$last_sent" =~ ^[0-9]+$ ]] || last_sent=0
        if (( now - last_sent < window )); then
            printf '%s   local-notify: SUPPRESSED (within %ss window)\n' \
                "$stamp" "$window" >> "$log_file" 2>/dev/null || true
            return 0
        fi
    fi
    printf '%s' "$now" > "$rate_file" 2>/dev/null || true

    if alert_channel_notify_local "Slack alert delivery failed (${category}) on ${_ALERT_CHANNEL_HOST}. See ${log_file}"; then
        printf '%s   local-notify: OK\n' "$stamp" >> "$log_file" 2>/dev/null || true
    else
        printf '%s   local-notify: FAILED (no local notifier available)\n' \
            "$stamp" >> "$log_file" 2>/dev/null || true
    fi
    return 0
}

# JSON-escape a message body: backslashes first, then quotes, then control chars.
alert_channel_json_escape() {
    printf '%s' "$1" \
        | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' \
        | tr '\n' ' ' | tr '\r' ' ' | tr '\t' ' '
}

# Extract Slack's `"error":"..."` field from a Web API response body, if present.
_alert_channel_slack_error() {
    printf '%s' "$1" \
        | sed -n 's/.*"error"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
        | head -1
}

# -----------------------------------------------------------------------------
# alert_channel_send <category> <text>
# -----------------------------------------------------------------------------
# Returns 0 delivered / 1 configured-but-dead / 2 not configured.
# Never prints a credential: the webhook URL is passed via --url (kept out of
# `ps`) and only HTTP status codes and Slack error slugs reach the log.
alert_channel_send() {
    local category="$1"
    local text="$2"
    local bot_token="${SLACK_BOT_TOKEN:-}"
    local channel_id="${SLACK_CHANNEL_ID:-}"
    local connect_timeout="${ONEX_ALERT_CURL_CONNECT_TIMEOUT:-1}"
    local max_time="${ONEX_ALERT_CURL_MAX_TIME:-2}"

    # Nothing configured at all — genuinely nothing to report.
    if [[ -z "$bot_token" || -z "$channel_id" ]]; then
        return 2
    fi

    if ! command -v curl >/dev/null 2>&1; then
        alert_channel_record_failure "$category" "curl unavailable on PATH"
        return 1
    fi

    local escaped detail=""
    escaped="$(alert_channel_json_escape "$text")"

    # --- Slack Web API via bot token — the sole delivery channel --------------
    # Webhook-independent: survives a webhook revocation, which is the exact
    # failure OMN-15600 was filed for. SLACK_WEBHOOK_URL is retired; there is
    # no fallback channel.
    if [[ -n "$bot_token" && -n "$channel_id" ]]; then
        local api_base resp code body compact
        api_base="${SLACK_API_BASE_URL:-https://slack.com/api}"
        resp=$(curl -sS --connect-timeout "$connect_timeout" --max-time "$max_time" \
            -o - -w $'\n%{http_code}' \
            -H "Authorization: Bearer ${bot_token}" \
            -H 'Content-Type: application/json; charset=utf-8' \
            -d "{\"channel\": \"${channel_id}\", \"text\": \"${escaped}\"}" \
            --url "${api_base}/chat.postMessage" 2>/dev/null) || resp=""
        code="${resp##*$'\n'}"
        body="${resp%$'\n'*}"
        compact="${body// /}"
        # Slack answers HTTP 200 with {"ok":false,"error":"..."} for a revoked
        # token — a status-code-only check would score that as delivered.
        if [[ "$code" == "200" && "$compact" == *'"ok":true'* ]]; then
            return 0
        fi
        local slack_err
        slack_err="$(_alert_channel_slack_error "$body")"
        detail="${detail}chat.postMessage=HTTP_${code:-000}${slack_err:+ slack_error=${slack_err}}; "
    fi

    alert_channel_record_failure "$category" "${detail}message=${text:0:160}"
    return 1
}

# -----------------------------------------------------------------------------
# Alarm-class delivery: credentials resolved, "not configured" is a FAILURE
# -----------------------------------------------------------------------------
# alert_channel_send treats "no Slack credential in the environment" as state 2,
# a silent no-op. That is right for a status notice on a host with no Slack and
# wrong for an ALARM: the operator ruled on 2026-09-29 that an alarm which can
# only print a line nobody reads is worse than the system failing, and OMN-20109
# measured the consequence. The launchd hook-emit drainer, the foreground hook
# runner and the cron canary do not inherit SLACK_BOT_TOKEN / SLACK_CHANNEL_ID
# (launchd hands the drainer ONEX_STATE_DIR, HOME and the workspace-root
# variable and nothing else), so every drop or timeout alarm reached a macOS banner and never Slack.
#
# alert_channel_alarm is the sender for those paths. It resolves the two named
# keys the way hook_edge_lane.read_operator_env_file does for the lane
# credential: from the environment first, then by READING (never sourcing) the
# one operator env file, OMNIBASE_OPERATOR_ENV_FILE or ~/.omnibase/.env, then
# (OMN-24239) from the settings store, signed in with the identity that file
# holds, which is all a lab or runtime host's file keeps. Reading
# named keys keeps the rest of that file's secrets out of this process. A
# credential that cannot be resolved is a recorded delivery failure (durable
# log plus local notification) and returns 1, never 2.
#
# Returns 0 delivered / 1 not delivered (dead channel OR unresolvable credential).
alert_channel_operator_env_file() {
    printf '%s' "${OMNIBASE_OPERATOR_ENV_FILE:-${HOME}/.omnibase/.env}"
}

# _alert_channel_read_key <file> <KEY>: value of the LAST assignment of KEY in a
# KEY=VALUE file, with an optional `export ` prefix and one layer of matching
# quotes removed; empty when the file or the key is absent. Same rules as
# hook_edge_lane.read_operator_env_file (a parity test pins them together).
_alert_channel_read_key() {
    local file="$1" key="$2" line k v last=""
    [[ -r "$file" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
        if [[ "$line" == export[[:space:]]* ]]; then
            line="${line#export}"
            line="${line#"${line%%[![:space:]]*}"}"
        fi
        k="${line%%=*}"
        k="${k%"${k##*[![:space:]]}"}"
        [[ "$k" == "$key" ]] || continue
        v="${line#*=}"
        v="${v#"${v%%[![:space:]]*}"}"
        v="${v%"${v##*[![:space:]]}"}"
        if [[ ${#v} -ge 2 ]]; then
            case "${v:0:1}" in
                \"|\') [[ "${v: -1}" == "${v:0:1}" ]] && v="${v:1:${#v}-2}" ;;
            esac
        fi
        last="$v"
    done < "$file"
    printf '%s' "$last"
}

# _alert_channel_store_read <identity-file> <KEY>: KEY's value from the settings store
# (OMN-24239, operator rulings 2026-12-08: a lab or runtime host keeps no env file, only
# the store address and its machine identity). Signs in with the identity the file
# holds (INFISICAL_ADDR, INFISICAL_CLIENT_ID, INFISICAL_CLIENT_SECRET) and reads KEY from
# the folder ONEX_ALERT_STORE_PATH (URL-encoded, /shared/env when unset) of
# INFISICAL_PROJECT_ID / INFISICAL_ENVIRONMENT_SLUG. curl only: the client pair and the
# access token travel on curl's stdin, never in argv. Empty on any failure.
_alert_channel_store_read() {
    local f="$1" addr tok max="${ONEX_ALERT_STORE_MAX_TIME:-5}"
    addr="$(_alert_channel_read_key "$f" INFISICAL_ADDR)"
    tok="$(printf '{"clientId":"%s","clientSecret":"%s"}' "$(_alert_channel_read_key "$f" INFISICAL_CLIENT_ID)" "$(_alert_channel_read_key "$f" INFISICAL_CLIENT_SECRET)" \
        | curl -sS --max-time "$max" -H 'Content-Type: application/json' --data @- --url "${addr%/}/api/v1/auth/universal-auth/login" 2>/dev/null \
        | sed -n 's/.*"accessToken" *: *"\([^"]*\)".*/\1/p')"
    [[ -n "$addr" && -n "$tok" ]] || return 0
    printf 'header = "Authorization: Bearer %s"\n' "$tok" \
        | curl -sS --max-time "$max" -K - --url "${addr%/}/api/v3/secrets/raw/$2?workspaceId=$(_alert_channel_read_key "$f" INFISICAL_PROJECT_ID)&environment=$(_alert_channel_read_key "$f" INFISICAL_ENVIRONMENT_SLUG)&secretPath=${ONEX_ALERT_STORE_PATH:-%2Fshared%2Fenv}" 2>/dev/null \
        | sed -n 's/.*"secretValue" *: *"\([^"\\]*\)".*/\1/p'
}

alert_channel_alarm() {
    local category="$1"
    local text="$2"
    local token="${SLACK_BOT_TOKEN:-}"
    local channel="${SLACK_CHANNEL_ID:-}"
    local env_file
    env_file="$(alert_channel_operator_env_file)"

    [[ -n "$token" ]] || token="$(_alert_channel_read_key "$env_file" SLACK_BOT_TOKEN)"
    [[ -n "$channel" ]] || channel="$(_alert_channel_read_key "$env_file" SLACK_CHANNEL_ID)"
    # OMN-24239: a host whose env file holds only the store identity reads both from the store.
    [[ -n "$token" ]] || token="$(_alert_channel_store_read "$env_file" SLACK_BOT_TOKEN)"
    [[ -n "$channel" ]] || channel="$(_alert_channel_store_read "$env_file" SLACK_CHANNEL_ID)"

    if [[ -z "$token" || -z "$channel" ]]; then
        alert_channel_record_failure "$category" \
            "ALARM NOT DELIVERED: SLACK_BOT_TOKEN/SLACK_CHANNEL_ID unresolved (not in the environment, not in ${env_file}); message=${text:0:160}"
        return 1
    fi

    local rc=0
    SLACK_BOT_TOKEN="$token" SLACK_CHANNEL_ID="$channel" alert_channel_send "$category" "$text" || rc=$?
    [[ "$rc" -eq 0 ]] && return 0
    return 1
}

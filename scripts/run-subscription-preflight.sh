#!/usr/bin/env bash
set -euo pipefail

umask 077
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
PYTHON="${DAILY_BRIEF_PYTHON:-$BASE_DIR/.venv/bin/python}"
STATE_DIR="${DAILY_BRIEF_STATE_DIR:-$BASE_DIR/state}"
STATE_FILE="${DAILY_BRIEF_STATE_FILE:-$STATE_DIR/daily-brief-subscribers.json}"
MARKER="${DAILY_BRIEF_SUBSCRIPTION_MARKER:-$STATE_DIR/subscription-preflight.ok}"
MANAGER_MODULE="${BRIEF_SUBSCRIPTION_MODULE:-daily_brief_agent.gmail_subscription_manager}"
IMAP_MANAGER_MODULE="${BRIEF_IMAP_SUBSCRIPTION_MODULE:-daily_brief_agent.imap_subscription_manager}"
STATIC_PREFLIGHT_MODULE="${BRIEF_STATIC_PREFLIGHT_MODULE:-daily_brief_agent.static_preflight}"
WEB_SYNC_MODULE="${BRIEF_WEB_SYNC_MODULE:-daily_brief_agent.web_sync}"
UNSUBSCRIBE_URLS_FILE="${DAILY_BRIEF_UNSUBSCRIBE_MAP_FILE:-$STATE_DIR/web-unsubscribe-urls.json}"
ENV_FILE="${DAILY_BRIEF_ENV_FILE:-$BASE_DIR/.env}"
started="$(date +%s)"

has_env_key() {
  local key="$1"
  local current="${!key:-}"
  if [[ -n "$current" ]]; then
    return 0
  fi
  if [[ -r "$ENV_FILE" ]]; then
    local val
    val="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}=" "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- | tr -d "\"'[:space:]\r" || true)"
    if [[ -n "$val" ]]; then
      return 0
    fi
  fi
  return 1
}

export PYTHONPATH="$BASE_DIR/src${PYTHONPATH:+:$PYTHONPATH}"
if [[ ! -x "$PYTHON" ]]; then
  echo "subscription_preflight_error=python_missing" >&2
  exit 1
fi

SUBSCRIPTION_MODE="${DAILY_BRIEF_SUBSCRIPTION_MODE:-}"
if [[ -z "$SUBSCRIPTION_MODE" && -r "$ENV_FILE" ]]; then
  env_mode="$(grep -E '^[[:space:]]*(export[[:space:]]+)?DAILY_BRIEF_SUBSCRIPTION_MODE=' "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- | tr -d "\"'[:space:]\r" || true)"
  SUBSCRIPTION_MODE="$env_mode"
fi
SUBSCRIPTION_MODE="${SUBSCRIPTION_MODE:-gmail}"

mkdir -p "$STATE_DIR"
LOCK_FILE="${DAILY_BRIEF_PREFLIGHT_LOCK:-$STATE_DIR/daily-brief-preflight.lock}"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "subscription_preflight_error=already_running" >&2
    exit 1
  fi
fi

marker_tmp="$(mktemp "$STATE_DIR/.subscription-preflight.XXXXXX")"
cleanup_preflight() {
  local rc=$?
  rm -f "${marker_tmp:-}"
  if (( rc != 0 )); then
    rm -f "$MARKER"
  fi
}
trap cleanup_preflight EXIT

case "$SUBSCRIPTION_MODE" in
  static)
    if ! "$PYTHON" -m "$STATIC_PREFLIGHT_MODULE" --state "$STATE_FILE"; then
      echo "subscription_preflight_error=static_state_failed" >&2
      exit 1
    fi
    ;;
  imap)
    if ! "$PYTHON" -m "$IMAP_MANAGER_MODULE" --state "$STATE_FILE" --journal "$STATE_DIR/imap-command-journal.json"; then
      echo "subscription_preflight_error=imap_manager_failed" >&2
      exit 1
    fi
    ;;
  gmail)
    if ! "$PYTHON" -m "$MANAGER_MODULE"; then
      echo "subscription_preflight_error=manager_failed" >&2
      exit 1
    fi
    ;;
  *)
    echo "subscription_preflight_error=unsupported_mode:$SUBSCRIPTION_MODE" >&2
    exit 1
    ;;
esac

if has_env_key BRIEF_WEB_API_BASE && has_env_key BRIEF_SYNC_TOKEN; then
  if ! "$PYTHON" -m "$WEB_SYNC_MODULE" sync-subscribers --state "$STATE_FILE" --unsubscribe-urls-out "$UNSUBSCRIBE_URLS_FILE"; then
    echo "web_sync_warning=subscriber_sync_failed" >&2
  fi
fi

printf '%s\n' "$(date +%s)" > "$marker_tmp"
chmod 600 "$marker_tmp"
mv -f "$marker_tmp" "$MARKER"
echo "subscription_preflight=ok"
echo "subscription_preflight_seconds=$(( $(date +%s) - started ))"

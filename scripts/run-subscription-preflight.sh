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
ENV_FILE="${DAILY_BRIEF_ENV_FILE:-$BASE_DIR/.env}"
started="$(date +%s)"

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
rm -f "$MARKER"
marker_tmp="$(mktemp "$STATE_DIR/.subscription-preflight.XXXXXX")"
trap 'rm -f "$marker_tmp"' EXIT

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

printf '%s\n' "$(date +%s)" > "$marker_tmp"
chmod 600 "$marker_tmp"
mv -f "$marker_tmp" "$MARKER"
echo "subscription_preflight=ok"
echo "subscription_preflight_seconds=$(( $(date +%s) - started ))"

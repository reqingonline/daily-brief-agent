#!/usr/bin/env bash
set -euo pipefail

umask 077
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
PYTHON="${DAILY_BRIEF_PYTHON:-$BASE_DIR/.venv/bin/python}"
UNIT_NAME="${1:-unknown-unit}"

export PYTHONPATH="$BASE_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

if [[ ! -x "$PYTHON" ]]; then
  echo "alert_warning=python_missing" >&2
  exit 0
fi

journal_tail=""
if command -v journalctl >/dev/null 2>&1; then
  journal_tail="$(journalctl -u "$UNIT_NAME" -n 15 --no-pager -o short-iso 2>/dev/null || true)"
fi

ALERT_UNIT="$UNIT_NAME" ALERT_JOURNAL="$journal_tail" "$PYTHON" - <<'PY' || true
from __future__ import annotations

import os
import re
import smtplib
import ssl
import sys
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from daily_brief_agent.smtp_send import _smtp_config, load_env
from daily_brief_agent.subscriber_store import CHINA_TZ, normalize_sender

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)\S+")
_LONG_SECRET_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")


def _redact(text: str) -> str:
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _LONG_SECRET_RE.sub("[REDACTED_TOKEN]", cleaned)
    return cleaned


def main() -> int:
    try:
        load_env()
        host, port, username, password, sender = _smtp_config()
        recipient_raw = os.environ.get("GMAIL_OWNER") or os.environ.get("EMAIL_ADDRESS") or sender
        recipient = normalize_sender(recipient_raw)
    except Exception as exc:
        print(f"alert_warning=config_unavailable:{type(exc).__name__}", file=sys.stderr)
        return 0

    unit = os.environ.get("ALERT_UNIT", "unknown-unit").strip() or "unknown-unit"
    raw_journal = os.environ.get("ALERT_JOURNAL", "")
    redacted_lines = [line for line in _redact(raw_journal).splitlines() if line.strip()][-15:]
    journal_block = "\n".join(redacted_lines) if redacted_lines else "(no recent journal lines)"

    now_str = datetime.now(CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    sender_domain = sender.rsplit("@", 1)[-1] if "@" in sender else None
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = f"[Daily Brief Alert] {unit} failed"
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    msg.set_content(
        f"Unit: {unit}\n"
        f"Time: {now_str}\n\n"
        "Recent journal (last 15 lines, redacted):\n"
        f"{journal_block}\n"
    )

    try:
        context = ssl.create_default_context()
        if port == 465:
            client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=context, timeout=20)
        else:
            client = smtplib.SMTP(host, port, timeout=20)
        with client:
            if port != 465:
                client.ehlo()
                client.starttls(context=context)
                client.ehlo()
            client.login(username, password)
            client.send_message(msg)
        print(f"failure_alert=sent unit={unit}")
    except Exception as exc:
        print(f"alert_warning=smtp_failed:{type(exc).__name__}", file=sys.stderr)
    return 0


raise SystemExit(main())
PY

#!/usr/bin/env python3
"""免 Google Cloud OAuth 的 IMAP 订阅/退订自动管理器。

仅以只读方式（readonly=True + BODY.PEEK）扫描收件箱近期来信，绝不修改无关邮件的
未读状态、不下载附件、不访问链接；复用 gmail_subscription_manager 的精确指令识别、
发件人安全过滤、CommandJournal 幂等状态机与 SubscriberStore 原子存储，并通过已有
SMTP 凭据自动回复确认邮件。
"""

from __future__ import annotations

import argparse
import email
import imaplib
import os
import re
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from pathlib import Path
from typing import Any

from .command_journal import CommandJournal
from .gmail_subscription_manager import (
    MAX_INLINE_BODY_BYTES,
    MAX_MESSAGES,
    REPLIES,
    _HTMLTextExtractor,
    _SINGLETON_HEADERS,
    exact_command,
    sender_is_safe,
)
from .smtp_send import DEFAULT_ENV_FILE, _smtp_config
from .subscriber_store import StateError, SubscriberStore, normalize_sender


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_FILE = PROJECT_ROOT / "state" / "daily-brief-subscribers.json"
DEFAULT_JOURNAL_FILE = PROJECT_ROOT / "state" / "imap-command-journal.json"
DEFAULT_LOOKBACK_DAYS = 7

_ALLOWED_ENV_KEYS = {
    "GMAIL_OWNER",
    "EMAIL_ADDRESS",
    "EMAIL_PASSWORD",
    "EMAIL_SMTP_HOST",
    "EMAIL_SMTP_PORT",
    "SMTP_FROM",
    "EMAIL_IMAP_HOST",
    "EMAIL_IMAP_PORT",
    "IMAP_LOOKBACK_DAYS",
}
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def load_imap_env(path: str | Path | None = None) -> None:
    """加载允许列表中的 IMAP/SMTP 环境变量，不执行任意 shell 语法。"""

    selected = path or os.environ.get("DAILY_BRIEF_ENV_FILE") or DEFAULT_ENV_FILE
    env_path = Path(selected)
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or key not in _ALLOWED_ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def infer_imap_host(smtp_host: str) -> str:
    """根据 SMTP 主机自动推导常用 IMAP 主机（如 smtp.gmail.com -> imap.gmail.com）。"""

    configured = os.environ.get("EMAIL_IMAP_HOST", "").strip()
    if configured:
        return configured
    lower = smtp_host.strip().lower()
    if lower.startswith("smtp."):
        return "imap." + lower[5:]
    return "imap.gmail.com"


def imap_since_date(days: int, *, now: datetime | None = None) -> str:
    """返回 RFC 3501 标准英文月份格式日期（避免系统 locale 导致非英文月份）。"""

    base = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = base - timedelta(days=max(1, int(days)))
    return f"{cutoff.day:02d}-{_MONTH_ABBR[cutoff.month - 1]}-{cutoff.year:04d}"


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def parse_headers_from_message(msg: Message) -> dict[str, str]:
    """提取小写单值邮件头；若出现重复的敏感单值头则拒绝。"""

    result: dict[str, str] = {}
    for raw_name, raw_value in msg.items():
        name = raw_name.strip().lower()
        if not name:
            continue
        if name in result and name in _SINGLETON_HEADERS:
            raise ValueError("message contains a duplicated singleton header")
        if name not in result:
            result[name] = decode_mime_header(raw_value)
    return result


def _decode_part_bytes(part: Message) -> str:
    raw = part.get_payload(decode=True)
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    raw = bytes(raw[:MAX_INLINE_BODY_BYTES])
    charset = part.get_content_charset() or "utf-8"
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def extract_safe_body_from_message(msg: Message) -> str:
    """仅提取内联 text/plain 或 text/html 正文，跳过附件与嵌套邮件。"""

    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            if part.get_content_maintype() == "message" or part.get_filename():
                continue
            disposition = str(part.get_content_disposition() or "").lower()
            if disposition == "attachment":
                continue
            ctype = part.get_content_type().lower()
            if ctype == "text/plain":
                plain_parts.append(_decode_part_bytes(part))
            elif ctype == "text/html":
                html_parts.append(_decode_part_bytes(part))
    else:
        if not msg.get_filename() and str(msg.get_content_disposition() or "").lower() != "attachment":
            ctype = msg.get_content_type().lower()
            if ctype == "text/plain":
                plain_parts.append(_decode_part_bytes(msg))
            elif ctype == "text/html":
                html_parts.append(_decode_part_bytes(msg))

    if plain_parts:
        return "\n".join(plain_parts)[:MAX_INLINE_BODY_BYTES]

    rendered: list[str] = []
    for source in html_parts:
        parser = _HTMLTextExtractor()
        try:
            parser.feed(source)
            rendered.append(parser.text())
        except Exception:
            continue
    return "\n".join(rendered)[:MAX_INLINE_BODY_BYTES]


_MSG_ID_TOKEN_RE = re.compile(r"<[^<>\s]{1,200}>")


def build_reply_email(
    *,
    sender_address: str,
    recipient: str,
    original_subject: str,
    original_message_id: str,
    original_references: str,
    outcome: str,
) -> EmailMessage:
    reply = EmailMessage()
    reply["From"] = normalize_sender(sender_address)
    reply["To"] = normalize_sender(recipient)
    cleaned_subject = " ".join((original_subject or "").split())
    if cleaned_subject.lower().startswith("re:"):
        reply["Subject"] = cleaned_subject
    elif cleaned_subject:
        reply["Subject"] = f"Re: {cleaned_subject}"
    else:
        reply["Subject"] = "Re: 每日大事与市场简报订阅"
    clean_msg_ids = _MSG_ID_TOKEN_RE.findall(original_message_id or "")
    in_reply_to = clean_msg_ids[0] if clean_msg_ids else ""
    clean_refs = _MSG_ID_TOKEN_RE.findall(original_references or "")[-20:]
    if in_reply_to:
        reply["In-Reply-To"] = in_reply_to
        if in_reply_to not in clean_refs:
            clean_refs.append(in_reply_to)
    if clean_refs:
        reply["References"] = " ".join(clean_refs)
    reply["Auto-Submitted"] = "auto-replied"
    reply.set_content(REPLIES[outcome] + "\n")
    return reply


def send_reply_via_smtp(message: EmailMessage) -> None:
    host, port, username, password, _sender = _smtp_config()
    context = ssl.create_default_context()
    if port == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=context, timeout=60)
    else:
        client = smtplib.SMTP(host, port, timeout=60)
    with client:
        if port != 465:
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(username, password)
        client.send_message(message)


def _extract_uidvalidity(imap_client: Any) -> str:
    try:
        typ, data = imap_client.response("UIDVALIDITY")
        if typ and data and data[0]:
            raw = data[0].decode("ascii", errors="ignore") if isinstance(data[0], bytes) else str(data[0])
            digits = re.sub(r"[^0-9]", "", raw)
            if digits:
                return digits
    except Exception:
        pass
    return "0"


def _first_bytes_payload(fetch_data: Any) -> bytes:
    if not isinstance(fetch_data, list):
        return b""
    for item in fetch_data:
        if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
            return bytes(item[1])
    return b""


def process_imap_subscriptions(
    *,
    imap_client: Any,
    store: SubscriberStore,
    journal: CommandJournal,
    owner: str,
    reply_sender: str,
    send_reply_fn: Any = send_reply_via_smtp,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    max_messages: int = MAX_MESSAGES,
) -> dict[str, int]:
    """扫描只读收件箱、处理精确 订阅/退订 指令并发送确认回复。"""

    status, _ = imap_client.select("INBOX", readonly=True)
    if status != "OK":
        raise RuntimeError("imap_select_inbox_failed")

    uidvalidity = _extract_uidvalidity(imap_client)
    since_token = imap_since_date(lookback_days)
    search_status, search_data = imap_client.uid("SEARCH", None, "SINCE", since_token)
    if search_status != "OK":
        raise RuntimeError("imap_search_failed")

    raw_uids = search_data[0].decode("ascii", errors="ignore").split() if search_data and search_data[0] else []
    # 只看最近 max_messages 封，并按 UID 升序（从旧到新）执行，保证先订阅后退订的时序正确
    uids = sorted(raw_uids, key=lambda u: int(u) if u.isdigit() else 0)[-max_messages:]

    stats = {
        "scanned": 0,
        "commands_applied": 0,
        "replies_sent": 0,
        "reply_failures": 0,
        "skipped": 0,
    }

    for uid in uids:
        if not uid.isdigit():
            continue
        stats["scanned"] += 1
        journal_id = f"imap_{uidvalidity}_{uid}"
        existing = journal.get(journal_id)
        if existing is not None and existing.get("phase") == "labeled":
            stats["skipped"] += 1
            continue

        # 仅抓取完整邮件前 256 KB（BODY.PEEK 绝不把邮件标为已读）
        fetch_status, fetch_data = imap_client.uid("FETCH", uid, f"(BODY.PEEK[]<0.{MAX_INLINE_BODY_BYTES}>)")
        if fetch_status != "OK":
            stats["skipped"] += 1
            continue
        raw_email = _first_bytes_payload(fetch_data)
        if not raw_email:
            stats["skipped"] += 1
            continue

        msg = email.message_from_bytes(raw_email)
        try:
            headers = parse_headers_from_message(msg)
        except ValueError:
            stats["skipped"] += 1
            continue

        if not sender_is_safe(headers, owner):
            stats["skipped"] += 1
            continue

        subject = headers.get("subject", "")
        body = extract_safe_body_from_message(msg)
        command = exact_command(subject, body)
        if command is None:
            stats["skipped"] += 1
            continue

        sender = normalize_sender(headers.get("from", ""))
        outcome = store.preview(sender, command)
        record = journal.prepare(
            journal_id,
            command=command,
            outcome=outcome,
            thread_id=journal_id,
            reply_message_id="",
        )

        if record["phase"] == "prepared":
            store.apply(sender, command)
            record = journal.advance(journal_id, "state_applied")
            stats["commands_applied"] += 1

        if record["phase"] == "state_applied":
            try:
                reply_msg = build_reply_email(
                    sender_address=reply_sender,
                    recipient=sender,
                    original_subject=subject,
                    original_message_id=headers.get("message-id", ""),
                    original_references=headers.get("references", ""),
                    outcome=record["outcome"],
                )
                send_reply_fn(reply_msg)
            except Exception as exc:
                stats["reply_failures"] += 1
                print(
                    f"imap_reply_warning=reply_failed:{type(exc).__name__}",
                    file=sys.stderr,
                )
                continue
            record = journal.advance(journal_id, "replied")
            stats["replies_sent"] += 1

        if record["phase"] == "replied":
            journal.advance(journal_id, "labeled")

    journal.prune_labeled(max_age_days=max(8, int(lookback_days) + 2))
    stats["recipient_count"] = len(store.read().get("subscribers", []))
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_FILE)
    parser.add_argument("--journal", type=Path, default=DEFAULT_JOURNAL_FILE)
    parser.add_argument("--lookback-days", type=int, default=0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        load_imap_env()
        smtp_host, _smtp_port, username, password, reply_sender = _smtp_config()
        owner = normalize_sender(os.environ.get("GMAIL_OWNER") or username)
        imap_host = infer_imap_host(smtp_host)
        imap_port = int(os.environ.get("EMAIL_IMAP_PORT", "993"))
        lookback_days = args.lookback_days or int(os.environ.get("IMAP_LOOKBACK_DAYS", str(DEFAULT_LOOKBACK_DAYS)))
        store = SubscriberStore(args.state, expected_owner=owner)
        store.read()  # 提前校验状态文件格式与 owner 一致性
        journal = CommandJournal(args.journal)
    except (OSError, StateError, RuntimeError, ValueError) as exc:
        print(f"imap_subscription_error=config_invalid:{type(exc).__name__}", file=sys.stderr)
        return 1

    try:
        with imaplib.IMAP4_SSL(imap_host, imap_port, timeout=30) as imap_client:
            login_status, _ = imap_client.login(username, password)
            if login_status != "OK":
                raise RuntimeError("imap_login_failed")
            stats = process_imap_subscriptions(
                imap_client=imap_client,
                store=store,
                journal=journal,
                owner=owner,
                reply_sender=reply_sender,
                lookback_days=lookback_days,
            )
    except Exception as exc:
        print(f"imap_subscription_error={type(exc).__name__}", file=sys.stderr)
        return 1

    print(
        "subscription_mode=imap "
        f"scanned={stats['scanned']} "
        f"commands_applied={stats['commands_applied']} "
        f"replies_sent={stats['replies_sent']} "
        f"recipient_count={stats['recipient_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

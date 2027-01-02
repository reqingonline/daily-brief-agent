from __future__ import annotations

import contextlib
import email.mime.multipart
import email.mime.text
import io
import smtplib
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from daily_brief_agent.command_journal import CommandJournal
from daily_brief_agent.imap_subscription_manager import (
    build_reply_email,
    extract_safe_body_from_message,
    imap_since_date,
    infer_imap_host,
    process_imap_subscriptions,
)
from daily_brief_agent.subscriber_store import SubscriberStore


def _make_raw_email(
    *,
    sender: str,
    subject: str,
    body: str,
    message_id: str,
    extra_headers: dict[str, str] | None = None,
    html_only: bool = False,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "owner@example.com"
    msg["Subject"] = subject
    msg["Message-ID"] = message_id
    for k, v in (extra_headers or {}).items():
        msg[k] = v
    if html_only:
        msg.set_content(body, subtype="html")
    else:
        msg.set_content(body)
    return msg.as_bytes()


class _FakeImapClient:
    def __init__(self, messages: dict[str, bytes], uidvalidity: str = "123456") -> None:
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.selected_readonly: bool | None = None
        self.fetch_specs: list[str] = []

    def select(self, mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        assert mailbox == "INBOX"
        self.selected_readonly = readonly
        return "OK", [str(len(self.messages)).encode("ascii")]

    def response(self, code: str) -> tuple[str, list[bytes]]:
        if code == "UIDVALIDITY":
            return "UIDVALIDITY", [self.uidvalidity.encode("ascii")]
        return code, [b""]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        if command == "SEARCH":
            joined = " ".join(self.messages.keys()).encode("ascii")
            return "OK", [joined]
        if command == "FETCH":
            uid_key = str(args[0])
            self.fetch_specs.append(str(args[1]))
            raw = self.messages.get(uid_key, b"")
            return "OK", [(b"1 (BODY[] {100}", raw)]
        raise AssertionError(f"Unexpected IMAP command: {command}")


class ImapSubscriptionManagerTests(unittest.TestCase):
    def test_imap_helpers_format_english_since_and_infer_host(self) -> None:
        since = imap_since_date(7, now=datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(since, "24-Dec-2026")
        self.assertEqual(infer_imap_host("smtp.gmail.com"), "imap.gmail.com")
        self.assertEqual(infer_imap_host("smtp.qq.com"), "imap.qq.com")

    def test_extract_safe_body_ignores_attachments(self) -> None:
        msg = email.mime.multipart.MIMEMultipart()
        msg.attach(email.mime.text.MIMEText("普通咨询，不是指令", "plain", "utf-8"))
        attachment = email.mime.text.MIMEText("订阅", "plain", "utf-8")
        attachment.add_header("Content-Disposition", "attachment", filename="cmd.txt")
        msg.attach(attachment)
        self.assertEqual(extract_safe_body_from_message(msg).strip(), "普通咨询，不是指令")

    def test_subscribe_unsubscribe_filter_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-imap-") as raw_root:
            root = Path(raw_root)
            store = SubscriberStore(root / "subs.json", expected_owner="owner@example.com")
            store.initialize(
                {
                    "version": 1,
                    "owner": "owner@example.com",
                    "fixed_recipients": [],
                    "subscribers": ["initial@example.com"],
                    "updated_at": "2026-12-31T00:00:00+08:00",
                }
            )
            journal = CommandJournal(root / "imap-journal.json")
            replies: list[EmailMessage] = []

            raw_messages = {
                # 1. 普通个人邮箱订阅
                "101": _make_raw_email(
                    sender="Alice <alice@example.org>",
                    subject="订阅",
                    body="订阅",
                    message_id="<m101@example.org>",
                ),
                # 2. 自动化/noreply 发件人即使写“订阅”也必须忽略
                "102": _make_raw_email(
                    sender="noreply@example.org",
                    subject="订阅",
                    body="订阅",
                    message_id="<m102@example.org>",
                ),
                # 3. 普通聊天邮件非精确指令忽略
                "103": _make_raw_email(
                    sender="bob@example.org",
                    subject="你好",
                    body="我想了解一下怎么订阅你们的日报",
                    message_id="<m103@example.org>",
                ),
                # 4. 已有订阅者发送 HTML 退订
                "104": _make_raw_email(
                    sender="initial@example.com",
                    subject="Re: 每日大事与市场简报",
                    body="<div>退订</div><blockquote>历史引用</blockquote>",
                    message_id="<m104@example.com>",
                    html_only=True,
                ),
            }
            fake_imap = _FakeImapClient(raw_messages)

            stats1 = process_imap_subscriptions(
                imap_client=fake_imap,
                store=store,
                journal=journal,
                owner="owner@example.com",
                reply_sender="owner@example.com",
                send_reply_fn=replies.append,
            )

            self.assertTrue(fake_imap.selected_readonly)
            self.assertTrue(all("BODY.PEEK" in spec for spec in fake_imap.fetch_specs))
            self.assertEqual(stats1["commands_applied"], 2)
            self.assertEqual(stats1["replies_sent"], 2)
            self.assertEqual(store.read()["subscribers"], ["alice@example.org"])
            self.assertEqual(len(replies), 2)
            self.assertIn("06:00、18:00", replies[0].get_content())
            self.assertIn("退订成功", replies[1].get_content())

            # 第二次轮询完全幂等：不重复改名单、不重复回信
            stats2 = process_imap_subscriptions(
                imap_client=fake_imap,
                store=store,
                journal=journal,
                owner="owner@example.com",
                reply_sender="owner@example.com",
                send_reply_fn=replies.append,
            )
            self.assertEqual(stats2["commands_applied"], 0)
            self.assertEqual(stats2["replies_sent"], 0)
            self.assertEqual(len(replies), 2)

    def test_build_reply_email_sanitizes_folded_references_and_message_id(self) -> None:
        reply = build_reply_email(
            sender_address="owner@example.com",
            recipient="reader@example.org",
            original_subject="Re: 每日大事\r\n 简报",
            original_message_id=" <msg-3@example.org>\r\n ",
            original_references="<msg-1@example.org>\r\n\t<msg-2@example.org>\n  junk-token",
            outcome="new_subscription",
        )
        self.assertEqual(reply["In-Reply-To"], "<msg-3@example.org>")
        self.assertEqual(
            reply["References"],
            "<msg-1@example.org> <msg-2@example.org> <msg-3@example.org>",
        )
        self.assertNotIn("\r", reply["References"])
        self.assertNotIn("\n", reply["References"])

    def test_process_imap_subscriptions_isolates_reply_failure(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-imap-fail-") as raw_root:
            root = Path(raw_root)
            store = SubscriberStore(root / "subs.json", expected_owner="owner@example.com")
            store.initialize(
                {
                    "version": 1,
                    "owner": "owner@example.com",
                    "fixed_recipients": [],
                    "subscribers": [],
                    "updated_at": "2026-12-31T00:00:00+08:00",
                }
            )
            journal = CommandJournal(root / "imap-journal.json")
            raw_messages = {
                "201": _make_raw_email(
                    sender="bounce@example.org",
                    subject="订阅",
                    body="订阅",
                    message_id="<m201@example.org>",
                ),
                "202": _make_raw_email(
                    sender="good@example.org",
                    subject="订阅",
                    body="订阅",
                    message_id="<m202@example.org>",
                ),
            }
            fake_imap = _FakeImapClient(raw_messages)
            sent_to: list[str] = []

            def flaky_send(msg: EmailMessage) -> None:
                if msg["To"] == "bounce@example.org":
                    raise smtplib.SMTPDataError(550, b"mailbox unavailable")
                sent_to.append(str(msg["To"]))

            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                stats = process_imap_subscriptions(
                    imap_client=fake_imap,
                    store=store,
                    journal=journal,
                    owner="owner@example.com",
                    reply_sender="owner@example.com",
                    send_reply_fn=flaky_send,
                )

            self.assertEqual(stats["commands_applied"], 2)
            self.assertEqual(stats["replies_sent"], 1)
            self.assertEqual(stats["reply_failures"], 1)
            self.assertEqual(sent_to, ["good@example.org"])
            self.assertEqual(
                store.read()["subscribers"],
                ["bounce@example.org", "good@example.org"],
            )
            err_text = stderr_buf.getvalue()
            self.assertIn("imap_reply_warning=reply_failed:SMTPDataError", err_text)
            self.assertNotIn("bounce@example.org", err_text)


if __name__ == "__main__":
    unittest.main()

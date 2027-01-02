from __future__ import annotations

import contextlib
import io
import json
import os
import smtplib
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from daily_brief_agent import smtp_send
from daily_brief_agent.smtp_send import build_message, split_subject_body


class SMTPMessageTests(unittest.TestCase):
    def test_split_subject_body_uses_generated_subject(self) -> None:
        subject, body = split_subject_body(
            "\nSubject: 每日大事与市场简报 - 2026-07-28 17:00 中国时间\n\n<html>正文</html>",
            "fallback",
        )
        self.assertEqual(subject, "每日大事与市场简报 - 2026-07-28 17:00 中国时间")
        self.assertEqual(body, "<html>正文</html>\n")

    def test_html_message_has_plain_and_html_alternatives(self) -> None:
        content = (
            "<html><body><h1>每日大事</h1><section><h2>全球重大事件</h2>"
            "<p>测试正文</p></section></body></html>"
        )
        message = build_message("sender@example.com", "reader@example.com", content, "测试")
        self.assertTrue(message.is_multipart())
        self.assertEqual(message.get_content_type(), "multipart/alternative")
        alternatives = list(message.iter_parts())
        self.assertEqual([part.get_content_type() for part in alternatives], ["text/plain", "text/html"])
        self.assertIn("全球重大事件", alternatives[0].get_content())
        self.assertIn("<html>", alternatives[1].get_content())

    def test_plain_text_message_stays_single_part(self) -> None:
        message = build_message(
            "sender@example.com",
            "reader@example.com",
            "普通文本正文\n",
            "测试",
        )
        self.assertFalse(message.is_multipart())
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertTrue(message["Date"])
        self.assertIn("@example.com>", str(message["Message-ID"]))

    def test_send_all_reconnects_once_on_server_disconnected(self) -> None:
        delivered: list[str] = []
        created_clients: list[Any] = []

        class _FakeSMTP:
            def __init__(self, fail_first_on_second: bool) -> None:
                self.fail_first_on_second = fail_first_on_second
                self.closed = False

            def send_message(self, msg: Any) -> None:
                recipient = str(msg["To"])
                if self.fail_first_on_second and recipient == "second@example.com":
                    self.fail_first_on_second = False
                    raise smtplib.SMTPServerDisconnected("connection unexpectedly closed")
                delivered.append(recipient)

            def quit(self) -> None:
                self.closed = True

            def close(self) -> None:
                self.closed = True

        def fake_open(*_args: Any, **_kwargs: Any) -> _FakeSMTP:
            client = _FakeSMTP(fail_first_on_second=(len(created_clients) == 0))
            created_clients.append(client)
            return client

        env = {
            "EMAIL_ADDRESS": "sender@example.com",
            "EMAIL_PASSWORD": "app-password",
            "SMTP_FROM": "sender@example.com",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(smtp_send, "_open_smtp_client", side_effect=fake_open),
        ):
            success, failed = smtp_send.send_all(
                ["first@example.com", "second@example.com", "third@example.com"],
                "正文\n",
                "标题",
            )

        self.assertEqual((success, failed), (3, 0))
        self.assertEqual(len(created_clients), 2)
        self.assertEqual(delivered, ["first@example.com", "second@example.com", "third@example.com"])

    def test_main_exit_codes_for_all_ok_partial_and_all_failed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-smtp-rc-") as raw_root:
            root = Path(raw_root)
            msg_file = root / "brief.md"
            msg_file.write_text("Subject: 测试标题\n\n正文\n", encoding="utf-8")
            state_file = root / "subs.json"
            state_file.write_text(
                json.dumps({"subscribers": ["a@example.com", "b@example.com"]}),
                encoding="utf-8",
            )
            env = {
                "DAILY_BRIEF_ENV_FILE": str(root / "missing.env"),
                "EMAIL_ADDRESS": "sender@example.com",
                "EMAIL_PASSWORD": "secret",
            }

            for fake_result, expected_rc in (((2, 0), 0), ((1, 1), 2), ((0, 2), 1)):
                with self.subTest(fake_result=fake_result, expected_rc=expected_rc):
                    out_buf = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env, clear=True),
                        mock.patch.object(smtp_send, "send_all", return_value=fake_result),
                        contextlib.redirect_stdout(out_buf),
                    ):
                        rc = smtp_send.main([str(msg_file), str(state_file)])
                    self.assertEqual(rc, expected_rc)
                    self.assertIn(
                        f"send_success={fake_result[0]} send_failed={fake_result[1]}",
                        out_buf.getvalue(),
                    )


if __name__ == "__main__":
    unittest.main()

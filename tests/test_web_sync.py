from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from daily_brief_agent import smtp_send, web_sync


SAMPLE_MORNING_BRIEF = """Subject: 每日大事与市场简报 - 2026-08-04 06:00 中国时间
<!DOCTYPE html>
<html>
<body>
<div data-daily-brief-usage="1" style="font-size:12px;">本期生成统计：模型 <strong>test-model</strong>｜Token 总计 <strong>12,345</strong></div>
<script type="text/javascript">alert("xss")</script>
<h2>一、本期 5 个要点</h2>
<ol>
  <li><strong>全球贸易</strong>：主要经济体公布最新季度出口数据。</li>
  <li>科技行业发布新一轮算力芯片路线图。</li>
  <li>国际能源署更新原油需求展望。</li>
  <li>央行维持基准利率不变并释放温和信号。</li>
  <li>多地气象部门发布极端高温预警。</li>
</ol>
<h2>二、全球重大事件</h2>
<h3>1.【经济】测试事件</h3>
<p>正文内容。</p>
</body>
</html>
"""

SAMPLE_EVENING_BRIEF = """Subject: 每日大事与市场简报 - 2026-08-04 17:30 中国时间
<html>
<body>
<h2>一、本期 5 个要点</h2>
<p>要点甲：晚间宏观更新。</p>
<p>要点乙：盘中科技股动态。</p>
<h2>二、全球重大事件</h2>
<p>晚间正文。</p>
</body>
</html>
"""


class _MockBriefServer:
    """本地零外网 mock HTTP 服务器，完整记录 5 个内部接口的请求与鉴权头。"""

    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.requests: list[dict[str, Any]] = []
        self.publish_status = 200
        self.publish_response: dict[str, Any] = {"ok": True, "issue_key": "2026-08-04-morning"}
        self.pending_items: list[dict[str, Any]] = []
        self.active_subscribers: list[dict[str, str]] = []
        self.unsubscribed_emails: list[str] = []
        self.acked_ids: list[int] = []
        self.synced_unsubscribes: list[str] = []

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _read_json(self) -> Any:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw else None

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def _check_auth(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {parent.expected_token}":
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def do_GET(self) -> None:
                parent.requests.append(
                    {
                        "method": "GET",
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": None,
                    }
                )
                if not self._check_auth():
                    return
                if self.path == "/api/brief/internal/pending":
                    self._send_json(200, {"items": parent.pending_items})
                    return
                if self.path == "/api/brief/internal/oversized":
                    payload = b'{"data":"' + (b"x" * (web_sync.MAX_RESPONSE_BYTES + 16)) + b'"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/api/brief/internal/subscribers":
                    self._send_json(
                        200,
                        {
                            "active": parent.active_subscribers,
                            "unsubscribed": parent.unsubscribed_emails,
                            "active_count": len(parent.active_subscribers),
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:
                payload = self._read_json()
                parent.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "auth": self.headers.get("Authorization", ""),
                        "body": payload,
                    }
                )
                if not self._check_auth():
                    return
                if self.path == "/api/brief/internal/publish":
                    self._send_json(parent.publish_status, parent.publish_response)
                    return
                if self.path == "/api/brief/internal/pending/ack":
                    ids = payload.get("ids", []) if isinstance(payload, dict) else []
                    parent.acked_ids.extend(ids)
                    self._send_json(200, {"ok": True, "acked": len(ids)})
                    return
                if self.path == "/api/brief/internal/sync-unsubscribes":
                    emails = payload.get("emails", []) if isinstance(payload, dict) else []
                    parent.synced_unsubscribes.extend(emails)
                    self._send_json(200, {"ok": True, "updated": len(emails)})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class WebSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory(prefix="web-sync-test-")
        self.addCleanup(self.tempdir.cleanup)
        self.root = Path(self.tempdir.name)
        self.token = "test-sync-bearer-secret-9988"
        self.mock_server = _MockBriefServer(self.token)
        self.addCleanup(self.mock_server.close)

    def _run_cli(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = web_sync.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_parse_brief_morning_and_evening(self) -> None:
        morning = web_sync.parse_brief_for_publish(SAMPLE_MORNING_BRIEF)
        self.assertEqual(morning["issue_key"], "2026-08-04-morning")
        self.assertEqual(morning["published_at"], "2026-08-04T06:00:00+08:00")
        self.assertEqual(morning["edition"], "早间版")
        self.assertEqual(morning["subject"], "每日大事与市场简报 - 2026-08-04 06:00 中国时间")
        self.assertEqual(len(morning["highlights"]), 5)
        self.assertIn("主要经济体公布最新季度出口数据", morning["highlights"][0])
        self.assertIn("本期生成统计", morning["usage_text"])
        self.assertIn("12,345", morning["usage_text"])
        self.assertNotIn("<script", morning["html_content"].lower())
        self.assertNotIn("alert(", morning["html_content"])
        self.assertIn("全球重大事件", morning["html_content"])

        evening = web_sync.parse_brief_for_publish(SAMPLE_EVENING_BRIEF)
        self.assertEqual(evening["issue_key"], "2026-08-04-evening")
        self.assertEqual(evening["published_at"], "2026-08-04T17:30:00+08:00")
        self.assertEqual(evening["edition"], "晚间版")
        self.assertEqual(len(evening["highlights"]), 2)
        self.assertEqual(evening["usage_text"], "")

    def test_publish_subcommand_posts_contract_and_hides_token(self) -> None:
        msg_path = self.root / "brief.md"
        msg_path.write_text(SAMPLE_MORNING_BRIEF, encoding="utf-8")

        env = {
            "BRIEF_WEB_API_BASE": f"{self.mock_server.base_url}/",
            "BRIEF_SYNC_TOKEN": self.token,
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        code, out, err = self._run_cli(["publish", "--message", str(msg_path)], env)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("web_publish=ok issue_key=2026-08-04-morning", out)
        self.assertNotIn(self.token, out)

        self.assertEqual(len(self.mock_server.requests), 1)
        req = self.mock_server.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/api/brief/internal/publish")
        self.assertEqual(req["auth"], f"Bearer {self.token}")
        body = req["body"]
        self.assertEqual(
            set(body.keys()),
            {
                "issue_key",
                "published_at",
                "edition",
                "subject",
                "highlights",
                "usage_text",
                "html_content",
            },
        )
        self.assertEqual(body["edition"], "早间版")
        self.assertEqual(len(body["highlights"]), 5)

    def test_publish_http_error_sanitizes_output(self) -> None:
        msg_path = self.root / "brief.md"
        msg_path.write_text(SAMPLE_MORNING_BRIEF, encoding="utf-8")
        self.mock_server.publish_status = 503
        self.mock_server.publish_response = {"ok": False, "error": "disabled"}

        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        code, out, err = self._run_cli(["publish", "--message", str(msg_path)], env)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("web_sync_error=http_error:503", err)
        self.assertNotIn(self.token, err)

    def test_send_confirmations_sends_and_acks_without_logging_secrets(self) -> None:
        self.mock_server.pending_items = [
            {
                "id": 11,
                "email": "Alice@Example.COM",
                "confirm_token": "tok-confirm-11",
                "confirm_url": "https://blog.example.com/brief/confirm?token=tok-confirm-11",
                "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=tok-unsub-11",
            },
            {
                "id": 12,
                "email": "bob@example.org",
                "confirm_token": "tok-confirm-12",
                "confirm_url": "https://blog.example.com/brief/confirm?token=tok-confirm-12",
                "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=tok-unsub-12",
            },
        ]

        captured_messages: list[tuple[int, Any]] = []

        def fake_send_batch(batch: list[tuple[int, Any]]) -> list[int]:
            captured_messages.extend(batch)
            return [item_id for item_id, _msg in batch]

        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "EMAIL_ADDRESS": "sender@example.com",
            "EMAIL_PASSWORD": "app-password-secret",
            "SMTP_FROM": "sender@example.com",
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        with mock.patch.object(web_sync, "_send_messages_via_smtp", side_effect=fake_send_batch):
            code, out, err = self._run_cli(["send-confirmations"], env)

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.strip(), "web_confirmations=ok fetched=2 sent=2 acked=2")
        # 严格校验日志零泄漏
        for sensitive in (
            self.token,
            "alice@example.com",
            "Alice@Example.COM",
            "bob@example.org",
            "tok-confirm-11",
            "tok-unsub-11",
            "app-password-secret",
        ):
            self.assertNotIn(sensitive, out)
            self.assertNotIn(sensitive, err)

        self.assertEqual(self.mock_server.acked_ids, [11, 12])
        self.assertEqual(len(captured_messages), 2)
        first_msg = captured_messages[0][1]
        self.assertEqual(first_msg["To"], "alice@example.com")
        self.assertIsNone(first_msg["Auto-Submitted"])
        self.assertIsNone(first_msg["List-Unsubscribe"])
        self.assertTrue(first_msg["Date"])
        self.assertTrue(first_msg["Message-ID"])
        parts = list(first_msg.iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html"])
        self.assertIn("24 小时", parts[0].get_content())
        self.assertIn("tok-confirm-11", parts[0].get_content())
        self.assertIn("tok-confirm-11", parts[1].get_content())
        self.assertIn("tok-unsub-11", parts[1].get_content())

    def test_send_confirmations_otp_code_zero_links_and_no_secret_leak(self) -> None:
        self.mock_server.pending_items = [
            {
                "id": 21,
                "email": "OtpUser@Example.COM",
                "verify_code": "482916",
                "expires_in_minutes": 15,
                "confirm_token": "tok-legacy-21",
                "confirm_url": "https://blog.example.com/brief/confirm?token=tok-legacy-21",
                "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=tok-unsub-21",
            }
        ]

        captured_messages: list[tuple[int, Any]] = []

        def fake_send_batch(batch: list[tuple[int, Any]]) -> list[int]:
            captured_messages.extend(batch)
            return [item_id for item_id, _msg in batch]

        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "EMAIL_ADDRESS": "sender@example.com",
            "EMAIL_PASSWORD": "app-password-secret",
            "SMTP_FROM": "sender@example.com",
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        with mock.patch.object(web_sync, "_send_messages_via_smtp", side_effect=fake_send_batch):
            code, out, err = self._run_cli(["send-confirmations"], env)

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.strip(), "web_confirmations=ok fetched=1 sent=1 acked=1")
        for sensitive in (
            self.token,
            "482916",
            "otpuser@example.com",
            "OtpUser@Example.COM",
            "tok-legacy-21",
            "tok-unsub-21",
            "app-password-secret",
        ):
            self.assertNotIn(sensitive, out)
            self.assertNotIn(sensitive, err)

        self.assertEqual(self.mock_server.acked_ids, [21])
        self.assertEqual(len(captured_messages), 1)
        msg = captured_messages[0][1]
        self.assertEqual(msg["From"], "sender@example.com")
        self.assertEqual(msg["To"], "otpuser@example.com")
        self.assertEqual(msg["Subject"], "每日大事与市场简报：你的订阅验证码")
        self.assertTrue(msg["Date"])
        self.assertTrue(msg["Message-ID"])
        self.assertIsNone(msg["Auto-Submitted"])
        self.assertIsNone(msg["List-Unsubscribe"])

        parts = list(msg.iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html"])
        plain_body = parts[0].get_content()
        html_body = parts[1].get_content()
        for body in (plain_body, html_body):
            self.assertIn("482916", body)
            self.assertIn("15 分钟", body)
            self.assertNotIn("http://", body.lower())
            self.assertNotIn("https://", body.lower())
            self.assertNotIn("<a ", body.lower())
            self.assertNotIn("href=", body.lower())

    def test_build_verification_code_email_rejects_invalid_codes(self) -> None:
        for bad_code in ("12345", "abcdef", "1234567", "", " 482916", "482916\n"):
            with self.subTest(bad_code=bad_code):
                with self.assertRaises(ValueError):
                    web_sync.build_verification_code_email(
                        sender="sender@example.com",
                        recipient="reader@example.com",
                        verify_code=bad_code,
                    )

    def test_send_confirmations_empty_skips_smtp(self) -> None:
        self.mock_server.pending_items = []
        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        with mock.patch.object(web_sync, "_send_messages_via_smtp") as mock_smtp:
            code, out, err = self._run_cli(["send-confirmations"], env)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(out.strip(), "web_confirmations=ok fetched=0 sent=0 acked=0")
        mock_smtp.assert_not_called()

    def test_sync_subscribers_merges_active_removes_unsubscribed_and_pushes_local_unsubs(self) -> None:
        state_file = self.root / "daily-brief-subscribers.json"
        unsub_map_file = self.root / "web-unsubscribe-urls.json"
        initial_state = {
            "version": 1,
            "owner": "owner@example.com",
            "fixed_recipients": ["fixed@example.com"],
            "subscribers": ["owner@example.com", "old-web@example.com", "imap-only@example.com"],
            "updated_at": "2026-08-01T00:00:00+08:00",
        }
        state_file.write_text(json.dumps(initial_state), encoding="utf-8")

        self.mock_server.active_subscribers = [
            {
                "email": "new-web@example.com",
                "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=u1",
            },
            {
                "email": "stay-web@example.com",
                "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=u2",
            },
        ]
        self.mock_server.unsubscribed_emails = ["old-web@example.com"]

        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "GMAIL_OWNER": "owner@example.com",
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        code, out, err = self._run_cli(
            [
                "sync-subscribers",
                "--state",
                str(state_file),
                "--unsubscribe-urls-out",
                str(unsub_map_file),
            ],
            env,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(
            out.strip(),
            "web_subscribers=ok added=2 removed=1 pushed_unsubscribes=0 total=4",
        )
        self.assertNotIn("new-web@example.com", out)
        self.assertNotIn(self.token, out)

        updated_state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(updated_state["version"], 1)
        self.assertEqual(updated_state["owner"], "owner@example.com")
        self.assertEqual(updated_state["fixed_recipients"], ["fixed@example.com"])
        self.assertEqual(
            updated_state["subscribers"],
            [
                "imap-only@example.com",
                "new-web@example.com",
                "owner@example.com",
                "stay-web@example.com",
            ],
        )
        saved_map = json.loads(unsub_map_file.read_text(encoding="utf-8"))
        self.assertEqual(
            saved_map,
            {
                "new-web@example.com": "https://blog.example.com/brief/unsubscribe?token=u1",
                "stay-web@example.com": "https://blog.example.com/brief/unsubscribe?token=u2",
            },
        )

        # 模拟用户通过 IMAP 退订了 stay-web@example.com（从本地 state 中移除）
        updated_state["subscribers"].remove("stay-web@example.com")
        state_file.write_text(json.dumps(updated_state), encoding="utf-8")

        code2, out2, err2 = self._run_cli(
            [
                "sync-subscribers",
                "--state",
                str(state_file),
                "--unsubscribe-urls-out",
                str(unsub_map_file),
            ],
            env,
        )
        self.assertEqual(code2, 0)
        self.assertEqual(err2, "")
        self.assertEqual(
            out2.strip(),
            "web_subscribers=ok added=0 removed=0 pushed_unsubscribes=1 total=3",
        )
        self.assertEqual(self.mock_server.synced_unsubscribes, ["stay-web@example.com"])
        final_state = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertNotIn("stay-web@example.com", final_state["subscribers"])

    def test_disabled_when_env_missing_is_silent_noop(self) -> None:
        msg_path = self.root / "brief.md"
        msg_path.write_text(SAMPLE_MORNING_BRIEF, encoding="utf-8")
        state_file = self.root / "state.json"

        env = {"DAILY_BRIEF_ENV_FILE": str(self.root / "nonexistent.env")}
        for argv in (
            ["publish", "--message", str(msg_path)],
            ["send-confirmations"],
            ["sync-subscribers", "--state", str(state_file)],
            ["sync-unsubscribes", "--emails", "reader@example.com"],
        ):
            code, out, err = self._run_cli(argv, env)
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(out.strip(), "web_sync=disabled")
        self.assertEqual(self.mock_server.requests, [])

    def test_load_web_sync_env_allowlist_and_precedence(self) -> None:
        env_file = self.root / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "# comment",
                    f"BRIEF_WEB_API_BASE='{self.mock_server.base_url}'",
                    f'export BRIEF_SYNC_TOKEN="{self.token}"',
                    "UNRELATED_KEY=should-be-ignored",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"BRIEF_WEB_API_BASE": "https://preset.example.com"}, clear=True):
            web_sync.load_web_sync_env(env_file)
            self.assertEqual(os.environ["BRIEF_WEB_API_BASE"], "https://preset.example.com")
            self.assertEqual(os.environ["BRIEF_SYNC_TOKEN"], self.token)
            self.assertNotIn("UNRELATED_KEY", os.environ)

    def test_smtp_send_optional_unsubscribe_header_and_backward_compat(self) -> None:
        html_doc = "<html><body><p>简报正文</p></body></html>"
        plain_msg = smtp_send.build_message("sender@example.com", "reader@example.com", html_doc, "标题")
        self.assertIsNone(plain_msg["List-Unsubscribe"])

        unsub_url = "https://blog.example.com/brief/unsubscribe?token=abc"
        with_unsub = smtp_send.build_message(
            "sender@example.com",
            "reader@example.com",
            html_doc,
            "标题",
            unsubscribe_url=unsub_url,
        )
        self.assertEqual(with_unsub["List-Unsubscribe"], f"<{unsub_url}>")
        parts = list(with_unsub.iter_parts())
        self.assertIn(unsub_url, parts[0].get_content())
        self.assertIn(unsub_url, parts[1].get_content())

        # 不存在或损坏的映射文件时 fail-open 返回空字典
        self.assertEqual(smtp_send.load_unsubscribe_urls(self.root / "missing.json"), {})
        broken = self.root / "broken.json"
        broken.write_text("{not-json", encoding="utf-8")
        self.assertEqual(smtp_send.load_unsubscribe_urls(broken), {})

    def test_api_request_rejects_oversized_response(self) -> None:
        with self.assertRaises(web_sync.WebSyncError) as ctx:
            web_sync._api_request(
                self.mock_server.base_url,
                self.token,
                "GET",
                "/api/brief/internal/oversized",
            )
        self.assertEqual(ctx.exception.code, "response_too_large")

    def test_send_confirmations_quiet_empty_and_batch_cap_and_per_message_ack(self) -> None:
        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "EMAIL_ADDRESS": "sender@example.com",
            "EMAIL_PASSWORD": "app-password-secret",
            "SMTP_FROM": "sender@example.com",
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }
        # 1. --quiet-empty suppresses stdout only when fetched == 0
        self.mock_server.pending_items = []
        code, out, err = self._run_cli(["send-confirmations", "--quiet-empty"], env)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertEqual(err, "")

        # 2. Batch cap <= 10
        self.mock_server.pending_items = [
            {"id": idx, "email": f"u{idx}@example.com", "verify_code": f"{100000 + idx}"}
            for idx in range(1, 13)
        ]
        sent_batches: list[list[int]] = []

        def fake_send_ok(batch: list[tuple[int, Any]]) -> list[int]:
            ids = [item_id for item_id, _ in batch]
            sent_batches.append(ids)
            return ids

        with mock.patch.object(web_sync, "_send_messages_via_smtp", side_effect=fake_send_ok):
            code2, out2, err2 = self._run_cli(["send-confirmations", "--quiet-empty"], env)
        self.assertEqual(code2, 0)
        self.assertEqual(err2, "")
        self.assertEqual(out2.strip(), "web_confirmations=ok fetched=10 sent=10 acked=10")
        self.assertEqual(len(self.mock_server.acked_ids), 10)
        self.assertEqual(self.mock_server.acked_ids, list(range(1, 11)))

        # 3. Per-message ack: if item #2 raises in SMTP, item #1 is already acked
        self.mock_server.acked_ids.clear()
        self.mock_server.pending_items = [
            {"id": 101, "email": "first@example.com", "verify_code": "111111"},
            {"id": 102, "email": "second@example.com", "verify_code": "222222"},
        ]

        def fail_on_second(batch: list[tuple[int, Any]]) -> list[int]:
            item_id = batch[0][0]
            if item_id == 102:
                raise TimeoutError("smtp timed out on second")
            return [item_id]

        with mock.patch.object(web_sync, "_send_messages_via_smtp", side_effect=fail_on_second):
            code3, out3, err3 = self._run_cli(["send-confirmations"], env)
        self.assertEqual(code3, 1)
        self.assertEqual(err3, "")
        self.assertEqual(out3.strip(), "web_confirmations=partial fetched=2 sent=1 acked=1 failed=1")
        self.assertEqual(self.mock_server.acked_ids, [101])

    def test_sync_subscribers_snapshot_preserves_imap_resubscribe_and_second_web_unsub(self) -> None:
        state_file = self.root / "daily-brief-subscribers.json"
        unsub_map_file = self.root / "web-unsubscribe-urls.json"
        snapshot_file = self.root / "web-unsubscribed-snapshot.json"
        state_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "owner": "owner@example.com",
                    "fixed_recipients": [],
                    "subscribers": ["owner@example.com", "resub@example.com"],
                    "updated_at": "2026-08-01T00:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        env = {
            "BRIEF_WEB_API_BASE": self.mock_server.base_url,
            "BRIEF_SYNC_TOKEN": self.token,
            "GMAIL_OWNER": "owner@example.com",
            "DAILY_BRIEF_ENV_FILE": str(self.root / "missing.env"),
        }

        # Run 1: web unsubscribes resub@example.com -> removed locally & snapshot saved
        self.mock_server.active_subscribers = []
        self.mock_server.unsubscribed_emails = ["resub@example.com"]
        code1, out1, _ = self._run_cli(
            ["sync-subscribers", "--state", str(state_file), "--unsubscribe-urls-out", str(unsub_map_file)],
            env,
        )
        self.assertEqual(code1, 0)
        self.assertIn("removed=1", out1)
        self.assertNotIn("resub@example.com", json.loads(state_file.read_text(encoding="utf-8"))["subscribers"])
        self.assertEqual(json.loads(snapshot_file.read_text(encoding="utf-8"))["unsubscribed"], ["resub@example.com"])

        # Simulate IMAP re-subscribing resub@example.com locally
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
        state_data["subscribers"].append("resub@example.com")
        state_file.write_text(json.dumps(state_data), encoding="utf-8")

        # Run 2: web STILL lists resub@example.com in unsubscribed -> NOT wiped!
        code2, out2, _ = self._run_cli(
            ["sync-subscribers", "--state", str(state_file), "--unsubscribe-urls-out", str(unsub_map_file)],
            env,
        )
        self.assertEqual(code2, 0)
        self.assertIn("removed=0", out2)
        self.assertIn("resub@example.com", json.loads(state_file.read_text(encoding="utf-8"))["subscribers"])

        # Run 3: user re-subscribes on web -> snapshot clears resub@example.com
        self.mock_server.active_subscribers = [
            {"email": "resub@example.com", "unsubscribe_url": "https://blog.example.com/brief/unsubscribe?token=r2"}
        ]
        self.mock_server.unsubscribed_emails = []
        code3, _, _ = self._run_cli(
            ["sync-subscribers", "--state", str(state_file), "--unsubscribe-urls-out", str(unsub_map_file)],
            env,
        )
        self.assertEqual(code3, 0)
        self.assertEqual(json.loads(snapshot_file.read_text(encoding="utf-8"))["unsubscribed"], [])

        # Run 4: user clicks web unsubscribe a 2nd time -> cleanly removed again!
        self.mock_server.active_subscribers = []
        self.mock_server.unsubscribed_emails = ["resub@example.com"]
        code4, out4, _ = self._run_cli(
            ["sync-subscribers", "--state", str(state_file), "--unsubscribe-urls-out", str(unsub_map_file)],
            env,
        )
        self.assertEqual(code4, 0)
        self.assertIn("removed=1", out4)
        self.assertNotIn("resub@example.com", json.loads(state_file.read_text(encoding="utf-8"))["subscribers"])


if __name__ == "__main__":
    unittest.main()

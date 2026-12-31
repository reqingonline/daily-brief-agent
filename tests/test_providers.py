from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from daily_brief_agent.claude_runner import (
    DEFAULT_ALLOWED_TOOLS,
    build_claude_command,
    run_claude,
)
from daily_brief_agent.openai_compat_runner import (
    build_endpoint_url,
    extract_usage_counts,
    run_openai_compat,
)


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class ProviderRunnerTests(unittest.TestCase):
    def test_build_claude_command_restricts_tools_to_readonly_web(self) -> None:
        cmd = build_claude_command(
            claude_bin="claude",
            model="claude-sonnet-4-6",
            max_turns=20,
        )
        self.assertIn("--permission-mode", cmd)
        self.assertIn("dontAsk", cmd)
        self.assertIn("--allowedTools", cmd)
        self.assertIn(DEFAULT_ALLOWED_TOOLS, cmd)
        self.assertIn("claude-sonnet-4-6", cmd)
        self.assertIn("20", cmd)

    def test_run_claude_parses_json_result_and_writes_metrics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-claude-") as raw_root:
            root = Path(raw_root)
            prompt_file = root / "prompt.txt"
            output_file = root / "out.md"
            events_file = root / "events.jsonl"
            stderr_file = root / "stderr.log"
            metrics_file = root / "metrics.json"
            prompt_file.write_text("测试 Claude 提示词", encoding="utf-8")

            fake_script = root / "fake_claude.py"
            fake_script.write_text(
                """import json, sys
text = sys.stdin.read()
assert "测试 Claude 提示词" in text
print(json.dumps({
    "is_error": False,
    "duration_ms": 12500,
    "result": "Subject: 每日大事与市场简报 - 2026-12-31 18:00 中国时间\\n<html><body>OK</body></html>",
    "usage": {"input_tokens": 5000, "cache_read_input_tokens": 40000, "output_tokens": 1200}
}))
""",
                encoding="utf-8",
            )
            wrapper = root / ("fake-claude.cmd" if os.name == "nt" else "fake-claude")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_script}" %*\r\n', encoding="utf-8")
            else:
                _write_exec(wrapper, f'#!/usr/bin/env bash\nexec "{sys.executable}" "{fake_script}" "$@"\n')

            rc = run_claude(
                claude_bin=str(wrapper),
                model="claude-sonnet-4-6",
                prompt_file=prompt_file,
                output_file=output_file,
                events_file=events_file,
                stderr_file=stderr_file,
                workspace=root,
                metrics_file=metrics_file,
            )
            self.assertEqual(rc, 0)
            self.assertIn("<html><body>OK</body></html>", output_file.read_text(encoding="utf-8"))
            metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
            self.assertEqual(metrics["provider"], "claude")
            self.assertEqual(metrics["input_tokens"], 5000)
            self.assertEqual(metrics["cache_read_tokens"], 40000)
            self.assertEqual(metrics["output_tokens"], 1200)

    def test_openai_compat_endpoint_and_usage_extraction_deepseek_and_openai(self) -> None:
        self.assertEqual(
            build_endpoint_url("https://api.deepseek.com/v1/"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            build_endpoint_url("https://openrouter.ai/api/v1/chat/completions"),
            "https://openrouter.ai/api/v1/chat/completions",
        )
        # DeepSeek format
        self.assertEqual(
            extract_usage_counts(
                {
                    "prompt_tokens": 100000,
                    "prompt_cache_hit_tokens": 80000,
                    "completion_tokens": 15000,
                    "completion_tokens_details": {"reasoning_tokens": 6000},
                }
            ),
            (20000, 80000, 15000, 6000),
        )
        # OpenAI format
        self.assertEqual(
            extract_usage_counts(
                {
                    "prompt_tokens": 50000,
                    "prompt_tokens_details": {"cached_tokens": 30000},
                    "completion_tokens": 8000,
                }
            ),
            (20000, 30000, 8000, 0),
        )

    def test_run_openai_compat_against_local_mock_server_and_redacts_key(self) -> None:
        received: dict[str, object] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                received["path"] = self.path
                received["auth"] = self.headers.get("Authorization")
                received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                payload = {
                    "model": "deepseek-reasoner",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "Subject: 每日大事与市场简报 - 2026-12-31 18:00 中国时间\n<html><body>DEEPSEEK_OK</body></html>",
                            },
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 90000,
                        "prompt_cache_hit_tokens": 70000,
                        "completion_tokens": 12000,
                        "completion_tokens_details": {"reasoning_tokens": 4500},
                    },
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="daily-brief-oai-") as raw_root:
                root = Path(raw_root)
                prompt_file = root / "prompt.txt"
                output_file = root / "out.md"
                events_file = root / "events.jsonl"
                stderr_file = root / "stderr.log"
                metrics_file = root / "metrics.json"
                prompt_file.write_text("测试 DeepSeek 资料包", encoding="utf-8")

                dummy_secret = "dummy-bearer-value-for-test"
                rc = run_openai_compat(
                    api_base=f"http://127.0.0.1:{server.server_port}/v1",
                    api_key=dummy_secret,
                    model="deepseek-reasoner",
                    prompt_file=prompt_file,
                    output_file=output_file,
                    events_file=events_file,
                    stderr_file=stderr_file,
                    metrics_file=metrics_file,
                )
                self.assertEqual(rc, 0)
                self.assertEqual(received["path"], "/v1/chat/completions")
                self.assertEqual(received["auth"], f"Bearer {dummy_secret}")
                self.assertIn("DEEPSEEK_OK", output_file.read_text(encoding="utf-8"))
                self.assertNotIn(dummy_secret, events_file.read_text(encoding="utf-8"))
                self.assertNotIn(dummy_secret, stderr_file.read_text(encoding="utf-8"))
                metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
                self.assertEqual(metrics["input_tokens"], 20000)
                self.assertEqual(metrics["cache_read_tokens"], 70000)
                self.assertEqual(metrics["output_tokens"], 12000)
                self.assertEqual(metrics["thinking_tokens"], 4500)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from daily_brief_agent.agy_runner import (
    DEFAULT_SESSION_SETTINGS,
    build_agy_command,
    parse_stream_events,
    run_agy,
)
from daily_brief_agent.static_preflight import main as static_preflight_main
from daily_brief_agent.usage_banner import inject_usage_banner


REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER = REPO_ROOT / "scripts" / "run-daily-brief.sh"
PREFLIGHT = REPO_ROOT / "scripts" / "run-subscription-preflight.sh"


def bash_executable() -> str:
    configured = os.environ.get("DAILY_BRIEF_TEST_BASH")
    if configured:
        return configured
    if os.name == "nt":
        for candidate in (Path("D:/Git/bin/bash.exe"), Path("C:/Program Files/Git/bin/bash.exe")):
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("bash")
    if not found:
        raise unittest.SkipTest("Bash is required for orchestration tests")
    return found


def write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8", newline="\n")
    path.chmod(0o755)


class AgyRunnerUnitTests(unittest.TestCase):
    def test_build_agy_command_enforces_minimal_permissions(self) -> None:
        cmd = build_agy_command(
            agy_bin="/usr/local/bin/agy",
            model="gemini-helium-xhigh",
            print_timeout="25m",
        )
        self.assertEqual(cmd[0], "/usr/local/bin/agy")
        self.assertIn("--model", cmd)
        self.assertIn("gemini-helium-xhigh", cmd)
        self.assertIn("--input-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--no-server", cmd)
        self.assertIn("--print-timeout", cmd)
        self.assertIn("25m", cmd)
        settings_idx = cmd.index("--settings") + 1
        parsed = json.loads(cmd[settings_idx])
        self.assertEqual(parsed, DEFAULT_SESSION_SETTINGS)
        self.assertIn("command(*)", parsed["permissions"]["deny"])
        self.assertIn("write_file(*)", parsed["permissions"]["deny"])
        self.assertIn("read_url(*)", parsed["permissions"]["allow"])

    def test_parse_stream_events_counts_tools_and_extracts_result(self) -> None:
        lines = [
            json.dumps({"event": "init", "init": {"model": "gemini-helium-xhigh"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "search_web"},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "search_web"},
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": "Subject: 每日大事与市场简报 - 2026-12-31 05:00 中国时间\n<html></html>",
                        "usage": {"input_tokens": 100, "output_tokens": 20, "thinking_tokens": 10},
                    },
                }
            ),
        ]
        result, tool_calls = parse_stream_events(lines)
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(tool_calls, 1)

    def test_static_preflight_accepts_valid_state_and_rejects_empty(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-static-") as raw_root:
            root = Path(raw_root)
            valid_state = root / "valid.json"
            valid_state.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "owner": "owner@example.com",
                        "fixed_recipients": [],
                        "subscribers": ["reader@example.com"],
                        "updated_at": "2026-12-31T00:00:00+08:00",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(static_preflight_main(["--state", str(valid_state)]), 0)

            empty_state = root / "empty.json"
            empty_state.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "owner": "owner@example.com",
                        "fixed_recipients": [],
                        "subscribers": [],
                        "updated_at": "2026-12-31T00:00:00+08:00",
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(static_preflight_main(["--state", str(empty_state)]), 1)

    def test_run_agy_with_fake_cli_handles_ndjson_stdin_and_result(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-agy-proc-") as raw_root:
            root = Path(raw_root)
            prompt_file = root / "prompt.txt"
            output_file = root / "out.md"
            events_file = root / "events.jsonl"
            stderr_file = root / "stderr.log"
            prompt_file.write_text("测试超长提示词\n第二行", encoding="utf-8")

            fake_agy = root / "fake_agy.py"
            fake_agy.write_text(
                """import json, sys
line = sys.stdin.readline()
payload = json.loads(line)
assert payload["event"] == "user"
assert "测试超长提示词" in payload["message"]["content"]
print(json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE"}}))
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "OK_BODY", "usage": {"input_tokens": 12, "output_tokens": 3, "thinking_tokens": 1}}}))
""",
                encoding="utf-8",
            )
            wrapper = root / ("fake-agy.cmd" if os.name == "nt" else "fake-agy")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_agy}" %*\r\n', encoding="utf-8")
            else:
                write_executable(wrapper, f'#!/usr/bin/env bash\nexec "{sys.executable}" "{fake_agy}" "$@"\n')

            rc = run_agy(
                agy_bin=str(wrapper),
                model="gemini-helium-xhigh",
                prompt_file=prompt_file,
                output_file=output_file,
                events_file=events_file,
                stderr_file=stderr_file,
                workspace=root,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(output_file.read_text(encoding="utf-8").strip(), "OK_BODY")
            self.assertIn('"status": "SUCCESS"', events_file.read_text(encoding="utf-8"))

    def test_run_agy_watchdog_kills_hanging_process(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-agy-hang-") as raw_root:
            root = Path(raw_root)
            prompt_file = root / "prompt.txt"
            output_file = root / "out.md"
            events_file = root / "events.jsonl"
            stderr_file = root / "stderr.log"
            prompt_file.write_text("挂死测试", encoding="utf-8")

            fake_agy = root / "hang_agy.py"
            fake_agy.write_text(
                "import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n",
                encoding="utf-8",
            )
            wrapper = root / ("hang-agy.cmd" if os.name == "nt" else "hang-agy")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_agy}" %*\r\n', encoding="utf-8")
            else:
                write_executable(wrapper, f'#!/usr/bin/env bash\nexec "{sys.executable}" "{fake_agy}" "$@"\n')

            started = time.monotonic()
            stderr_buf = io.StringIO()
            with contextlib.redirect_stderr(stderr_buf):
                rc = run_agy(
                    agy_bin=str(wrapper),
                    model="gemini-helium-xhigh",
                    prompt_file=prompt_file,
                    output_file=output_file,
                    events_file=events_file,
                    stderr_file=stderr_file,
                    workspace=root,
                    timeout_seconds=1,
                    kill_grace_seconds=0.2,
                )
            elapsed = time.monotonic() - started
            self.assertEqual(rc, 124)
            self.assertLess(elapsed, 8.0)
            self.assertIn("agy_runner_error=timeout:1s", stderr_buf.getvalue())

    def test_run_agy_timeout_zero_disables_watchdog(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-agy-notimeout-") as raw_root:
            root = Path(raw_root)
            prompt_file = root / "prompt.txt"
            output_file = root / "out.md"
            events_file = root / "events.jsonl"
            stderr_file = root / "stderr.log"
            prompt_file.write_text("正常测试", encoding="utf-8")

            fake_agy = root / "quick_agy.py"
            fake_agy.write_text(
                'import json, sys\nsys.stdin.readline()\nprint(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "FAST_OK", "usage": {}}}))\n',
                encoding="utf-8",
            )
            wrapper = root / ("quick-agy.cmd" if os.name == "nt" else "quick-agy")
            if os.name == "nt":
                wrapper.write_text(f'@"{sys.executable}" "{fake_agy}" %*\r\n', encoding="utf-8")
            else:
                write_executable(wrapper, f'#!/usr/bin/env bash\nexec "{sys.executable}" "{fake_agy}" "$@"\n')

            with mock.patch.dict(os.environ, {"AGY_TIMEOUT_SECONDS": "0"}):
                rc = run_agy(
                    agy_bin=str(wrapper),
                    model="gemini-helium-xhigh",
                    prompt_file=prompt_file,
                    output_file=output_file,
                    events_file=events_file,
                    stderr_file=stderr_file,
                    workspace=root,
                )
            self.assertEqual(rc, 0)
            self.assertEqual(output_file.read_text(encoding="utf-8").strip(), "FAST_OK")

    def test_runner_with_agy_provider_repairs_and_sends(self) -> None:
        with tempfile.TemporaryDirectory(prefix="daily-brief-agy-runner-") as raw_root:
            root = Path(raw_root)
            for directory in ("scripts", "config", "state", "logs", "workspace", "bin"):
                (root / directory).mkdir()
            shutil.copy2(RUNNER, root / "scripts" / RUNNER.name)
            shutil.copy2(PREFLIGHT, root / "scripts" / PREFLIGHT.name)
            (root / "scripts" / RUNNER.name).chmod(0o755)
            (root / "scripts" / PREFLIGHT.name).chmod(0o755)
            (root / "config" / "brief-prompt.txt").write_text("test prompt\n", encoding="utf-8")
            (root / "config" / "source-policy.txt").write_text("test policy\n", encoding="utf-8")
            (root / "config" / "agy-runtime.env").write_text(
                "AGENT_PROVIDER=agy\nAGY_MODEL=gemini-helium-xhigh\nAGY_PRINT_TIMEOUT=5m\n",
                encoding="utf-8",
            )
            (root / "state" / "daily-brief-subscribers.json").write_text(
                '{"version":1,"owner":"owner@example.com","fixed_recipients":[],"subscribers":["reader@example.com"],"updated_at":"2026-12-31T00:00:00+08:00"}\n',
                encoding="utf-8",
            )
            (root / "state" / "subscription-preflight.ok").write_text(
                f"{int(__import__('time').time())}\n", encoding="utf-8"
            )

            write_executable(
                root / "bin" / "fake-agy",
                "#!/usr/bin/env bash\nexit 0\n",
            )
            write_executable(
                root / "bin" / "fake-python",
                """#!/usr/bin/env bash
set -euo pipefail
[[ "$1" == "-m" ]]
module="$2"
shift 2
case "$module" in
  fake.editorial)
    while (($#)); do
      if [[ "$1" == "--output" ]]; then output="$2"; shift 2; else shift; fi
    done
    printf 'editorial fixture\\n' > "$output"
    echo 'editorial_context=ok'
    ;;
  fake.collector)
    while (($#)); do
      case "$1" in
        --output) output="$2"; shift 2 ;;
        --json-output) json_output="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    printf 'source fixture\\n' > "$output"
    printf '{"fixture":true}\\n' > "$json_output"
    echo 'source_collection=news:1 lanes:1/1 fact_checks:1 think_tanks:1 war:1 markets:1/1'
    ;;
  fake.agy_runner)
    output=''
    while (($#)); do
      case "$1" in
        --output-file) output="$2"; shift 2 ;;
        --events-file) events="$2"; shift 2 ;;
        --stderr-file) stderr_f="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    count=0
    [[ ! -r "${FAKE_CALLS_FILE:?}" ]] || count="$(<"$FAKE_CALLS_FILE")"
    count=$((count + 1))
    printf '%s\\n' "$count" > "$FAKE_CALLS_FILE"
    printf '{"event":"result","result":{"status":"SUCCESS"}}\\n' >> "$events"
    if (( count == 1 )); then
      : > "$output"
      printf 'fake agy empty output\\n' > "$stderr_f"
    else
      printf 'Subject: 每日大事与市场简报 - 2026-12-31 05:00 中国时间\\n<html><body>OK</body></html>\\n' > "$output"
    fi
    ;;
  fake.validator)
    echo 'brief_validation=ok'
    ;;
  fake.smtp)
    printf 'called\\n' > "${FAKE_SMTP_MARKER:?}"
    echo 'recipient_count=1'
    echo 'send_success=1 send_failed=0'
    ;;
  *)
    echo "unexpected fake module: $module" >&2
    exit 2
    ;;
esac
""",
            )

            env = os.environ.copy()
            env.update(
                {
                    "DAILY_BRIEF_PYTHON": "bin/fake-python",
                    "AGY_BIN": "bin/fake-agy",
                    "BRIEF_EDITORIAL_MODULE": "fake.editorial",
                    "BRIEF_COLLECTOR_MODULE": "fake.collector",
                    "BRIEF_AGY_RUNNER_MODULE": "fake.agy_runner",
                    "BRIEF_VALIDATOR_MODULE": "fake.validator",
                    "BRIEF_SMTP_MODULE": "fake.smtp",
                    "FAKE_CALLS_FILE": "agy.calls",
                    "FAKE_SMTP_MARKER": "smtp.called",
                }
            )
            completed = subprocess.run(
                [bash_executable(), "scripts/run-daily-brief.sh"],
                cwd=root,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=30,
                check=False,
            )

            combined = completed.stdout + "\n" + completed.stderr
            self.assertEqual(completed.returncode, 0, combined)
            self.assertIn("agent_provider=agy", combined)
            self.assertIn("agy_output_empty", combined)
            self.assertIn("agy_diagnostics_saved=", combined)
            self.assertIn("brief_repair=ok attempts=1", combined)
            self.assertTrue((root / "smtp.called").is_file())

    def test_usage_banner_injects_token_stats_at_top_of_body_once(self) -> None:
        html = (
            "Subject: 每日大事与市场简报 - 2026-12-31 06:00 中国时间\n"
            "<html><body style=\"margin:0;\"><div>正文</div></body></html>\n"
        )
        metrics = {
            "model": "gemini-helium-xhigh",
            "input_tokens": 191733,
            "output_tokens": 59880,
            "thinking_tokens": 29529,
            "cache_read_tokens": 120000,
            "total_tokens": 251613,
            "tool_calls": 86,
            "duration_seconds": 332.4,
            "attempts": 1,
        }
        updated = inject_usage_banner(html, metrics)
        self.assertIn("gemini-helium-xhigh", updated)
        # 191,733 + 120,000 + 59,880 = 371,613（含缓存全口径）
        self.assertIn("371,613", updated)
        self.assertIn("新增输入 191,733", updated)
        self.assertIn("缓存命中 120,000", updated)
        self.assertIn("59,880", updated)
        self.assertIn("29,529", updated)
        self.assertIn("86", updated)
        self.assertLess(updated.index("本期生成统计"), updated.index("<div>正文</div>"))
        self.assertEqual(inject_usage_banner(updated, metrics), updated)


if __name__ == "__main__":
    unittest.main()

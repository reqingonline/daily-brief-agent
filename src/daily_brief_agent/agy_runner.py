#!/usr/bin/env python3
"""Antigravity CLI (agy) 无头流式调用封装，用于每日简报生成与自动修复。"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

DEFAULT_AGY_TIMEOUT_SECONDS = 1800
DEFAULT_KILL_GRACE_SECONDS = 10.0


# 默认最小权限会话策略：放行网页直链读取，硬拒绝命令执行与文件写入，阻断外部网页提示注入。
DEFAULT_SESSION_SETTINGS: dict[str, Any] = {
    "permissions": {
        "allow": ["read_url(*)"],
        "deny": ["command(*)", "write_file(*)", "execute_url(*)"],
    }
}


def build_agy_command(
    *,
    agy_bin: str,
    model: str,
    effort: str = "",
    print_timeout: str = "",
    settings_json: str = "",
) -> list[str]:
    """构造 agy 无头 stream-json 执行命令。"""

    cmd = [
        agy_bin,
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--disable-slash-commands",
        "--no-server",
        "--settings",
        settings_json or json.dumps(DEFAULT_SESSION_SETTINGS, separators=(",", ":")),
    ]
    if effort:
        cmd.extend(["--effort", effort])
    if print_timeout:
        cmd.extend(["--print-timeout", print_timeout])
    return cmd


def parse_stream_events(raw_lines: list[str]) -> tuple[dict[str, Any] | None, int]:
    """从 agy stream-json 输出中解析最终 result 事件及工具调用次数。"""

    terminal_result: dict[str, Any] | None = None
    tool_calls = 0
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        event_type = payload.get("event")
        if event_type == "step_update":
            step = payload.get("step_update")
            if (
                isinstance(step, dict)
                and step.get("step_type") == "tool"
                and step.get("state") == "DONE"
            ):
                tool_calls += 1
        elif event_type == "result":
            result_obj = payload.get("result")
            if isinstance(result_obj, dict):
                terminal_result = result_obj
    return terminal_result, tool_calls


def _record_metrics(
    metrics_file: Path | None,
    *,
    model: str,
    tool_calls: int,
    duration_seconds: float,
    usage: dict[str, Any],
) -> None:
    """累加每次尝试的 Token 与联网调用统计，供邮件顶部统计栏展示。"""

    if metrics_file is None:
        return
    prev: dict[str, Any] = {}
    if metrics_file.is_file():
        try:
            loaded = json.loads(metrics_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                prev = loaded
        except (OSError, json.JSONDecodeError):
            prev = {}
    in_tok = int(usage.get("input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)
    think_tok = int(usage.get("thinking_tokens", 0) or 0)
    cache_tok = int(usage.get("cache_read_tokens", 0) or 0)
    tot_tok = int(usage.get("total_tokens", 0) or 0) or (in_tok + out_tok)
    merged = {
        "provider": "agy",
        "model": model,
        "attempts": int(prev.get("attempts", 0)) + 1,
        "tool_calls": int(prev.get("tool_calls", 0)) + int(tool_calls),
        "duration_seconds": round(float(prev.get("duration_seconds", 0.0)) + float(duration_seconds), 2),
        "input_tokens": int(prev.get("input_tokens", 0)) + in_tok,
        "output_tokens": int(prev.get("output_tokens", 0)) + out_tok,
        "thinking_tokens": int(prev.get("thinking_tokens", 0)) + think_tok,
        "cache_read_tokens": int(prev.get("cache_read_tokens", 0)) + cache_tok,
        "total_tokens": int(prev.get("total_tokens", 0)) + tot_tok,
    }
    metrics_file.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _resolve_timeout_seconds(timeout_seconds: int | None) -> int:
    if timeout_seconds is not None:
        return max(0, int(timeout_seconds))
    raw = os.environ.get("AGY_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_AGY_TIMEOUT_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_AGY_TIMEOUT_SECONDS


def _terminate_process_tree(proc: subprocess.Popen[str], grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS) -> None:
    """优雅终止 agy 子进程组，超时后强制 SIGKILL，避免孤儿进程与静默管道挂死。"""

    if proc.poll() is not None:
        return
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            return
        try:
            proc.wait(timeout=max(0.1, grace_seconds))
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            return
    else:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, grace_seconds),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                return


def run_agy(
    *,
    agy_bin: str,
    model: str,
    prompt_file: Path,
    output_file: Path,
    events_file: Path,
    stderr_file: Path,
    workspace: Path,
    effort: str = "",
    print_timeout: str = "",
    settings_json: str = "",
    metrics_file: Path | None = None,
    timeout_seconds: int | None = None,
    kill_grace_seconds: float = DEFAULT_KILL_GRACE_SECONDS,
) -> int:
    """读取提示词文件，经 stdin NDJSON 喂给 agy 并提取最终成稿。"""

    prompt_text = prompt_file.read_text(encoding="utf-8")
    ndjson_input = (
        json.dumps(
            {"event": "user", "message": {"content": prompt_text}},
            ensure_ascii=False,
        )
        + "\n"
    )
    cmd = build_agy_command(
        agy_bin=agy_bin,
        model=model,
        effort=effort,
        print_timeout=print_timeout,
        settings_json=settings_json,
    )
    effective_timeout = _resolve_timeout_seconds(timeout_seconds)

    output_file.write_text("", encoding="utf-8")
    raw_lines: list[str] = []
    timed_out = threading.Event()

    with (
        events_file.open("a", encoding="utf-8") as events_handle,
        stderr_file.open("w", encoding="utf-8") as stderr_handle,
    ):
        popen_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_handle,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **popen_kwargs,
        )
        assert proc.stdin is not None
        assert proc.stdout is not None

        watchdog: threading.Timer | None = None
        if effective_timeout > 0:
            def _on_timeout() -> None:
                timed_out.set()
                print(f"agy_runner_error=timeout:{effective_timeout}s", file=sys.stderr)
                _terminate_process_tree(proc, grace_seconds=kill_grace_seconds)

            watchdog = threading.Timer(effective_timeout, _on_timeout)
            watchdog.daemon = True
            watchdog.start()

        try:
            try:
                proc.stdin.write(ndjson_input)
                proc.stdin.close()
            except BrokenPipeError:
                pass

            for line in proc.stdout:
                events_handle.write(line)
                events_handle.flush()
                raw_lines.append(line)
        finally:
            if watchdog is not None:
                watchdog.cancel()
            try:
                proc.stdout.close()
            except OSError:
                pass
            if proc.poll() is None:
                _terminate_process_tree(proc, grace_seconds=min(5.0, kill_grace_seconds))
            returncode = proc.wait()
            events_handle.write("\n")

    if timed_out.is_set():
        return 124

    result, tool_calls = parse_stream_events(raw_lines)
    if result is None:
        print("agy_runner_error=missing_result_event", file=sys.stderr)
        return returncode if returncode != 0 else 1

    status = str(result.get("status", "UNKNOWN"))
    usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
    duration_seconds = float(result.get("duration_seconds", 0.0) or 0.0)
    _record_metrics(
        metrics_file,
        model=model,
        tool_calls=tool_calls,
        duration_seconds=duration_seconds,
        usage=usage,
    )
    print(
        "agy_summary "
        f"status={status} "
        f"tool_calls={tool_calls} "
        f"input_tokens={int(usage.get('input_tokens', 0))} "
        f"output_tokens={int(usage.get('output_tokens', 0))} "
        f"thinking_tokens={int(usage.get('thinking_tokens', 0))} "
        f"cache_read_tokens={int(usage.get('cache_read_tokens', 0))} "
        f"total_tokens={int(usage.get('total_tokens', 0))}"
    )

    if status != "SUCCESS":
        error_msg = str(result.get("error", "")).strip()
        print(f"agy_runner_error=status_{status}", file=sys.stderr)
        if error_msg:
            print(f"agy_runner_detail={error_msg[:400]}", file=sys.stderr)
        return returncode if returncode != 0 else 1

    response = result.get("response")
    if isinstance(response, str) and response.strip():
        output_file.write_text(response.rstrip() + "\n", encoding="utf-8")

    return returncode


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agy-bin", default="agy")
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", default="")
    parser.add_argument("--print-timeout", default="")
    parser.add_argument("--settings-json", default="")
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    parser.add_argument("--events-file", type=Path, required=True)
    parser.add_argument("--stderr-file", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--metrics-file", type=Path, default=None)
    parser.add_argument("--timeout-seconds", type=int, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return run_agy(
        agy_bin=args.agy_bin,
        model=args.model,
        effort=args.effort,
        print_timeout=args.print_timeout,
        settings_json=args.settings_json,
        prompt_file=args.prompt_file,
        output_file=args.output_file,
        events_file=args.events_file,
        stderr_file=args.stderr_file,
        workspace=args.workspace,
        metrics_file=args.metrics_file,
        timeout_seconds=args.timeout_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Claude Code CLI (claude) 无头调用封装，支持 stdin 传大提示词与最小联网权限。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


# 仅放行只读联网检索工具，禁止 shell 与文件写入，阻断外部网页提示注入。
DEFAULT_ALLOWED_TOOLS = "WebSearch,WebFetch"


def build_claude_command(
    *,
    claude_bin: str,
    model: str = "",
    allowed_tools: str = DEFAULT_ALLOWED_TOOLS,
    max_turns: int = 0,
) -> list[str]:
    """构造 claude 无头 JSON 输出命令。"""

    cmd = [
        claude_bin,
        "-p",
        "--output-format",
        "json",
        "--permission-mode",
        "dontAsk",
    ]
    if model:
        cmd.extend(["--model", model])
    if allowed_tools:
        cmd.extend(["--allowedTools", allowed_tools])
    if max_turns > 0:
        cmd.extend(["--max-turns", str(max_turns)])
    return cmd


def _record_metrics(
    metrics_file: Path | None,
    *,
    model: str,
    duration_seconds: float,
    usage: dict[str, Any],
) -> None:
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
    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
    cache_create = int(usage.get("cache_creation_input_tokens", 0) or 0)
    out_tok = int(usage.get("output_tokens", 0) or 0)
    effective_in = in_tok + cache_create
    merged = {
        "provider": "claude",
        "model": model or "claude-default",
        "attempts": int(prev.get("attempts", 0)) + 1,
        "tool_calls": int(prev.get("tool_calls", 0)),
        "duration_seconds": round(float(prev.get("duration_seconds", 0.0)) + float(duration_seconds), 2),
        "input_tokens": int(prev.get("input_tokens", 0)) + effective_in,
        "output_tokens": int(prev.get("output_tokens", 0)) + out_tok,
        "thinking_tokens": int(prev.get("thinking_tokens", 0)),
        "cache_read_tokens": int(prev.get("cache_read_tokens", 0)) + cache_read,
        "total_tokens": int(prev.get("total_tokens", 0)) + effective_in + out_tok,
    }
    metrics_file.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_claude(
    *,
    claude_bin: str,
    prompt_file: Path,
    output_file: Path,
    events_file: Path,
    stderr_file: Path,
    workspace: Path,
    model: str = "",
    allowed_tools: str = DEFAULT_ALLOWED_TOOLS,
    max_turns: int = 0,
    timeout_seconds: int = 1500,
    metrics_file: Path | None = None,
) -> int:
    """将提示词经 stdin 喂给 Claude Code CLI 并提取最终结果与 Token 统计。"""

    prompt_text = prompt_file.read_text(encoding="utf-8")
    cmd = build_claude_command(
        claude_bin=claude_bin,
        model=model,
        allowed_tools=allowed_tools,
        max_turns=max_turns,
    )
    output_file.write_text("", encoding="utf-8")
    started = time.monotonic()

    try:
        completed = subprocess.run(
            cmd,
            input=prompt_text,
            cwd=str(workspace),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds if timeout_seconds > 0 else None,
            check=False,
        )
    except subprocess.TimeoutExpired:
        stderr_file.write_text("claude_runner_error=timeout\n", encoding="utf-8")
        print("claude_runner_error=timeout", file=sys.stderr)
        return 124

    elapsed = time.monotonic() - started
    stderr_file.write_text(completed.stderr, encoding="utf-8")
    with events_file.open("a", encoding="utf-8") as handle:
        handle.write(completed.stdout.rstrip() + "\n")

    if completed.returncode != 0:
        print(f"claude_runner_error=exit_{completed.returncode}", file=sys.stderr)
        return completed.returncode

    try:
        payload = json.loads(completed.stdout.strip())
    except json.JSONDecodeError:
        # 兼容极少数直接输出纯文本的版本
        text = completed.stdout.strip()
        if text:
            output_file.write_text(text + "\n", encoding="utf-8")
            return 0
        print("claude_runner_error=invalid_json", file=sys.stderr)
        return 1

    if not isinstance(payload, dict):
        print("claude_runner_error=invalid_payload", file=sys.stderr)
        return 1

    if payload.get("is_error"):
        print("claude_runner_error=cli_reported_error", file=sys.stderr)
        return 1

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    duration_ms = payload.get("duration_ms")
    actual_duration = (float(duration_ms) / 1000.0) if isinstance(duration_ms, (int, float)) else elapsed
    _record_metrics(metrics_file, model=model, duration_seconds=actual_duration, usage=usage)
    print(
        "claude_summary "
        f"input_tokens={int(usage.get('input_tokens', 0) or 0)} "
        f"cache_read_tokens={int(usage.get('cache_read_input_tokens', 0) or 0)} "
        f"output_tokens={int(usage.get('output_tokens', 0) or 0)}"
    )

    result_text = payload.get("result")
    if isinstance(result_text, str) and result_text.strip():
        output_file.write_text(result_text.rstrip() + "\n", encoding="utf-8")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--model", default="")
    parser.add_argument("--allowed-tools", default=DEFAULT_ALLOWED_TOOLS)
    parser.add_argument("--max-turns", type=int, default=0)
    parser.add_argument("--timeout-seconds", type=int, default=1500)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    parser.add_argument("--events-file", type=Path, required=True)
    parser.add_argument("--stderr-file", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--metrics-file", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return run_claude(
        claude_bin=args.claude_bin,
        model=args.model,
        allowed_tools=args.allowed_tools,
        max_turns=args.max_turns,
        timeout_seconds=args.timeout_seconds,
        prompt_file=args.prompt_file,
        output_file=args.output_file,
        events_file=args.events_file,
        stderr_file=args.stderr_file,
        workspace=args.workspace,
        metrics_file=args.metrics_file,
    )


if __name__ == "__main__":
    raise SystemExit(main())

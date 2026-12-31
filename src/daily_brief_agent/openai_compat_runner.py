#!/usr/bin/env python3
"""OpenAI 兼容 Chat Completions API 后端（纯标准库实现）。

可无缝接入 DeepSeek、OpenAI、OpenRouter、通义千问、Kimi、智谱、Ollama / vLLM 等任意
OpenAI 兼容接口，并将真实 Token 消耗写入指标文件供邮件顶部统计栏使用。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def build_endpoint_url(api_base: str) -> str:
    """规范化补全 /chat/completions 端点路径。"""

    base = api_base.strip().rstrip("/")
    if not base:
        raise ValueError("OPENAI_API_BASE is required")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def extract_usage_counts(usage: dict[str, Any]) -> tuple[int, int, int, int]:
    """兼容 OpenAI 与 DeepSeek 的 usage 字段，返回 (uncached_in, cache_hit, out, reasoning)。"""

    prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
    output_tokens = int(usage.get("completion_tokens", 0) or 0)

    # DeepSeek 使用 prompt_cache_hit_tokens；OpenAI 使用 prompt_tokens_details.cached_tokens
    prompt_details = usage.get("prompt_tokens_details")
    cached_tokens = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
    if cached_tokens == 0 and isinstance(prompt_details, dict):
        cached_tokens = int(prompt_details.get("cached_tokens", 0) or 0)

    uncached_in = max(0, prompt_tokens - cached_tokens)

    completion_details = usage.get("completion_tokens_details")
    reasoning_tokens = 0
    if isinstance(completion_details, dict):
        reasoning_tokens = int(completion_details.get("reasoning_tokens", 0) or 0)

    return uncached_in, cached_tokens, output_tokens, reasoning_tokens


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

    uncached_in, cache_hit, out_tok, reasoning_tok = extract_usage_counts(usage)
    merged = {
        "provider": "openai_compat",
        "model": model,
        "attempts": int(prev.get("attempts", 0)) + 1,
        "tool_calls": int(prev.get("tool_calls", 0)),
        "duration_seconds": round(float(prev.get("duration_seconds", 0.0)) + float(duration_seconds), 2),
        "input_tokens": int(prev.get("input_tokens", 0)) + uncached_in,
        "output_tokens": int(prev.get("output_tokens", 0)) + out_tok,
        "thinking_tokens": int(prev.get("thinking_tokens", 0)) + reasoning_tok,
        "cache_read_tokens": int(prev.get("cache_read_tokens", 0)) + cache_hit,
        "total_tokens": int(prev.get("total_tokens", 0)) + uncached_in + out_tok,
    }
    metrics_file.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_openai_compat(
    *,
    api_base: str,
    api_key: str,
    model: str,
    prompt_file: Path,
    output_file: Path,
    events_file: Path,
    stderr_file: Path,
    max_tokens: int = 0,
    temperature: float | None = None,
    timeout_seconds: int = 600,
    metrics_file: Path | None = None,
) -> int:
    """调用 OpenAI 兼容 API 生成简报并落盘结果与诊断日志（严禁日志打印 API Key）。"""

    if not api_key.strip():
        stderr_file.write_text("openai_compat_error=api_key_missing\n", encoding="utf-8")
        print("openai_compat_error=api_key_missing", file=sys.stderr)
        return 1

    url = build_endpoint_url(api_base)
    prompt_text = prompt_file.read_text(encoding="utf-8")
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一位严谨的中文全球新闻与金融简报主编。严格遵守用户提示词中的编辑合同、"
                    "来源策略和 HTML 输出格式，只输出一行 Subject: 和完整 HTML，不附带额外解释或代码围栏。"
                ),
            },
            {"role": "user", "content": prompt_text},
        ],
    }
    if max_tokens > 0:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature

    output_file.write_text("", encoding="utf-8")
    stderr_file.write_text("", encoding="utf-8")
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key.strip()}",
            "User-Agent": "DailyBriefAgent/0.2",
        },
        method="POST",
    )

    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            raw_bytes = resp.read(16_000_000)
    except urllib.error.HTTPError as exc:
        err_body = exc.read(2048).decode("utf-8", "replace")
        stderr_file.write_text(f"http_status={exc.code}\n{err_body}\n", encoding="utf-8")
        print(f"openai_compat_error=http_{exc.code}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        stderr_file.write_text(f"transport_error={type(exc).__name__}\n", encoding="utf-8")
        print(f"openai_compat_error={type(exc).__name__}", file=sys.stderr)
        return 1

    elapsed = time.monotonic() - started
    raw_text = raw_bytes.decode("utf-8", "replace")
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError:
        stderr_file.write_text("response_json_invalid\n", encoding="utf-8")
        print("openai_compat_error=invalid_json", file=sys.stderr)
        return 1

    if not isinstance(payload, dict):
        print("openai_compat_error=invalid_payload", file=sys.stderr)
        return 1

    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    choices = payload.get("choices") if isinstance(payload.get("choices"), list) else []
    content = ""
    finish_reason = ""
    if choices and isinstance(choices[0], dict):
        finish_reason = str(choices[0].get("finish_reason") or "")
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            content = message["content"]

    event_record = {
        "provider": "openai_compat",
        "model": payload.get("model") or model,
        "finish_reason": finish_reason,
        "duration_seconds": round(elapsed, 2),
        "usage": usage,
    }
    with events_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event_record, ensure_ascii=False) + "\n")

    _record_metrics(metrics_file, model=str(payload.get("model") or model), duration_seconds=elapsed, usage=usage)
    uncached_in, cache_hit, out_tok, reasoning_tok = extract_usage_counts(usage)
    print(
        "openai_compat_summary "
        f"finish_reason={finish_reason or 'unknown'} "
        f"input_tokens={uncached_in} "
        f"cache_read_tokens={cache_hit} "
        f"output_tokens={out_tok} "
        f"thinking_tokens={reasoning_tok}"
    )

    if content.strip():
        output_file.write_text(content.rstrip() + "\n", encoding="utf-8")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-tokens", type=int, default=0)
    parser.add_argument("--temperature", type=float, default=None)
    parser.add_argument("--timeout-seconds", type=int, default=600)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--output-file", type=Path, required=True)
    parser.add_argument("--events-file", type=Path, required=True)
    parser.add_argument("--stderr-file", type=Path, required=True)
    parser.add_argument("--metrics-file", type=Path, default=None)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = os.environ.get(args.api_key_env, "")
    return run_openai_compat(
        api_base=args.api_base,
        api_key=api_key,
        model=args.model,
        max_tokens=args.max_tokens,
        temperature=args.temperature,
        timeout_seconds=args.timeout_seconds,
        prompt_file=args.prompt_file,
        output_file=args.output_file,
        events_file=args.events_file,
        stderr_file=args.stderr_file,
        metrics_file=args.metrics_file,
    )


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""在校验通过后的 HTML 邮件顶部注入简洁的 Token 与生成统计栏。"""

from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path
from typing import Any


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def format_usage_banner_html(metrics: dict[str, Any]) -> str:
    """生成适配 Gmail / Proton Mail / 网页端的极简顶部模型与 Token 消耗条。"""

    model = html.escape(str(metrics.get("model") or "unknown"))
    input_tokens = _int(metrics.get("input_tokens"))
    output_tokens = _int(metrics.get("output_tokens"))
    cache_read_tokens = _int(metrics.get("cache_read_tokens"))
    # 按全口径汇总（新增输入 + 缓存命中 + 输出），顶部仅展示模型名与总消耗，保持版面干净。
    total_with_cache = input_tokens + cache_read_tokens + output_tokens

    summary = f"模型 <strong>{model}</strong>｜消耗 <strong>{total_with_cache:,}</strong> tokens"
    return (
        '<div data-daily-brief-usage="1" '
        'style="max-width:760px;margin:12px auto 0 auto;padding:8px 14px;'
        'background-color:#F8FAFC;border:1px solid #E5E7EB;border-radius:4px;'
        "font-family:Arial,'PingFang SC','Microsoft YaHei',sans-serif;"
        'font-size:12px;line-height:1.5;color:#4B5563;">'
        f"{summary}"
        "</div>\n"
    )


def inject_usage_banner(message_text: str, metrics: dict[str, Any]) -> str:
    """将 Token 统计栏插入到 HTML 的 <body> 开标签之后；已有统计栏则不重复注入。"""

    if 'data-daily-brief-usage="1"' in message_text:
        return message_text
    banner = format_usage_banner_html(metrics)
    match = re.search(r"<body\b[^>]*>", message_text, flags=re.IGNORECASE)
    if match:
        insert_at = match.end()
        return message_text[:insert_at] + "\n" + banner + message_text[insert_at:].lstrip("\r\n")
    return message_text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message-file", type=Path, required=True)
    parser.add_argument("--metrics-file", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.metrics_file.is_file():
        return 0
    try:
        metrics = json.loads(args.metrics_file.read_text(encoding="utf-8"))
        if not isinstance(metrics, dict):
            return 0
        original = args.message_file.read_text(encoding="utf-8")
        updated = inject_usage_banner(original, metrics)
        if updated != original:
            args.message_file.write_text(updated, encoding="utf-8")
    except (OSError, json.JSONDecodeError, ValueError):
        return 0
    print("usage_banner=ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

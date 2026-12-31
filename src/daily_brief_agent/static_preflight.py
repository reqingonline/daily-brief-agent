#!/usr/bin/env python3
"""静态收件人预检模块：不依赖 Gmail OAuth，校验订阅状态合法性后放行预检。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .subscriber_store import StateError, validate_state


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        raw = json.loads(args.state.read_text(encoding="utf-8"))
        expected_owner = os.environ.get("GMAIL_OWNER", "").strip() or None
        validated = validate_state(raw, expected_owner=expected_owner)
    except (OSError, json.JSONDecodeError, StateError, ValueError):
        print("static_preflight_error=subscriber_state_invalid", file=sys.stderr)
        return 1

    recipients = validated.get("subscribers", [])
    if not recipients:
        print("static_preflight_error=no_subscribers", file=sys.stderr)
        return 1

    print(f"subscription_mode=static recipient_count={len(recipients)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

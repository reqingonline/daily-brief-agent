"""Send one generated brief separately to subscribers from a JSON state file."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse

from .subscriber_store import CHINA_TZ, StateError, normalize_sender


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
_ALLOWED_ENV_KEYS = {
    "EMAIL_ADDRESS",
    "EMAIL_PASSWORD",
    "EMAIL_SMTP_HOST",
    "EMAIL_SMTP_PORT",
    "SMTP_FROM",
    "DAILY_BRIEF_SUBJECT",
    "DAILY_BRIEF_UNSUBSCRIBE_MAP_FILE",
}


def load_env(path: str | Path | None = None) -> None:
    """Load allowlisted SMTP keys from an explicit or project-local env file."""

    selected = path or os.environ.get("DAILY_BRIEF_ENV_FILE") or DEFAULT_ENV_FILE
    env_path = Path(selected)
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise RuntimeError("could not read SMTP environment file") from exc
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or key not in _ALLOWED_ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        os.environ.setdefault(key, value)


def load_recipients(state_path: str | Path) -> list[str]:
    """Read, normalize, and deduplicate only the ``subscribers`` field."""

    import json

    path = Path(state_path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            state: Any = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError("could not read recipient state") from exc
    if not isinstance(state, dict) or not isinstance(state.get("subscribers"), list):
        raise StateError("recipient state has no subscribers array")
    recipients: set[str] = set()
    for value in state["subscribers"]:
        if not isinstance(value, str):
            raise StateError("subscribers must contain only strings")
        try:
            recipients.add(normalize_sender(value))
        except ValueError as exc:
            raise StateError("subscribers contains an invalid address") from exc
    return sorted(recipients)


class _ReadableHTMLParser(HTMLParser):
    """Extract a compact plain-text fallback from generated email HTML."""

    _BLOCK_TAGS = {
        "article",
        "blockquote",
        "br",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "li",
        "p",
        "section",
        "table",
        "tr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.skip_depth += 1
        if not self.skip_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")
        if not self.skip_depth and tag in {"td", "th"}:
            self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.skip_depth:
            self.skip_depth -= 1
            return
        if not self.skip_depth and tag in self._BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)


def html_to_text(content: str) -> str:
    parser = _ReadableHTMLParser()
    parser.feed(content)
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    compact: list[str] = []
    for line in lines:
        if line:
            compact.append(line)
        elif compact and compact[-1]:
            compact.append("")
    return "\n".join(compact).strip() + "\n"


def _looks_like_html(content: str) -> bool:
    sample = content.lstrip().lower()
    return sample.startswith("<!doctype html") or "<html" in sample[:500] or "<body" in sample[:500]


def _is_safe_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or "\r" in cleaned or "\n" in cleaned:
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def load_unsubscribe_urls(path: str | Path | None) -> dict[str, str]:
    """Optionally load a local `{email: unsubscribe_url}` map; fail-open on errors."""

    if path is None:
        return {}
    map_path = Path(path)
    if not map_path.is_file():
        return {}
    try:
        raw = json.loads(map_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for raw_email, raw_url in raw.items():
        if not isinstance(raw_email, str) or not _is_safe_http_url(raw_url):
            continue
        try:
            result[normalize_sender(raw_email)] = str(raw_url).strip()
        except ValueError:
            continue
    return result


def _append_html_unsubscribe_footer(content: str, unsubscribe_url: str) -> str:
    escaped_url = html.escape(unsubscribe_url, quote=True)
    footer = (
        '<div style="max-width:760px;margin:20px auto 0 auto;padding-top:12px;'
        'border-top:1px solid #E5E7EB;font-size:12px;color:#6B7280;text-align:center;">'
        f'如不再希望接收本简报，可点击 <a href="{escaped_url}" style="color:#4B5563;">一键退订</a>。'
        "</div>\n"
    )
    match = re.search(r"</body\s*>", content, flags=re.IGNORECASE)
    if match:
        return content[: match.start()] + footer + content[match.start() :]
    return content + footer


def build_message(
    sender: str,
    recipient: str,
    content: str,
    subject: str,
    *,
    unsubscribe_url: str | None = None,
) -> EmailMessage:
    normalized_sender = normalize_sender(sender)
    sender_domain = normalized_sender.rsplit("@", 1)[-1] if "@" in normalized_sender else None
    message = EmailMessage()
    message["From"] = normalized_sender
    message["To"] = normalize_sender(recipient)
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=sender_domain)
    safe_unsub = unsubscribe_url.strip() if _is_safe_http_url(unsubscribe_url) else ""
    if safe_unsub:
        message["List-Unsubscribe"] = f"<{safe_unsub}>"
    if _looks_like_html(content):
        plain_body = html_to_text(content)
        html_body = content
        if safe_unsub:
            plain_body = f"{plain_body.rstrip()}\n\n---\n一键退订：{safe_unsub}\n"
            html_body = _append_html_unsubscribe_footer(content, safe_unsub)
        message.set_content(plain_body)
        message.add_alternative(html_body, subtype="html")
    else:
        plain_body = content
        if safe_unsub:
            plain_body = f"{content.rstrip()}\n\n---\n一键退订：{safe_unsub}\n"
        message.set_content(plain_body)
    return message


def split_subject_body(content: str, fallback_subject: str) -> tuple[str, str]:
    """Remove a generated first ``Subject:`` line from the message body."""

    lines = content.lstrip("\ufeff").splitlines()
    first_nonempty = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first_nonempty is None:
        return fallback_subject, ""
    first_line = lines[first_nonempty].strip()
    prefix, separator, value = first_line.partition(":")
    if separator and prefix.strip().lower() == "subject" and value.strip():
        body_lines = lines[first_nonempty + 1 :]
        while body_lines and not body_lines[0].strip():
            body_lines.pop(0)
        return value.strip(), "\n".join(body_lines).rstrip() + "\n"
    return fallback_subject, content


def _smtp_config() -> tuple[str, int, str, str, str]:
    host = os.environ.get("EMAIL_SMTP_HOST") or os.environ.get("SMTP_HOST", "smtp.gmail.com")
    try:
        port = int(os.environ.get("EMAIL_SMTP_PORT") or os.environ.get("SMTP_PORT", "465"))
    except ValueError as exc:
        raise RuntimeError("SMTP_PORT must be an integer") from exc
    username = (
        os.environ.get("EMAIL_ADDRESS")
        or os.environ.get("SMTP_USERNAME")
        or os.environ.get("SMTP_USER")
        or ""
    )
    password = (
        os.environ.get("EMAIL_PASSWORD")
        or os.environ.get("SMTP_PASSWORD")
        or os.environ.get("GMAIL_APP_PASSWORD")
        or ""
    )
    sender = os.environ.get("SMTP_FROM") or username
    if not username or not password or not sender:
        raise RuntimeError("SMTP credentials are not configured")
    return host, port, username, password, normalize_sender(sender)


def _open_smtp_client(
    host: str,
    port: int,
    username: str,
    password: str,
    context: ssl.SSLContext,
) -> smtplib.SMTP:
    if port == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=context, timeout=60)
    else:
        client = smtplib.SMTP(host, port, timeout=60)
    try:
        if port != 465:
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(username, password)
    except Exception:
        try:
            client.close()
        except Exception:
            pass
        raise
    return client


def _close_smtp_client(client: smtplib.SMTP | None) -> None:
    if client is None:
        return
    try:
        client.quit()
    except Exception:
        try:
            client.close()
        except Exception:
            pass


def send_all(
    recipients: list[str],
    content: str,
    subject: str,
    *,
    unsubscribe_urls: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    host, port, username, password, sender = _smtp_config()
    context = ssl.create_default_context()
    success = 0
    failed = 0

    client: smtplib.SMTP | None = _open_smtp_client(host, port, username, password, context)
    try:
        for recipient in recipients:
            unsub_url = unsubscribe_urls.get(recipient) if unsubscribe_urls else None
            msg = build_message(sender, recipient, content, subject, unsubscribe_url=unsub_url)
            try:
                if client is None:
                    client = _open_smtp_client(host, port, username, password, context)
                client.send_message(msg)
                success += 1
            except smtplib.SMTPServerDisconnected:
                _close_smtp_client(client)
                client = None
                try:
                    client = _open_smtp_client(host, port, username, password, context)
                    client.send_message(msg)
                    success += 1
                except Exception:
                    _close_smtp_client(client)
                    client = None
                    failed += 1
            except Exception:
                failed += 1
    finally:
        _close_smtp_client(client)
    return success, failed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("message_file", type=Path)
    parser.add_argument("recipient_file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        load_env()
        generated = args.message_file.read_text(encoding="utf-8")
        recipients = load_recipients(args.recipient_file)
    except (OSError, StateError):
        print("smtp_send_error=input_invalid", file=sys.stderr)
        return 1

    print(f"recipient_count={len(recipients)}")
    if args.dry_run:
        print("dry_run=true send_success=0 send_failed=0")
        return 0
    if not recipients:
        print("send_success=0 send_failed=0")
        return 0

    fallback_subject = os.environ.get(
        "DAILY_BRIEF_SUBJECT",
        (
            "\u6bcf\u65e5\u5927\u4e8b\u4e0e\u5e02\u573a\u7b80\u62a5 - "
            f"{datetime.now(CHINA_TZ).strftime('%Y-%m-%d %H:%M')} "
            "\u4e2d\u56fd\u65f6\u95f4"
        ),
    )
    subject, content = split_subject_body(generated, fallback_subject)
    unsub_map_setting = os.environ.get("DAILY_BRIEF_UNSUBSCRIBE_MAP_FILE", "").strip()
    unsub_map_path = (
        Path(unsub_map_setting)
        if unsub_map_setting
        else args.recipient_file.parent / "web-unsubscribe-urls.json"
    )
    unsubscribe_urls = load_unsubscribe_urls(unsub_map_path)
    try:
        success, failed = send_all(
            recipients,
            content,
            subject,
            unsubscribe_urls=unsubscribe_urls or None,
        )
    except Exception:
        print("smtp_send_error=transport_failed", file=sys.stderr)
        return 1
    print(f"send_success={success} send_failed={failed}")
    if failed == 0:
        return 0
    return 2 if success > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

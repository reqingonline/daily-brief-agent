#!/usr/bin/env python3
"""可选的零依赖网站同步桥接模块（纯 Python 标准库）。

负责将新加坡 VPS 上生成的《每日大事与市场简报》与网站 Worker API
（`/api/brief/internal/*`）进行双向同步，无需在 VPS 上暴露任何入站端口：

1. `publish`：将已发送的简报 HTML 解析为结构化字段并推送到网站归档接口；
2. `send-confirmations`：轮询网站待确认订阅列表，通过现有 SMTP 发送中文 Double Opt-In
   确认邮件，并对发送成功的记录回执确认（ack）；
3. `sync-subscribers`：拉取网站已确认/已退订名单，原子合并到本地 `SubscriberStore`，
   可选写出本地 `0600` 退订链接映射，并将本地已退订的网站订阅者反向同步到网站；
4. `sync-unsubscribes`：手动或脚本调用，将退订邮箱批量推送到网站。

安全与兼容性约定：
- 未配置 `BRIEF_WEB_API_BASE` 或 `BRIEF_SYNC_TOKEN` 时静默退出（输出 `web_sync=disabled`
  并返回退出码 0），不破坏任何非网站部署用户；
- 严禁在标准输出、标准错误或异常信息中打印 Bearer Token、邮箱地址或确认/退订令牌。
"""

from __future__ import annotations

import argparse
import copy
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
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .smtp_send import DEFAULT_ENV_FILE, _smtp_config, split_subject_body
from .subscriber_store import (
    CHINA_TZ,
    StateError,
    normalize_sender,
    validate_state,
    write_atomic,
)


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATE_FILE = PROJECT_ROOT / "state" / "daily-brief-subscribers.json"
DEFAULT_TIMEOUT_SECONDS = 30
MAX_RESPONSE_BYTES = 2_000_000
MAX_CONFIRMATION_BATCH = 10
CONFIRMATION_SMTP_TIMEOUT = 20
LATE_EDITION_START_HOUR = 17
USER_AGENT = "daily-brief-agent-web-sync/1.0"

_ALLOWED_ENV_KEYS = {
    "BRIEF_WEB_API_BASE",
    "BRIEF_SYNC_TOKEN",
    "BRIEF_WEB_TIMEOUT_SECONDS",
    "GMAIL_OWNER",
    "EMAIL_ADDRESS",
    "EMAIL_PASSWORD",
    "EMAIL_SMTP_HOST",
    "EMAIL_SMTP_PORT",
    "SMTP_FROM",
    "DAILY_BRIEF_SUBJECT",
    "DAILY_BRIEF_UNSUBSCRIBE_MAP_FILE",
}

_SUBJECT_DATETIME_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})"
)
_SUBJECT_DATE_ONLY_RE = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})")
_SCRIPT_BLOCK_RE = re.compile(r"(?is)<script\b[^>]*>.*?</script\s*>")
_SCRIPT_OPEN_RE = re.compile(r"(?is)</?script\b[^>]*>")
_VERIFY_CODE_RE = re.compile(r"^\d{6}$")


class WebSyncError(RuntimeError):
    """网站同步过程中发生的安全脱敏错误，不含任何令牌或邮箱信息。"""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def load_web_sync_env(path: str | Path | None = None) -> None:
    """从允许列表读取 `.env` 中的网站同步与 SMTP 环境变量（不覆盖已有环境变量）。"""

    selected = path or os.environ.get("DAILY_BRIEF_ENV_FILE") or DEFAULT_ENV_FILE
    env_path = Path(selected)
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise WebSyncError("env_read_failed") from exc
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


def _is_safe_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or "\r" in cleaned or "\n" in cleaned:
        return False
    parsed = urlparse(cleaned)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _web_sync_config() -> tuple[str, str, int] | None:
    """读取网站 API 基础地址与同步令牌；任一未配置时返回 None 表示静默禁用。"""

    base_url = os.environ.get("BRIEF_WEB_API_BASE", "").strip()
    token = os.environ.get("BRIEF_SYNC_TOKEN", "").strip()
    if not base_url or not token:
        return None
    if not _is_safe_http_url(base_url):
        raise WebSyncError("invalid_api_base")
    if "\r" in token or "\n" in token:
        raise WebSyncError("invalid_sync_token")
    timeout_raw = os.environ.get("BRIEF_WEB_TIMEOUT_SECONDS", "").strip()
    timeout = DEFAULT_TIMEOUT_SECONDS
    if timeout_raw:
        try:
            timeout = max(5, int(timeout_raw))
        except ValueError as exc:
            raise WebSyncError("invalid_timeout") from exc
    return base_url.rstrip("/"), token, timeout


def _api_request(
    base_url: str,
    token: str,
    method: str,
    path: str,
    payload: Mapping[str, Any] | None = None,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """向网站内部接口发送携带 Bearer 鉴权的 JSON 请求并校验 200 响应。"""

    url = f"{base_url.rstrip('/')}{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None) or response.getcode()
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        raise WebSyncError(f"http_error:{exc.code}") from None
    except URLError:
        raise WebSyncError("network_error") from None
    except TimeoutError:
        raise WebSyncError("timeout_error") from None
    except OSError:
        raise WebSyncError("transport_error") from None

    if status != 200:
        raise WebSyncError(f"unexpected_status:{status}")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WebSyncError("response_too_large")

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise WebSyncError("invalid_json_response") from None
    if not isinstance(parsed, dict):
        raise WebSyncError("invalid_json_object")
    return parsed


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def strip_script_tags(html_content: str) -> str:
    """清理 HTML 中的 `<script>` 标签（防御性清洗，避免脚本进入归档内容）。"""

    cleaned = _SCRIPT_BLOCK_RE.sub("", html_content)
    return _SCRIPT_OPEN_RE.sub("", cleaned)


class _BriefContentExtractor(HTMLParser):
    """从简报 HTML 中提取“一、本期 5 个要点”列表与顶部统计栏文本。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.highlights_li: list[str] = []
        self.highlights_p: list[str] = []
        self.usage_parts: list[str] = []

        self._in_h2 = False
        self._h2_parts: list[str] = []
        self._in_highlights_section = False

        self._li_depth = 0
        self._li_parts: list[str] = []
        self._p_depth = 0
        self._p_parts: list[str] = []

        self._usage_depth = 0
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}

        if tag in {"script", "style"}:
            self._skip_depth += 1
            return

        if self._usage_depth > 0:
            self._usage_depth += 1
        elif attr_map.get("data-daily-brief-usage") == "1":
            self._usage_depth = 1

        if tag == "h2":
            self._in_h2 = True
            self._h2_parts = []
            # 遇到下一个二级标题时退出“本期 5 个要点”板块
            if self._in_highlights_section:
                self._in_highlights_section = False
            return

        if self._in_highlights_section:
            if tag == "li":
                if self._li_depth == 0:
                    self._li_parts = []
                self._li_depth += 1
            elif tag == "p" and self._li_depth == 0:
                if self._p_depth == 0:
                    self._p_parts = []
                self._p_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return

        if self._usage_depth > 0:
            self._usage_depth -= 1

        if tag == "h2" and self._in_h2:
            self._in_h2 = False
            heading = _clean_text("".join(self._h2_parts))
            self._h2_parts = []
            if "本期" in heading and "要点" in heading:
                self._in_highlights_section = True
            return

        if self._in_highlights_section:
            if tag == "li" and self._li_depth > 0:
                self._li_depth -= 1
                if self._li_depth == 0:
                    item = _clean_text("".join(self._li_parts))
                    if item:
                        self.highlights_li.append(item)
                    self._li_parts = []
            elif tag == "p" and self._p_depth > 0 and self._li_depth == 0:
                self._p_depth -= 1
                if self._p_depth == 0:
                    item = _clean_text("".join(self._p_parts))
                    if item:
                        self.highlights_p.append(item)
                    self._p_parts = []

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._usage_depth > 0:
            self.usage_parts.append(data)
        if self._in_h2:
            self._h2_parts.append(data)
        if self._in_highlights_section:
            if self._li_depth > 0:
                self._li_parts.append(data)
            elif self._p_depth > 0:
                self._p_parts.append(data)

    @property
    def highlights(self) -> list[str]:
        return self.highlights_li if self.highlights_li else self.highlights_p

    @property
    def usage_text(self) -> str:
        return _clean_text("".join(self.usage_parts))


def parse_brief_for_publish(
    raw_message: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """解析完整简报文本，构造 `/api/brief/internal/publish` 请求体。"""

    current = (now or datetime.now(CHINA_TZ)).astimezone(CHINA_TZ)
    fallback_subject = os.environ.get(
        "DAILY_BRIEF_SUBJECT",
        f"每日大事与市场简报 - {current.strftime('%Y-%m-%d %H:%M')} 中国时间",
    )
    subject, body = split_subject_body(raw_message, fallback_subject)

    dt_match = _SUBJECT_DATETIME_RE.search(subject)
    if dt_match:
        date_str = dt_match.group("date")
        hour = int(dt_match.group("hour"))
        minute = int(dt_match.group("minute"))
        published_at = f"{date_str}T{hour:02d}:{minute:02d}:00+08:00"
        is_evening = hour >= LATE_EDITION_START_HOUR
    else:
        date_match = _SUBJECT_DATE_ONLY_RE.search(subject)
        if date_match:
            date_str = date_match.group("date")
            published_at = f"{date_str}T{current.strftime('%H:%M:%S')}+08:00"
            is_evening = current.hour >= LATE_EDITION_START_HOUR
        else:
            date_str = current.strftime("%Y-%m-%d")
            published_at = current.isoformat(timespec="seconds")
            is_evening = current.hour >= LATE_EDITION_START_HOUR

    edition = "晚间版" if is_evening else "早间版"
    issue_key = f"{date_str}-{'evening' if is_evening else 'morning'}"

    cleaned_html = strip_script_tags(body).strip()
    extractor = _BriefContentExtractor()
    extractor.feed(cleaned_html)

    return {
        "issue_key": issue_key,
        "published_at": published_at,
        "edition": edition,
        "subject": subject,
        "highlights": extractor.highlights,
        "usage_text": extractor.usage_text,
        "html_content": cleaned_html,
    }


def publish_brief(
    base_url: str,
    token: str,
    message_path: str | Path,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """读取本地简报文件并发布到 `/api/brief/internal/publish`。"""

    try:
        raw_message = Path(message_path).read_text(encoding="utf-8")
    except OSError as exc:
        raise WebSyncError("message_read_failed") from exc

    payload = parse_brief_for_publish(raw_message, now=now)
    response = _api_request(
        base_url,
        token,
        "POST",
        "/api/brief/internal/publish",
        payload,
        timeout=timeout,
    )
    if response.get("ok") is not True:
        raise WebSyncError("publish_not_ok")
    return {"issue_key": payload["issue_key"], "response": response}


def build_verification_code_email(
    *,
    sender: str,
    recipient: str,
    verify_code: str,
    expires_in_minutes: int = 15,
) -> EmailMessage:
    """构造无链接的 6 位数字订阅验证码邮件（纯事务通知，零 URL 与 <a> 标签）。"""

    if not isinstance(verify_code, str) or not _VERIFY_CODE_RE.fullmatch(verify_code):
        raise ValueError("invalid verify_code")
    if isinstance(expires_in_minutes, bool) or not isinstance(expires_in_minutes, int) or expires_in_minutes <= 0:
        minutes = 15
    else:
        minutes = expires_in_minutes

    normalized_sender = normalize_sender(sender)
    sender_domain = normalized_sender.rsplit("@", 1)[-1] if "@" in normalized_sender else None

    message = EmailMessage()
    message["From"] = normalized_sender
    message["To"] = normalize_sender(recipient)
    message["Subject"] = "每日大事与市场简报：你的订阅验证码"
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=sender_domain)

    plain_body = (
        "你好，\n\n"
        "你正在订阅《每日大事与市场简报》，本次 6 位数字验证码为：\n\n"
        f"{verify_code}\n\n"
        f"有效期 {minutes} 分钟，请回到简报订阅页面填入这 6 位数字即可完成订阅，无需点击任何链接。\n"
        "如果不是你本人操作，忽略这封邮件即可。\n"
    )
    message.set_content(plain_body)

    html_body = (
        "<!DOCTYPE html><html><body style=\"margin:0;padding:18px;background-color:#FFFFFF;"
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;"
        'font-size:14px;line-height:1.75;color:#1F2937;">'
        '<div style="max-width:520px;">'
        '<p style="margin:0 0 12px 0;">你好，</p>'
        '<p style="margin:0 0 14px 0;">你正在订阅《每日大事与市场简报》，本次订阅验证码如下：</p>'
        '<div style="margin:16px 0;padding:14px 18px;background-color:#F8FAFC;'
        'border:1px solid #E5E7EB;border-radius:8px;text-align:center;'
        "font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace;"
        'font-size:28px;letter-spacing:6px;font-weight:700;color:#111827;">'
        f"{verify_code}"
        "</div>"
        '<p style="margin:0 0 12px 0;">'
        f"有效期 {minutes} 分钟，请回到简报订阅页面填入这 6 位数字即可完成订阅，无需点击任何链接。"
        "</p>"
        '<p style="margin:0;font-size:12px;color:#6B7280;">'
        "如果不是你本人操作，忽略这封邮件即可。"
        "</p>"
        "</div></body></html>"
    )
    message.add_alternative(html_body, subtype="html")
    return message


def build_confirmation_email(
    *,
    sender: str,
    recipient: str,
    confirm_url: str,
    unsubscribe_url: str | None = None,
) -> EmailMessage:
    """构造中文 Double Opt-In 订阅确认邮件（克制自然排版，提升主收件箱直达率）。"""

    if not _is_safe_http_url(confirm_url):
        raise ValueError("invalid confirm_url")
    safe_unsub = unsubscribe_url.strip() if _is_safe_http_url(unsubscribe_url) else ""

    normalized_sender = normalize_sender(sender)
    sender_domain = normalized_sender.rsplit("@", 1)[-1] if "@" in normalized_sender else None

    message = EmailMessage()
    message["From"] = normalized_sender
    message["To"] = normalize_sender(recipient)
    message["Subject"] = "请确认订阅：每日大事与市场简报"
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=sender_domain)

    clean_confirm = confirm_url.strip()
    plain_lines = [
        "你好，",
        "",
        "刚收到你在网站提交的《每日大事与市场简报》订阅申请。",
        "为确认是本人操作，请在 24 小时内打开下面这个链接完成确认：",
        "",
        clean_confirm,
        "",
        "确认后，下一期（每日 06:00 早间版 / 18:00 晚间版）会自动发到这个邮箱。",
        "如果不是你本人提交的，直接忽略这封邮件即可。",
    ]
    if safe_unsub:
        plain_lines.extend(["", f"后续如需取消订阅，随时打开：{safe_unsub}"])
    message.set_content("\n".join(plain_lines) + "\n")

    escaped_confirm = html.escape(clean_confirm, quote=True)
    unsub_block = ""
    if safe_unsub:
        escaped_unsub = html.escape(safe_unsub, quote=True)
        unsub_block = (
            '<p style="margin:18px 0 0 0;font-size:12px;color:#6B7280;">'
            f'后续如需取消订阅，可随时点此 <a href="{escaped_unsub}" style="color:#4B5563;">退订</a>。'
            "</p>"
        )

    html_body = (
        "<!DOCTYPE html><html><body style=\"margin:0;padding:18px;background-color:#FFFFFF;"
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;"
        'font-size:14px;line-height:1.75;color:#1F2937;">'
        '<div style="max-width:560px;">'
        '<p style="margin:0 0 12px 0;">你好，</p>'
        '<p style="margin:0 0 12px 0;">'
        "刚收到你在网站提交的《每日大事与市场简报》订阅申请。为确认是本人操作，请在 24 小时内点击下方链接完成确认："
        "</p>"
        '<p style="margin:16px 0;word-break:break-all;">'
        f'<a href="{escaped_confirm}" style="color:#0F3D6E;text-decoration:underline;">'
        f"{escaped_confirm}</a>"
        "</p>"
        '<p style="margin:0 0 12px 0;">'
        "确认后，下一期（每日 06:00 早间版 / 18:00 晚间版）会自动发到这个邮箱。如果不是你本人提交的，直接忽略即可。"
        "</p>"
        f"{unsub_block}"
        "</div></body></html>"
    )
    message.add_alternative(html_body, subtype="html")
    return message


def _send_messages_via_smtp(
    messages: Sequence[tuple[int, EmailMessage]],
    *,
    smtp_timeout: int = CONFIRMATION_SMTP_TIMEOUT,
    on_sent: Callable[[int], None] | None = None,
) -> list[int]:
    """复用现有 SMTP 配置逐封发送确认邮件，支持每封成功即刻回调 ack。"""

    if not messages:
        return []
    host, port, username, password, _sender = _smtp_config()
    context = ssl.create_default_context()
    succeeded: list[int] = []

    if port == 465:
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, context=context, timeout=smtp_timeout)
    else:
        client = smtplib.SMTP(host, port, timeout=smtp_timeout)
    with client:
        if port != 465:
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        client.login(username, password)
        for item_id, message in messages:
            try:
                client.send_message(message)
            except Exception:
                continue
            succeeded.append(item_id)
            if on_sent is not None:
                on_sent(item_id)
    return succeeded


_DEFAULT_SEND_MESSAGES_VIA_SMTP = _send_messages_via_smtp


def fetch_pending(
    base_url: str,
    token: str,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """拉取 `/api/brief/internal/pending` 待发确认信队列。"""

    response = _api_request(
        base_url,
        token,
        "GET",
        "/api/brief/internal/pending",
        timeout=timeout,
    )
    items = response.get("items")
    if not isinstance(items, list):
        raise WebSyncError("invalid_pending_items")
    return [item for item in items if isinstance(item, dict)]


def ack_pending(
    base_url: str,
    token: str,
    ids: Sequence[int],
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> int:
    """回执确认已成功发送确认邮件的待处理记录 ID。"""

    clean_ids = [int(i) for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    if not clean_ids:
        return 0
    response = _api_request(
        base_url,
        token,
        "POST",
        "/api/brief/internal/pending/ack",
        {"ids": clean_ids},
        timeout=timeout,
    )
    if response.get("ok") is not True:
        raise WebSyncError("pending_ack_not_ok")
    acked = response.get("acked", len(clean_ids))
    return int(acked) if isinstance(acked, int) and not isinstance(acked, bool) else len(clean_ids)


def send_confirmations(
    base_url: str,
    token: str,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    send_batch_fn: Callable[[Sequence[tuple[int, EmailMessage]]], list[int]] | None = None,
    sender_override: str | None = None,
    max_batch: int = MAX_CONFIRMATION_BATCH,
) -> dict[str, int]:
    """拉取待确认订阅、逐封发送确认信并即刻向网站回执（避免部分超时导致 30s 重复发送）。"""

    all_items = fetch_pending(base_url, token, timeout=timeout)
    batch_limit = max(1, int(max_batch))
    items = all_items[:batch_limit]
    fetched = len(items)
    if fetched == 0:
        return {"fetched": 0, "sent": 0, "acked": 0, "failed": 0}

    if sender_override is not None:
        sender = normalize_sender(sender_override)
    else:
        _host, _port, _user, _pwd, sender = _smtp_config()

    prepared: list[tuple[int, EmailMessage]] = []
    invalid_count = 0
    for item in items:
        item_id = item.get("id")
        if not isinstance(item_id, int) or isinstance(item_id, bool):
            invalid_count += 1
            continue
        raw_email = item.get("email")
        raw_code = str(item.get("verify_code") or "").strip()
        confirm_url = item.get("confirm_url")
        unsubscribe_url = item.get("unsubscribe_url")
        try:
            recipient = normalize_sender(str(raw_email))
            if _VERIFY_CODE_RE.fullmatch(raw_code):
                raw_expires = item.get("expires_in_minutes", 15)
                try:
                    expires_in_minutes = int(raw_expires)
                    if isinstance(raw_expires, bool) or expires_in_minutes <= 0:
                        expires_in_minutes = 15
                except (TypeError, ValueError):
                    expires_in_minutes = 15
                email_msg = build_verification_code_email(
                    sender=sender,
                    recipient=recipient,
                    verify_code=raw_code,
                    expires_in_minutes=expires_in_minutes,
                )
            else:
                email_msg = build_confirmation_email(
                    sender=sender,
                    recipient=recipient,
                    confirm_url=str(confirm_url or ""),
                    unsubscribe_url=str(unsubscribe_url) if unsubscribe_url is not None else None,
                )
        except ValueError:
            invalid_count += 1
            continue
        prepared.append((item_id, email_msg))

    sent_ids: list[int] = []
    acked = 0
    ack_errors = 0

    def _ack_one(item_id: int) -> None:
        nonlocal acked, ack_errors
        try:
            acked += ack_pending(base_url, token, [item_id], timeout=timeout)
        except WebSyncError:
            ack_errors += 1

    if send_batch_fn is None and _send_messages_via_smtp is _DEFAULT_SEND_MESSAGES_VIA_SMTP:
        try:
            sent_ids = _send_messages_via_smtp(
                prepared,
                smtp_timeout=CONFIRMATION_SMTP_TIMEOUT,
                on_sent=_ack_one,
            )
        except Exception as exc:
            if not sent_ids:
                raise WebSyncError("smtp_send_failed") from exc
    else:
        sender_fn = send_batch_fn or _send_messages_via_smtp
        for item_id, email_msg in prepared:
            try:
                batch_sent = sender_fn([(item_id, email_msg)])
            except Exception as exc:
                if not sent_ids:
                    raise WebSyncError("smtp_send_failed") from exc
                break
            for sid in batch_sent:
                sent_ids.append(sid)
                _ack_one(sid)

    failed = (len(prepared) - len(sent_ids)) + invalid_count + ack_errors
    return {
        "fetched": fetched,
        "sent": len(sent_ids),
        "acked": acked,
        "failed": max(0, failed),
    }


def fetch_subscribers(
    base_url: str,
    token: str,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[dict[str, str], set[str]]:
    """拉取 `/api/brief/internal/subscribers`，返回 `(active_url_map, unsubscribed_set)`。"""

    response = _api_request(
        base_url,
        token,
        "GET",
        "/api/brief/internal/subscribers",
        timeout=timeout,
    )
    active_raw = response.get("active")
    unsub_raw = response.get("unsubscribed")
    if not isinstance(active_raw, list) or not isinstance(unsub_raw, list):
        raise WebSyncError("invalid_subscribers_payload")

    active_map: dict[str, str] = {}
    for entry in active_raw:
        if not isinstance(entry, dict):
            continue
        raw_email = entry.get("email")
        if not isinstance(raw_email, str):
            continue
        try:
            addr = normalize_sender(raw_email)
        except ValueError:
            continue
        raw_url = entry.get("unsubscribe_url")
        active_map[addr] = raw_url.strip() if _is_safe_http_url(raw_url) else ""

    unsubscribed: set[str] = set()
    for raw_email in unsub_raw:
        if not isinstance(raw_email, str):
            continue
        try:
            unsubscribed.add(normalize_sender(raw_email))
        except ValueError:
            continue

    return active_map, unsubscribed


def push_unsubscribes(
    base_url: str,
    token: str,
    emails: Sequence[str],
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> int:
    """向 `/api/brief/internal/sync-unsubscribes` 推送本地退订邮箱列表。"""

    normalized: list[str] = []
    seen: set[str] = set()
    for item in emails:
        try:
            addr = normalize_sender(item)
        except ValueError:
            continue
        if addr not in seen:
            seen.add(addr)
            normalized.append(addr)

    if not normalized:
        return 0

    response = _api_request(
        base_url,
        token,
        "POST",
        "/api/brief/internal/sync-unsubscribes",
        {"emails": normalized},
        timeout=timeout,
    )
    if response.get("ok") is not True:
        raise WebSyncError("sync_unsubscribes_not_ok")
    updated = response.get("updated", len(normalized))
    return int(updated) if isinstance(updated, int) and not isinstance(updated, bool) else len(normalized)


def _read_unsubscribe_url_map(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: dict[str, str] = {}
    for raw_email, raw_url in data.items():
        if not isinstance(raw_email, str) or not isinstance(raw_url, str):
            continue
        try:
            addr = normalize_sender(raw_email)
        except ValueError:
            continue
        result[addr] = raw_url.strip() if _is_safe_http_url(raw_url) else ""
    return result


def _read_unsubscribed_snapshot(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if isinstance(data, dict):
        items = data.get("unsubscribed")
    elif isinstance(data, list):
        items = data
    else:
        return set()
    if not isinstance(items, list):
        return set()
    result: set[str] = set()
    for raw_email in items:
        if not isinstance(raw_email, str):
            continue
        try:
            result.add(normalize_sender(raw_email))
        except ValueError:
            continue
    return result


def sync_subscribers(
    base_url: str,
    token: str,
    state_path: str | Path,
    *,
    unsubscribe_urls_out: str | Path | None = None,
    unsubscribed_snapshot_path: str | Path | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    expected_owner: str | None = None,
) -> dict[str, int]:
    """将网站订阅/退订状态原子同步到本地 `SubscriberStore` JSON。"""

    path = Path(state_path)
    try:
        raw_state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WebSyncError("state_read_failed") from exc

    owner_check = expected_owner
    if owner_check is None:
        env_owner = os.environ.get("GMAIL_OWNER", "").strip()
        owner_check = env_owner or None

    try:
        current = validate_state(raw_state, expected_owner=owner_check)
    except StateError as exc:
        raise WebSyncError("state_invalid") from exc

    local_subscribers = {normalize_sender(addr) for addr in current["subscribers"]}
    unsub_map_path = Path(unsubscribe_urls_out) if unsubscribe_urls_out is not None else None
    previous_web_map = _read_unsubscribe_url_map(unsub_map_path)
    snapshot_path = (
        Path(unsubscribed_snapshot_path)
        if unsubscribed_snapshot_path is not None
        else (unsub_map_path.parent if unsub_map_path is not None else path.parent)
        / "web-unsubscribed-snapshot.json"
    )
    previous_known_unsubscribed = _read_unsubscribed_snapshot(snapshot_path)

    active_map, web_unsubscribed = fetch_subscribers(base_url, token, timeout=timeout)
    web_active_emails = set(active_map.keys())

    # 若之前已从网站同步过某邮箱，但本次在本地已被（如 IMAP/Gmail 退订）移除，
    # 则先反向同步给网站，避免网站侧把本地已退订用户重新加回。
    pushed_unsubscribes = 0
    if previous_web_map:
        locally_unsubscribed = sorted(
            (set(previous_web_map.keys()) & web_active_emails) - local_subscribers - web_unsubscribed
        )
        if locally_unsubscribed:
            pushed_unsubscribes = push_unsubscribes(
                base_url,
                token,
                locally_unsubscribed,
                timeout=timeout,
            )
            for addr in locally_unsubscribed:
                web_active_emails.discard(addr)
                active_map.pop(addr, None)
                web_unsubscribed.add(addr)

    # 仅移除“新增的”网站退订，避免曾从网站退订但后续通过 IMAP 重新订阅的读者被重复误删。
    newly_unsubscribed = web_unsubscribed - previous_known_unsubscribed
    merged = (local_subscribers | web_active_emails) - newly_unsubscribed
    added = len(merged - local_subscribers)
    removed = len(local_subscribers - merged)

    if merged != local_subscribers:
        updated = copy.deepcopy(current)
        updated["subscribers"] = sorted(merged)
        updated["updated_at"] = datetime.now(CHINA_TZ).isoformat(timespec="seconds")
        try:
            validated = validate_state(updated, expected_owner=owner_check)
            write_atomic(path, validated)
        except StateError as exc:
            raise WebSyncError("state_write_failed") from exc

    if unsub_map_path is not None:
        new_map = {
            email: url
            for email, url in sorted(active_map.items())
            if email in merged
        }
        try:
            write_atomic(unsub_map_path, new_map)
        except StateError as exc:
            raise WebSyncError("unsubscribe_map_write_failed") from exc

    try:
        write_atomic(
            snapshot_path,
            {"version": 1, "unsubscribed": sorted(web_unsubscribed)},
        )
    except StateError as exc:
        raise WebSyncError("unsubscribed_snapshot_write_failed") from exc

    return {
        "added": added,
        "removed": removed,
        "pushed_unsubscribes": pushed_unsubscribes,
        "total": len(merged),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="每日简报网站归档与订阅同步桥接工具")
    subparsers = parser.add_subparsers(dest="command", required=True)

    confirm_parser = subparsers.add_parser(
        "send-confirmations",
        help="轮询待确认订阅队列并发送中文 Double Opt-In 确认邮件",
    )
    confirm_parser.add_argument(
        "--quiet-empty",
        action="store_true",
        help="待发队列为空时不向标准输出打印常规汇总行（供高频 systemd 定时器使用）",
    )

    sync_parser = subparsers.add_parser(
        "sync-subscribers",
        help="从网站拉取已确认/已退订名单并原子同步到本地订阅状态文件",
    )
    sync_parser.add_argument("--state", type=Path, default=DEFAULT_STATE_FILE)
    sync_parser.add_argument("--unsubscribe-urls-out", type=Path, default=None)

    pub_parser = subparsers.add_parser(
        "publish",
        help="解析已发送简报并发布到网站归档接口",
    )
    pub_parser.add_argument("--message", type=Path, required=True)

    unsub_parser = subparsers.add_parser(
        "sync-unsubscribes",
        help="将本地退订邮箱列表推送到网站同步接口",
    )
    unsub_parser.add_argument("--emails", nargs="+", required=True)

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        load_web_sync_env()
        config = _web_sync_config()
    except WebSyncError as exc:
        print(f"web_sync_error={exc.code}", file=sys.stderr)
        return 1

    if config is None:
        print("web_sync=disabled")
        return 0

    base_url, token, timeout = config

    try:
        if args.command == "send-confirmations":
            stats = send_confirmations(base_url, token, timeout=timeout)
            if stats["failed"] > 0:
                print(
                    "web_confirmations=partial "
                    f"fetched={stats['fetched']} "
                    f"sent={stats['sent']} "
                    f"acked={stats['acked']} "
                    f"failed={stats['failed']}"
                )
                return 1
            if stats["fetched"] == 0 and getattr(args, "quiet_empty", False):
                return 0
            print(
                "web_confirmations=ok "
                f"fetched={stats['fetched']} "
                f"sent={stats['sent']} "
                f"acked={stats['acked']}"
            )
            return 0

        if args.command == "sync-subscribers":
            stats = sync_subscribers(
                base_url,
                token,
                args.state,
                unsubscribe_urls_out=args.unsubscribe_urls_out,
                timeout=timeout,
            )
            print(
                "web_subscribers=ok "
                f"added={stats['added']} "
                f"removed={stats['removed']} "
                f"pushed_unsubscribes={stats['pushed_unsubscribes']} "
                f"total={stats['total']}"
            )
            return 0

        if args.command == "publish":
            result = publish_brief(base_url, token, args.message, timeout=timeout)
            print(f"web_publish=ok issue_key={result['issue_key']}")
            return 0

        if args.command == "sync-unsubscribes":
            updated = push_unsubscribes(base_url, token, args.emails, timeout=timeout)
            print(f"web_unsubscribes=ok updated={updated}")
            return 0

    except WebSyncError as exc:
        print(f"web_sync_error={exc.code}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"web_sync_error=unexpected:{type(exc).__name__}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())

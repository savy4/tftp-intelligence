"""Minimal Telegram Bot API client: sendMessage plus the calls staff feedback needs.

Outcomes are classified so the outbox never double-posts blindly:
- sent:      Telegram confirmed and returned a message ID.
- retry:     definitely not delivered (rate limited, or the connection never opened).
- failed:    Telegram refused it (bad chat ID, bot not admin, bad token, bad HTML).
- ambiguous: we cannot tell (timeout after sending, server error). Never retried
             automatically; the admin is told and can retry by hand.

The bot token is part of the URL, so error text is built only from Telegram's
description and status code, never from the URL or exception messages.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import httpx

from tftp.adapters import base
from tftp.config import Settings

log = logging.getLogger(__name__)

API = "https://api.telegram.org"


@dataclass
class SendResult:
    status: str  # sent | retry | failed | ambiguous
    message_id: str | None = None
    error: str | None = None
    retry_after: int | None = None


def send_message(
    settings: Settings,
    chat_id: str,
    text: str,
    preview_url: str | None = None,
    reply_markup: dict | None = None,
) -> SendResult:
    """Send HTML text. Link previews are off unless `preview_url` names the link to preview."""
    if not settings.telegram_bot_token:
        return SendResult("failed", error="TELEGRAM_BOT_TOKEN is not set")
    token = settings.telegram_bot_token.get_secret_value()
    body = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": (
            {"url": preview_url, "prefer_large_media": False, "show_above_text": False}
            if preview_url
            else {"is_disabled": True}
        ),
    }
    if reply_markup:
        body["reply_markup"] = reply_markup
    try:
        res = base.HTTP.request("POST", f"{API}/bot{token}/sendMessage", json=body)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        return SendResult("retry", error=f"could not connect ({type(exc).__name__})")
    except httpx.HTTPError as exc:
        return SendResult("ambiguous", error=f"no confirmation ({type(exc).__name__})")
    except Exception as exc:  # unsafe URL, oversize response: treat as unknown
        return SendResult("ambiguous", error=f"no confirmation ({type(exc).__name__})")

    try:
        data = json.loads(res.content)
    except ValueError:
        data = {}
    description = str(data.get("description") or "")[:200]
    if res.status_code == 200 and data.get("ok"):
        msg_id = (data.get("result") or {}).get("message_id")
        return SendResult("sent", message_id=str(msg_id) if msg_id is not None else None)
    if res.status_code == 429:
        retry = (data.get("parameters") or {}).get("retry_after")
        return SendResult(
            "retry",
            error=f"rate limited: {description}",
            retry_after=int(retry) if retry else None,
        )
    if 400 <= res.status_code < 500:
        return SendResult("failed", error=f"HTTP {res.status_code}: {description}")
    return SendResult("ambiguous", error=f"HTTP {res.status_code}: {description}")


def call(settings: Settings, method: str, body: dict) -> tuple[bool, dict]:
    """Any other Bot API method. Returns (ok, result-or-{}); never raises or leaks the token.

    On a network failure the result is {"network_error": True} so callers can retry.
    """
    if not settings.telegram_bot_token:
        return False, {}
    token = settings.telegram_bot_token.get_secret_value()
    try:
        res = base.HTTP.request("POST", f"{API}/bot{token}/{method}", json=body)
        data = json.loads(res.content)
    except Exception as exc:  # network, oversize, bad JSON
        log.warning("telegram.call_failed", extra={"method": method, "error": type(exc).__name__})
        return False, {"network_error": True}
    if res.status_code == 200 and data.get("ok"):
        result = data.get("result")
        return True, result if isinstance(result, dict) else {"items": result}
    log.warning(
        "telegram.call_refused",
        extra={
            "method": method,
            "status": res.status_code,
            "description": str(data.get("description") or "")[:200],
        },
    )
    return False, {}

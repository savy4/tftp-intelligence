"""Durable alert outbox: send queued alerts to Telegram, and admin notices.

Modes (all switches default to the safe side):
- NOTIFICATIONS_ENABLED=false: nothing is sent or marked; alerts wait and expire.
- NOTIFICATIONS_ENABLED=true, DRY_RUN=true: alerts are marked 'previewed' and logged,
  no network call. Lets staff review what would have gone out without a backlog
  flooding the channel when live delivery is switched on.
- NOTIFICATIONS_ENABLED=true, DRY_RUN=false: sent to the configured channel
  (TELEGRAM_CHANNEL=test by default).

Pause (`tftp alerts pause`) stops channel delivery; admin notices still go out.
Exactly-once delivery is impossible, so every attempt is recorded before the
request, and an attempt whose result is unknown is marked 'ambiguous' and never
retried automatically.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import psycopg

from tftp import telegram
from tftp.alerts import LANE_ORDER, esc
from tftp.config import Settings
from tftp.overrides import rejected_notice_key

log = logging.getLogger(__name__)

STALE_SENDING = timedelta(minutes=10)
Sender = Callable[..., telegram.SendResult]  # (settings, chat_id, text[, preview_url])


@dataclass
class DeliverySummary:
    mode: str = "disabled"
    sent: int = 0
    previewed: int = 0
    retry_later: int = 0
    failed: int = 0
    ambiguous: int = 0
    expired: int = 0
    recovered_ambiguous: int = 0
    paused: bool = False
    rate_limited: bool = False
    errors: list[str] = field(default_factory=list)


def is_paused(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'notifications_paused'"
    ).fetchone()
    return bool(row and row["value"] is True)


def set_paused(conn: psycopg.Connection, paused: bool) -> None:
    conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES ('notifications_paused', %s::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        (json.dumps(paused),),
    )
    conn.commit()


def mode(settings: Settings) -> str:
    if not settings.notifications_enabled:
        return "disabled"
    return "dry_run" if settings.dry_run else "live"


def _recover_stale(conn: psycopg.Connection, now: datetime) -> int:
    """A crash mid-send leaves 'sending' rows: we can't know if Telegram got them."""
    cur = conn.execute(
        """
        UPDATE alerts SET status = 'ambiguous', claimed_at = NULL,
            last_error = 'interrupted while sending'
        WHERE status = 'sending' AND claimed_at < %s
        RETURNING id
        """,
        (now - STALE_SENDING,),
    )
    ids = [r["id"] for r in cur.fetchall()]
    if ids:
        conn.execute(
            "UPDATE deliveries SET status = 'ambiguous', error = 'interrupted while sending' "
            "WHERE status = 'sending' AND alert_id = ANY(%s)",
            (ids,),
        )
    conn.commit()
    return len(ids)


def _expire(conn: psycopg.Connection, settings: Settings, now: datetime) -> int:
    cur = conn.execute(
        """
        UPDATE alerts SET status = 'cancelled', last_error = 'expired before delivery'
        WHERE status = 'pending' AND created_at < %s
        """,
        (now - timedelta(hours=settings.alert_max_age_hours),),
    )
    conn.commit()
    return cur.rowcount


def _claim(conn: psycopg.Connection, now: datetime) -> dict | None:
    row = conn.execute(
        """
        WITH next AS (
            SELECT id FROM alerts WHERE status = 'pending'
            ORDER BY array_position(%s::text[], lane), created_at, id
            LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE alerts a SET status = 'sending', claimed_at = %s, attempts = a.attempts + 1
        FROM next WHERE a.id = next.id
        RETURNING a.*
        """,
        (LANE_ORDER, now),
    ).fetchone()
    conn.commit()
    return row


def deliver(
    conn: psycopg.Connection,
    settings: Settings,
    now: datetime,
    sender: Sender = telegram.send_message,
) -> DeliverySummary:
    summary = DeliverySummary(mode=mode(settings))
    summary.recovered_ambiguous = _recover_stale(conn, now)
    summary.expired = _expire(conn, settings, now)
    if summary.mode == "disabled":
        return summary
    if is_paused(conn):
        summary.paused = True
        return summary

    if summary.mode == "dry_run":
        cur = conn.execute(
            "UPDATE alerts SET status = 'previewed' WHERE status = 'pending' "
            "RETURNING id, classification"
        )
        rows = cur.fetchall()
        conn.commit()
        for r in rows:
            log.info("alert.previewed", extra={"alert": r["id"], "kind": r["classification"]})
        summary.previewed = len(rows)
        return summary

    chat_id = settings.delivery_chat_id()
    assert chat_id, "config validation guarantees a chat ID in live mode"
    for _ in range(settings.telegram_max_per_run):
        alert = _claim(conn, now)
        if alert is None:
            break
        attempt = conn.execute(
            """
            INSERT INTO deliveries (alert_id, channel, chat_id, attempt, status)
            SELECT %s, %s, %s, COALESCE(max(attempt), 0) + 1, 'sending'
            FROM deliveries WHERE alert_id = %s AND channel = %s
            RETURNING attempt
            """,
            (
                alert["id"],
                settings.telegram_channel,
                chat_id,
                alert["id"],
                settings.telegram_channel,
            ),
        ).fetchone()["attempt"]
        conn.commit()
        extra: dict = {}
        if alert.get("preview_url"):
            extra["preview_url"] = alert["preview_url"]
        if settings.telegram_feedback_enabled:
            from tftp.feedback import keyboard

            extra["reply_markup"] = keyboard(
                alert["id"], bot_username=settings.telegram_bot_username
            )
        result = sender(settings, chat_id, alert["rendered_text"], **extra)
        _record(conn, settings, alert, attempt, result, now, summary)
        if result.status == "retry" and result.retry_after is not None:
            summary.rate_limited = True
            break
    return summary


def _record(
    conn: psycopg.Connection,
    settings: Settings,
    alert: dict,
    attempt: int,
    result: telegram.SendResult,
    now: datetime,
    summary: DeliverySummary,
) -> None:
    conn.execute(
        """
        UPDATE deliveries SET status = %s, telegram_message_id = %s, error = %s
        WHERE alert_id = %s AND channel = %s AND attempt = %s
        """,
        (
            "failed" if result.status == "retry" else result.status,
            result.message_id,
            result.error,
            alert["id"],
            settings.telegram_channel,
            attempt,
        ),
    )
    if result.status == "sent":
        conn.execute(
            "UPDATE alerts SET status = 'sent', sent_at = %s, claimed_at = NULL, "
            "channel = %s, telegram_message_id = %s, last_error = NULL, "
            "feedback_markup_at = CASE WHEN %s THEN %s END WHERE id = %s",
            (
                now,
                settings.telegram_channel,
                result.message_id,
                settings.telegram_feedback_enabled,
                now,
                alert["id"],
            ),
        )
        summary.sent += 1
    elif result.status == "ambiguous":
        conn.execute(
            "UPDATE alerts SET status = 'ambiguous', claimed_at = NULL, last_error = %s "
            "WHERE id = %s",
            (result.error, alert["id"]),
        )
        summary.ambiguous += 1
        summary.errors.append(f"alert {alert['id']}: {result.error}")
    else:
        give_up = alert["attempts"] >= settings.delivery_max_attempts
        conn.execute(
            "UPDATE alerts SET status = %s, claimed_at = NULL, last_error = %s WHERE id = %s",
            ("failed" if give_up else "pending", result.error, alert["id"]),
        )
        if give_up:
            summary.failed += 1
        else:
            summary.retry_later += 1
        summary.errors.append(f"alert {alert['id']}: {result.error}")
    conn.commit()


def retry_alert(conn: psycopg.Connection, alert_id: int) -> bool:
    """Operator confirmed an ambiguous/failed alert did not arrive: queue it again."""
    cur = conn.execute(
        "UPDATE alerts SET status = 'pending', attempts = 0, last_error = NULL, "
        "created_at = now() WHERE id = %s AND status IN ('ambiguous', 'failed')",
        (alert_id,),
    )
    conn.commit()
    return cur.rowcount == 1


# --------------------------------------------------------------------------- admin notices


def _claim_notice(conn: psycopg.Connection, key: str) -> bool:
    """True the first time a notice key is seen (so each problem is reported once)."""
    row = conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(now()::text)) "
        "ON CONFLICT (key) DO NOTHING RETURNING key",
        (f"admin_notified:{key}",),
    ).fetchone()
    return row is not None


def admin_notices(
    conn: psycopg.Connection,
    settings: Settings,
    now: datetime,
    sender: Sender = telegram.send_message,
) -> list[str]:
    """Report new operational problems to the admin chat, once each."""
    if mode(settings) == "disabled":
        return []
    today = now.date().isoformat()
    items: list[str] = []
    for row in conn.execute(
        "SELECT key FROM app_settings WHERE key LIKE 'budget_exhausted:%%' "
        "AND value = to_jsonb(%s::text)",
        (today,),
    ).fetchall():
        _, provider, period = row["key"].split(":")
        if _claim_notice(conn, f"budget:{provider}:{period}:{today}"):
            items.append(f"{provider} {period} budget reached; paid calls paused until reset")
    for row in conn.execute(
        "SELECT id, status, last_error FROM alerts WHERE status IN ('ambiguous', 'failed') "
        "ORDER BY id"
    ).fetchall():
        if _claim_notice(conn, f"alert:{row['id']}:{row['status']}"):
            items.append(
                f"alert {row['id']} {row['status']}: {row['last_error'] or 'unknown'}"
                + (
                    " (check the channel, then `tftp alerts retry`)"
                    if row["status"] == "ambiguous"
                    else ""
                )
            )
    for row in conn.execute(
        "SELECT id, key, failure_count, last_error FROM sources "
        "WHERE enabled AND in_registry AND failure_count >= 3 ORDER BY key"
    ).fetchall():
        if _claim_notice(conn, f"source:{row['id']}:{today}"):
            items.append(
                f"source {row['key']} failing ({row['failure_count']}x): "
                f"{(row['last_error'] or '')[:120]}"
            )
    for row in conn.execute(
        "SELECT key, value #>> '{}' AS reason FROM app_settings "
        "WHERE key LIKE 'settings_rejected:%%' ORDER BY key"
    ).fetchall():
        name = row["key"].split(":", 1)[1]
        if _claim_notice(conn, rejected_notice_key(name, row["reason"])):
            items.append(f"dashboard setting {name} ignored, Railway value used: {row['reason']}")
    conn.commit()
    if not items:
        return []
    text = "<b>TFTP Intelligence: admin notice</b>\n" + "\n".join(f"• {esc(i)}" for i in items)
    if mode(settings) == "live" and settings.telegram_admin_chat_id:
        result = sender(settings, settings.telegram_admin_chat_id, text)
        if result.status != "sent":
            log.warning("admin.notice_failed", extra={"error": result.error})
    else:
        log.info("admin.notice_preview", extra={"items": items})
    return items

"""Staff feedback from Telegram: vote buttons under alerts, and discussion comments.

The service runs as a short job every few minutes, so feedback is collected with
getUpdates at the start of each run, not in real time:

- Buttons: each alert carries 👍 Good lead / 👎 Not useful / 🗞️ Old news (we already had it).
  The latest tap per person wins (no toggling: a tap gets no instant confirmation,
  so repeated taps must not cancel out). Button labels show the running counts.
- Comments: when the channel has a linked discussion group, Telegram copies each
  post into the group ("automatic forward"). Replies in that copy's thread are
  stored as comments on the alert. The bot must be an admin of the group.

Only updates from the configured delivery channel and discussion group are used.
Comment text is untrusted staff input: stored, never executed or echoed.
Nothing here may fail the run; Telegram errors are logged and skipped.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg

from tftp import telegram
from tftp.config import Settings

log = logging.getLogger(__name__)

VERDICTS = {
    "good": "👍 Good lead",
    "not_useful": "👎 Not useful",
    "already_knew": "🗞️ Old news",
}
OFFSET_KEY = "telegram_update_offset"
MAX_COMMENT = 2000
BACKFILL_PER_RUN = 20

Caller = Callable[[Settings, str, dict], tuple[bool, dict]]


@dataclass
class FeedbackSummary:
    updates: int = 0
    votes: int = 0
    comments: int = 0
    buttons_added: int = 0
    errors: list[str] = field(default_factory=list)


def keyboard(alert_id: int, counts: dict[str, int] | None = None) -> dict:
    counts = counts or {}
    row = []
    for verdict, label in VERDICTS.items():
        n = counts.get(verdict, 0)
        text = f"{label.split(' ')[0]} {n}" if n else label
        row.append({"text": text, "callback_data": f"fb:{alert_id}:{verdict}"})
    return {"inline_keyboard": [row]}


def _counts(conn: psycopg.Connection, alert_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT verdict, count(*) AS n FROM alert_feedback "
        "WHERE alert_id = %s AND kind = 'vote' GROUP BY verdict",
        (alert_id,),
    ).fetchall()
    return {r["verdict"]: r["n"] for r in rows}


def _user(frm: dict) -> tuple[str, str]:
    name = frm.get("username") or " ".join(
        p for p in (frm.get("first_name"), frm.get("last_name")) if p
    )
    return str(frm.get("id")), (name or "")[:100]


def _channel_ids(settings: Settings) -> set[str]:
    return {c for c in (settings.telegram_test_channel_id, settings.telegram_prod_channel_id) if c}


def collect(
    conn: psycopg.Connection, settings: Settings, call: Caller = telegram.call
) -> FeedbackSummary:
    """Read pending Telegram updates, store feedback, refresh button counts."""
    summary = FeedbackSummary()
    if not (settings.telegram_feedback_enabled and settings.telegram_bot_token):
        return summary
    row = conn.execute("SELECT value FROM app_settings WHERE key = %s", (OFFSET_KEY,)).fetchone()
    offset = int(row["value"]) if row else 0
    ok, result = call(
        settings,
        "getUpdates",
        {"offset": offset, "timeout": 0, "allowed_updates": ["callback_query", "message"]},
    )
    if not ok:  # includes 409 when another run is polling; try again next run
        summary.errors.append("getUpdates failed")
        return summary
    updates = result.get("items") or []
    touched: set[int] = set()
    for upd in updates:
        summary.updates += 1
        try:
            if "callback_query" in upd:
                alert_id = _vote(conn, settings, upd["callback_query"], call)
                if alert_id:
                    summary.votes += 1
                    touched.add(alert_id)
            elif "message" in upd:
                summary.comments += _message(conn, settings, upd["message"])
        except Exception as exc:  # one bad update must not block the rest
            conn.rollback()
            summary.errors.append(f"update {upd.get('update_id')}: {type(exc).__name__}")
            log.warning("feedback.update_failed", extra={"error": type(exc).__name__})
    if updates:
        new_offset = max(int(u["update_id"]) for u in updates) + 1
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(%s::bigint)) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (OFFSET_KEY, new_offset),
        )
        conn.commit()
    for alert_id in touched:
        _refresh_buttons(conn, settings, alert_id, call)
    summary.buttons_added = _backfill_buttons(conn, settings, call)
    return summary


def _vote(conn: psycopg.Connection, settings: Settings, cq: dict, call: Caller) -> int | None:
    data = str(cq.get("data") or "")
    parts = data.split(":")
    msg = cq.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id"))
    if len(parts) != 3 or parts[0] != "fb" or parts[2] not in VERDICTS or not parts[1].isdigit():
        return None
    if chat_id not in _channel_ids(settings):
        return None
    alert_id = int(parts[1])
    alert = conn.execute(
        "SELECT id FROM alerts WHERE id = %s AND telegram_message_id = %s",
        (alert_id, str(msg.get("message_id"))),
    ).fetchone()
    if not alert:
        return None
    user_id, name = _user(cq.get("from") or {})
    conn.execute(
        """
        INSERT INTO alert_feedback (alert_id, kind, verdict, telegram_user_id,
                                    telegram_user_name, telegram_chat_id, telegram_message_id)
        VALUES (%s, 'vote', %s, %s, %s, %s, %s)
        ON CONFLICT (alert_id, telegram_user_id) WHERE kind = 'vote'
        DO UPDATE SET verdict = EXCLUDED.verdict, telegram_user_name = EXCLUDED.telegram_user_name,
                      updated_at = now()
        """,
        (alert_id, parts[2], user_id, name, chat_id, str(msg.get("message_id"))),
    )
    conn.commit()
    # Usually too old by the time we see it; Telegram then refuses, which is fine.
    call(settings, "answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "Recorded"})
    return alert_id


def _message(conn: psycopg.Connection, settings: Settings, msg: dict) -> int:
    group = settings.telegram_discussion_group_id
    chat_id = str((msg.get("chat") or {}).get("id"))
    if not group or chat_id != group:
        return 0
    origin = msg.get("forward_origin") or {}
    if msg.get("is_automatic_forward") and origin.get("type") == "channel":
        if str((origin.get("chat") or {}).get("id")) in _channel_ids(settings):
            conn.execute(
                "UPDATE alerts SET discussion_message_id = %s WHERE telegram_message_id = %s",
                (str(msg.get("message_id")), str(origin.get("message_id"))),
            )
            conn.commit()
        return 0
    text = msg.get("text") or msg.get("caption")
    if not text:
        return 0
    thread = msg.get("message_thread_id") or (msg.get("reply_to_message") or {}).get("message_id")
    if thread is None:
        return 0
    alert = conn.execute(
        "SELECT id FROM alerts WHERE discussion_message_id = %s", (str(thread),)
    ).fetchone()
    if not alert:
        alert = _alert_from_reply(conn, settings, msg, thread)
    if not alert:
        log.info("feedback.comment_unmatched", extra={"thread": str(thread)})
        return 0
    user_id, name = _user(msg.get("from") or {})
    conn.execute(
        """
        INSERT INTO alert_feedback (alert_id, kind, comment, telegram_user_id,
                                    telegram_user_name, telegram_chat_id, telegram_message_id)
        VALUES (%s, 'comment', %s, %s, %s, %s, %s)
        """,
        (alert["id"], text[:MAX_COMMENT], user_id, name, chat_id, str(msg.get("message_id"))),
    )
    conn.commit()
    return 1


def _alert_from_reply(
    conn: psycopg.Connection, settings: Settings, msg: dict, thread: Any
) -> dict | None:
    """Backup match: a direct reply carries the channel post it answers.

    Used when the automatic forward was missed (e.g. alerts sent before the group was
    linked). Saves the thread ID so later comments in the same thread match directly.
    """
    reply = msg.get("reply_to_message") or {}
    origin = reply.get("forward_origin") or {}
    if origin.get("type") != "channel":
        return None
    if str((origin.get("chat") or {}).get("id")) not in _channel_ids(settings):
        return None
    alert = conn.execute(
        "SELECT id FROM alerts WHERE telegram_message_id = %s ORDER BY id DESC LIMIT 1",
        (str(origin.get("message_id")),),
    ).fetchone()
    if alert:
        conn.execute(
            "UPDATE alerts SET discussion_message_id = %s "
            "WHERE id = %s AND discussion_message_id IS NULL",
            (str(thread), alert["id"]),
        )
    return alert


def _chat_for(settings: Settings, channel: str | None) -> str | None:
    if channel == "production":
        return settings.telegram_prod_channel_id
    return settings.telegram_test_channel_id


def _refresh_buttons(
    conn: psycopg.Connection, settings: Settings, alert_id: int, call: Caller
) -> None:
    alert = conn.execute(
        "SELECT id, channel, telegram_message_id FROM alerts WHERE id = %s", (alert_id,)
    ).fetchone()
    chat = _chat_for(settings, alert["channel"]) if alert else None
    if not alert or not chat or not alert["telegram_message_id"]:
        return
    call(
        settings,
        "editMessageReplyMarkup",
        {
            "chat_id": chat,
            "message_id": int(alert["telegram_message_id"]),
            "reply_markup": keyboard(alert_id, _counts(conn, alert_id)),
        },
    )


def _backfill_buttons(conn: psycopg.Connection, settings: Settings, call: Caller) -> int:
    """Add buttons to alerts sent before feedback was switched on."""
    rows = conn.execute(
        "SELECT id, channel, telegram_message_id FROM alerts "
        "WHERE status = 'sent' AND telegram_message_id IS NOT NULL "
        "AND feedback_markup_at IS NULL ORDER BY id LIMIT %s",
        (BACKFILL_PER_RUN,),
    ).fetchall()
    added = 0
    for r in rows:
        chat = _chat_for(settings, r["channel"])
        if not chat:
            continue
        ok, result = call(
            settings,
            "editMessageReplyMarkup",
            {
                "chat_id": chat,
                "message_id": int(r["telegram_message_id"]),
                "reply_markup": keyboard(r["id"], _counts(conn, r["id"])),
            },
        )
        if not ok and result.get("network_error"):
            continue  # connection problem: try again next run
        # A refused edit (message deleted, too old) is marked so it is not retried forever.
        conn.execute("UPDATE alerts SET feedback_markup_at = now() WHERE id = %s", (r["id"],))
        added += int(ok)
    conn.commit()
    return added


def recent(conn: psycopg.Connection, days: int = 7) -> list[dict[str, Any]]:
    """Feedback with its alert, newest first, for review and prompt tuning."""
    return conn.execute(
        """
        SELECT f.created_at, f.kind, f.verdict, f.comment, f.telegram_user_name,
               a.id AS alert_id, a.lane, a.score, e.public_id, e.title
        FROM alert_feedback f
        JOIN alerts a ON a.id = f.alert_id
        JOIN events e ON e.id = a.event_id
        WHERE f.updated_at > now() - make_interval(days => %s)
        ORDER BY f.updated_at DESC
        """,
        (days,),
    ).fetchall()

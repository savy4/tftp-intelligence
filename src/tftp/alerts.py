"""Turn assessed events into alerts, and render them as Telegram HTML.

One alert per event version (a database constraint), so reprocessing never
duplicates an alert, and a material change (new event version) can produce a
follow-up. Only configured lanes alert; everything else stays in the database.
Silence is preferable to stale alerts: assessments older than ALERT_MAX_AGE_HOURS
are never queued.

X posts: alerts link to the post and use our own wording. When an X item was
scored without AI, its text is not shown at all (only "Post by @handle").
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import psycopg

from tftp.config import Settings

log = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 3900  # headroom under Telegram's limit

LABELS = {
    "breaking": "🔴 BREAKING",
    "high_priority": "🟠 HIGH PRIORITY",
    "investigative": "🔵 INVESTIGATE",
    "standard": "⚪ STANDARD",
    "review": "⚪ REVIEW",
}
LANE_ORDER = ["breaking", "high_priority", "investigative", "standard", "review"]


@dataclass
class QueueSummary:
    queued: int = 0
    follow_ups: int = 0


def _candidates(conn: psycopg.Connection, lanes: list[str], since: datetime) -> list[dict]:
    """Latest assessment of each event version that has no alert yet."""
    return conn.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (a.event_id, a.event_version) a.*
            FROM assessments a
            WHERE a.created_at >= %s
            ORDER BY a.event_id, a.event_version, a.created_at DESC, a.id DESC
        )
        SELECT l.id AS assessment_id, l.event_id, l.event_version, l.lane, l.score_total,
               l.model, l.output, l.created_at AS assessed_at,
               e.public_id, e.title AS event_title, e.status AS event_status
        FROM latest l
        JOIN events e ON e.id = l.event_id AND e.version = l.event_version
        WHERE l.lane = ANY(%s)
          AND NOT EXISTS (
              SELECT 1 FROM alerts x
              WHERE x.event_id = l.event_id AND x.event_version = l.event_version
          )
        ORDER BY l.created_at, l.id
        """,
        (since, lanes),
    ).fetchall()


def _evidence(conn: psycopg.Connection, event_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT ev.url, ev.publisher, ev.published_at, ev.excerpt, si.excerpt AS post_text,
               si.source_type, si.author, si.discovered_at, si.date_status, si.title,
               s.name AS source_name, s.provenance
        FROM evidence ev
        LEFT JOIN source_items si ON si.id = ev.item_id
        LEFT JOIN sources s ON s.id = si.source_id
        WHERE ev.event_id = %s
        ORDER BY ev.id
        """,
        (event_id,),
    ).fetchall()


def _had_alert_before(conn: psycopg.Connection, event_id: int, version: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM alerts WHERE event_id = %s AND event_version < %s "
        "AND status IN ('sent', 'previewed', 'ambiguous') LIMIT 1",
        (event_id, version),
    ).fetchone()
    return row is not None


def queue_alerts(conn: psycopg.Connection, settings: Settings, now: datetime) -> QueueSummary:
    summary = QueueSummary()
    since = now - timedelta(hours=settings.alert_max_age_hours)
    for cand in _candidates(conn, settings.alert_lane_list(), since):
        evidence = _evidence(conn, cand["event_id"])
        follow_up = _had_alert_before(conn, cand["event_id"], cand["event_version"])
        text, preview_url = render_alert(cand, evidence, follow_up, settings)
        classification = ("follow_up:" if follow_up else "") + cand["lane"]
        row = conn.execute(
            """
            INSERT INTO alerts (event_id, event_version, assessment_id, classification,
                                rendered_text, lane, score, created_at, preview_url)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_id, event_version) DO NOTHING RETURNING id
            """,
            (
                cand["event_id"],
                cand["event_version"],
                cand["assessment_id"],
                classification,
                text,
                cand["lane"],
                cand["score_total"],
                now,
                preview_url,
            ),
        ).fetchone()
        if row:
            summary.queued += 1
            summary.follow_ups += int(follow_up)
    conn.commit()
    return summary


# --------------------------------------------------------------------------- rendering


def esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def _clip(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link(url: str | None, label: str) -> str:
    if not url or not url.startswith(("https://", "http://")):
        return esc(label)
    return f'<a href="{html.escape(url, quote=True)}">{esc(label)}</a>'


def _when(value: datetime | None, tz: ZoneInfo) -> str:
    if value is None:
        return "unknown"
    return value.astimezone(tz).strftime("%-d %b %H:%M %Z")


def _source_label(ev: dict) -> str:
    if str(ev.get("source_type") or "").startswith("x_"):
        return f"{ev.get('author') or 'post'} on X"
    return ev.get("publisher") or ev.get("source_name") or "source"


def render(cand: dict, evidence: list[dict], follow_up: bool, settings: Settings) -> str:
    """Telegram HTML for one alert. All dynamic text is escaped."""
    return render_alert(cand, evidence, follow_up, settings)[0]


def render_alert(
    cand: dict, evidence: list[dict], follow_up: bool, settings: Settings
) -> tuple[str, str | None]:
    """Telegram HTML plus an optional URL for Telegram's link preview."""
    tz = ZoneInfo(settings.alert_timezone)
    out = cand["output"] if isinstance(cand["output"], dict) else json.loads(cand["output"])
    ai = cand["model"] is not None
    primary = evidence[0] if evidence else {}
    is_x = str(primary.get("source_type") or "").startswith("x_")

    label = LABELS.get(cand["lane"], cand["lane"].upper())
    if follow_up:
        label = "🔁 FOLLOW-UP · " + label
    lines = [f"<b>{esc(label)}</b> · {cand['score_total']}/100"]

    if ai:
        headline = out.get("headline") or cand["event_title"]
    elif is_x:
        headline = f"Post by {primary.get('author') or 'an account'} on X"
    else:
        headline = cand["event_title"]
    lines.append(f"<b>{esc(_clip(headline, 200))}</b>")

    status = primary.get("date_status") or "unknown"
    lines.append(
        f"Published: {esc(_when(primary.get('published_at'), tz))} ({esc(status)})"
        f" · Found: {esc(_when(primary.get('discovered_at'), tz))}"
    )

    sections: list[tuple[str, str]] = []  # (name, html); later ones are dropped first
    preview_url: str | None = None
    post_text = primary.get("post_text") or primary.get("excerpt")
    if is_x and settings.x_post_text_in_alerts and post_text:
        # Matt's decision (10 Dec 2026): show the post itself in the private channel.
        # Short posts are quoted in full; long ones (articles) use Telegram's link preview.
        if len(post_text) <= settings.x_post_text_max_chars:
            sections.append(("post", f"<blockquote>{esc(post_text)}</blockquote>"))
        else:
            preview_url = primary.get("url")
    if ai:
        if out.get("factual_summary"):
            sections.append(("summary", esc(_clip(out["factual_summary"], 700))))
        if out.get("what_changed"):
            sections.append(("new", f"<b>What's new:</b> {esc(_clip(out['what_changed'], 350))}"))
        if out.get("why_it_matters"):
            sections.append(
                ("why", f"<b>Why it matters:</b> {esc(_clip(out['why_it_matters'], 350))}")
            )
    elif not is_x and primary.get("excerpt"):
        sections.append(("summary", esc(_clip(primary["excerpt"], 400))))

    sections.append(("source", "Source: " + _link(primary.get("url"), _source_label(primary))))
    others = [ev for ev in evidence[1:4] if ev.get("url")]
    if others:
        links = ", ".join(_link(ev["url"], _source_label(ev)) for ev in others)
        sections.append(("also", f"Also: {links}"))
    if ai and out.get("reporting_angle"):
        sections.append(("angle", f"<b>Angle:</b> {esc(_clip(out['reporting_angle'], 300))}"))
    limits = list(out.get("limitations") or [])
    if out.get("claim_type") == "allegation":
        limits.insert(0, "Claims are allegations, not verified facts")
    if not ai:
        limits.append("Scored by keyword rules, not AI review")
    if limits:
        sections.append(("limits", "<b>Limits:</b> " + esc(_clip("; ".join(limits[:3]), 300))))

    footer = f"Event {esc(cand['public_id'])}" + (" · AI-assessed" if ai else "")
    drop_order = ["also", "angle", "limits", "why", "new"]
    while True:
        text = "\n".join([*lines, "", *[h for _, h in sections], "", footer])
        if len(text) <= SAFE_LIMIT or not drop_order:
            break
        victim = drop_order.pop(0)
        sections = [(n, h) for n, h in sections if n != victim]
    return text[:TELEGRAM_LIMIT], preview_url

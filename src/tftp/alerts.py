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
import re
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
    "breaking": ("🔴", "BREAKING"),
    "high_priority": ("🟠", "HIGH PRIORITY"),
    "investigative": ("🔵", "INVESTIGATE"),
    "standard": ("⚪", "STANDARD"),
    "review": ("⚪", "REVIEW"),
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
               e.public_id, e.title AS event_title, e.status AS event_status,
               e.jurisdiction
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
        cand = dict(cand)
        cand["atlas_note"] = _atlas_note(conn, cand)
        text, preview_url = render_alert(cand, evidence, follow_up, settings, now=now)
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


def _atlas_note(conn: psycopg.Connection, cand: dict) -> str | None:
    from tftp import atlas

    out = cand["output"] if isinstance(cand["output"], dict) else json.loads(cand["output"])
    jurisdiction = cand.get("jurisdiction") or out.get("jurisdiction")
    text = " ".join(
        str(x or "")
        for x in (cand.get("event_title"), out.get("headline"), out.get("factual_summary"))
    )
    try:
        return atlas.note(conn, jurisdiction, text)
    except Exception:  # reference data must never block an alert
        conn.rollback()
        return None


# --------------------------------------------------------------------------- rendering


def esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


# Evidence references such as "(E1)" or "[E1, E2]" in model text are for validation only.
_EVIDENCE_REF = re.compile(r"\s*[\(\[]\s*E\d+(?:\s*[,;/]\s*E\d+)*\s*[\)\]]")


def _clean(text: str | None) -> str:
    return _EVIDENCE_REF.sub("", text or "")


def _clip(text: str | None, limit: int) -> str:
    text = " ".join(_clean(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _link(url: str | None, label: str) -> str:
    if not url or not url.startswith(("https://", "http://")):
        return esc(label)
    return f'<a href="{html.escape(url, quote=True)}">{esc(label)}</a>'


def _when(value: datetime | None, tz: ZoneInfo, with_date: bool = True) -> str:
    if value is None:
        return "unknown"
    local = value.astimezone(tz)
    clock = local.strftime("%-I:%M %p %Z")
    return f"{local.strftime('%a %-d %b')} · {clock}" if with_date else clock


def _sentences(text: str | None, limit: int, max_sentences: int = 2) -> str:
    """First sentences that fit in limit; falls back to a hard clip."""
    flat = " ".join(_clean(text).split())
    parts = re.split(r"(?<=[.!?])\s+", flat)
    out = ""
    for part in parts[:max_sentences]:
        candidate = f"{out} {part}".strip()
        if len(candidate) > limit:
            break
        out = candidate
    return out or _clip(flat, limit)


def _join_caveats(items: list[str]) -> str:
    parts = [_clean(str(i)).strip().rstrip(".;").strip() for i in items]
    return "; ".join(p for p in parts if p) + "."


def _source_label(ev: dict) -> str:
    if str(ev.get("source_type") or "").startswith("x_"):
        return f"{ev.get('author') or 'post'} on X"
    return ev.get("publisher") or ev.get("source_name") or "source"


def render(cand: dict, evidence: list[dict], follow_up: bool, settings: Settings) -> str:
    """Telegram HTML for one alert. All dynamic text is escaped."""
    return render_alert(cand, evidence, follow_up, settings)[0]


LATE_AFTER = timedelta(hours=1)


def _age(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{int(delta.total_seconds() // 60)} min" if hours < 1 else f"{hours:.0f} h"


def render_alert(
    cand: dict,
    evidence: list[dict],
    follow_up: bool,
    settings: Settings,
    now: datetime | None = None,
) -> tuple[str, str | None]:
    """Telegram HTML plus an optional URL for Telegram's link preview.

    Layout (scan order): lane and score, headline, when and who, the post itself,
    the summary, labelled notes, caveats, links, then a small footer.
    """
    tz = ZoneInfo(settings.alert_timezone)
    out = cand["output"] if isinstance(cand["output"], dict) else json.loads(cand["output"])
    ai = cand["model"] is not None
    primary = evidence[0] if evidence else {}
    is_x = str(primary.get("source_type") or "").startswith("x_")

    icon, name = LABELS.get(cand["lane"], ("⚪", cand["lane"].upper()))
    badge = f"{icon} <b>{esc(name)}</b>"
    if follow_up:
        badge = f"🔁 <b>FOLLOW-UP</b> · {badge}"

    if ai:
        headline = out.get("headline") or cand["event_title"]
    elif is_x:
        headline = f"Post by {primary.get('author') or 'an account'} on X"
    else:
        headline = cand["event_title"]

    status = primary.get("date_status") or "unknown"
    when = esc(_when(primary.get("published_at"), tz))
    if status != "verified":
        when += f" <i>(date {esc(status)})</i>"
    # Flag alerts that reach the channel well after the post was published or found
    # (rechecks, backlog, slow sources), so nobody mistakes them for breaking news.
    late = ""
    if now is not None:
        published, found = primary.get("published_at"), primary.get("discovered_at")
        if published and now - published > timedelta(hours=6):
            late = f"⏳ <b>Late:</b> posted {_age(now - published)} ago"
        elif found and now - found > LATE_AFTER:
            late = f"⏳ <b>Late:</b> found {_age(now - found)} ago"
    header = [
        f"{badge} · {cand['score_total']}/100" + (f"\n{late}" if late else ""),
        f"<b>{esc(_clip(headline, 200))}</b>",
        f"🕒 {when} · {esc(_source_label(primary))}",
    ]

    # Each block is a list of (name, html) lines; blocks are separated by a blank line.
    # Names in drop_order are removed first when the message is too long.
    post: list[tuple[str, str]] = []
    preview_url: str | None = None
    post_text = primary.get("post_text") or primary.get("excerpt")
    if is_x and settings.x_post_text_in_alerts and post_text:
        # Matt's decision (10 Dec 2026): show the post itself in the private channel.
        # Short posts are quoted in full; long ones (articles) use Telegram's link preview.
        # Keep this a plain <blockquote>: the X retention purge removes exactly that tag.
        if len(post_text) <= settings.x_post_text_max_chars:
            post.append(("post", f"<blockquote>{esc(post_text)}</blockquote>"))
        else:
            preview_url = primary.get("url")

    summary: list[tuple[str, str]] = []
    notes: list[tuple[str, str]] = []
    if ai:
        if out.get("factual_summary"):
            # The quoted post already says most of it, so keep the summary short.
            limit = 280 if post else 600
            summary.append(("summary", esc(_sentences(out["factual_summary"], limit))))
        if out.get("what_changed"):
            notes.append(
                ("new", f"🆕 <b>What's new:</b> {esc(_sentences(out['what_changed'], 260))}")
            )
        if out.get("why_it_matters"):
            notes.append(
                ("why", f"❗ <b>Why it matters:</b> {esc(_sentences(out['why_it_matters'], 260))}")
            )
        if out.get("reporting_angle"):
            notes.append(
                ("angle", f"🎯 <b>Angle:</b> {esc(_sentences(out['reporting_angle'], 260))}")
            )
    elif not is_x and primary.get("excerpt"):
        summary.append(("summary", esc(_clip(primary["excerpt"], 400))))

    chatter = [str(h) for h in out.get("cross_feed_x") or []][:3]
    if chatter:
        notes.append(("xchatter", "📣 On X this week: " + esc(", ".join(chatter))))
    if cand.get("atlas_note"):
        notes.append(("atlas", esc(cand["atlas_note"])))

    caveats: list[tuple[str, str]] = []
    limits = list(out.get("limitations") or [])
    if out.get("claim_type") == "allegation":
        limits.insert(0, "Claims are allegations, not verified facts")
    if not ai:
        limits.insert(0, "Scored by keyword rules, not AI review")
    if limits:
        caveats.append(("limits", "⚠️ <i>" + esc(_clip(_join_caveats(limits[:1]), 220)) + "</i>"))

    links: list[tuple[str, str]] = [
        ("source", "🔗 " + _link(primary.get("url"), f"Open source: {_source_label(primary)}"))
    ]
    others = [ev for ev in evidence[1:4] if ev.get("url")]
    if others:
        also = ", ".join(_link(ev["url"], _source_label(ev)) for ev in others)
        links.append(("also", f"📎 Also: {also}"))

    found = esc(_when(primary.get("discovered_at"), tz, with_date=False))
    footer = f"<code>{esc(cand['public_id'])}</code> · found {found}"
    footer += " · AI-assessed" if ai else " · keyword match"

    blocks = [post, summary, notes, caveats, links]
    drop_order = ["also", "xchatter", "atlas", "angle", "limits", "why", "new"]
    while True:
        parts = ["\n".join(header)]
        parts += ["\n".join(h for _, h in b) for b in blocks if b]
        parts.append(footer)
        text = "\n\n".join(parts)
        if len(text) <= SAFE_LIMIT or not drop_order:
            break
        victim = drop_order.pop(0)
        blocks = [[(n, h) for n, h in b if n != victim] for b in blocks]
    return text[:TELEGRAM_LIMIT], preview_url

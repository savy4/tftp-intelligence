"""Read-only queries behind the dashboard pages. Secrets are never selected or returned."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, get_args, get_origin

import psycopg

from tftp import budget, overrides
from tftp.config import Settings
from tftp.health import PROVIDERS, build_report
from tftp.outbox import is_paused, mode

GROUPS = {
    "spend": "Spend",
    "ai": "AI",
    "x": "X",
    "delivery": "Delivery",
    "scoring": "Priority and scoring",
    "sources": "Sources",
}


def base(conn: psycopg.Connection, own: Settings) -> Settings:
    """The feed's Railway settings, as the cron last saw them (see overrides.snapshot)."""
    return overrides.cron_base(conn, own)


def effective(conn: psycopg.Connection, own: Settings) -> overrides.Effective:
    return overrides.resolve(base(conn, own), overrides.load(conn))


def overview(conn: psycopg.Connection, settings: Settings, now: datetime) -> dict[str, Any]:
    last = conn.execute(
        "SELECT value, updated_at FROM app_settings WHERE key = 'last_run'"
    ).fetchone()
    spend = []
    for provider in PROVIDERS:
        today, month = budget.spent(conn, provider)
        caps = budget.caps_for(provider, settings)
        spend.append(
            {
                "provider": {"x": "X", "anthropic": "Claude"}[provider],
                "today": today,
                "daily": caps.daily,
                "month": month,
                "monthly": caps.monthly,
                "daily_pct": _pct(today, caps.daily),
                "monthly_pct": _pct(month, caps.monthly),
            }
        )
    report = build_report(conn, settings, now)
    counts = conn.execute(
        """
        SELECT count(*) FILTER (WHERE enabled) AS enabled,
               count(*) FILTER (WHERE enabled AND failure_count > 0) AS failing,
               count(*) AS total
        FROM sources WHERE in_registry
        """
    ).fetchone()
    sent = conn.execute(
        """
        SELECT count(*) FILTER (WHERE sent_at > %s - interval '24 hours') AS day,
               count(*) FILTER (WHERE sent_at > %s - interval '7 days') AS week
        FROM alerts WHERE status = 'sent'
        """,
        (now, now),
    ).fetchone()
    return {
        "last_run": last["value"] if last else None,
        "mode": mode(settings),
        "channel": settings.telegram_channel,
        "paused": is_paused(conn),
        "feed_paused_until": settings.paused_until(now),
        "spend": spend,
        "sources": dict(counts) if counts else {"enabled": 0, "failing": 0, "total": 0},
        "sent": dict(sent) if sent else {"day": 0, "week": 0},
        "recent": alerts(conn, limit=6),
        "problems": report.problems,
        "paid": {
            "X": settings.x_api_enabled,
            "X keyword search": settings.x_keyword_search_enabled,
            "Claude": settings.ai_analysis_enabled,
            "Claude web search": settings.paid_search_enabled,
            "X text to Claude": settings.x_content_to_ai_enabled,
        },
        "models": {
            "Screening": settings.anthropic_screen_model,
            "Write-ups": settings.anthropic_analysis_model,
        },
    }


def _pct(spent: Any, cap: Any) -> int:
    return 0 if not cap else min(100, int(spent * 100 / cap))


def sources(conn: psycopg.Connection) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT s.key, s.source_type, s.name, s.handle, s.url, s.enabled, s.interval_min,
               s.priority, s.group_name, s.last_success_at, s.failure_count, s.last_error,
               (SELECT count(*) FROM source_items i
                 WHERE i.source_id = s.id AND i.discovered_at > now() - interval '24 hours')
                 AS items_24h,
               (SELECT count(DISTINCT a.id) FROM alerts a
                  JOIN event_items ei ON ei.event_id = a.event_id
                  JOIN source_items i ON i.id = ei.item_id
                 WHERE i.source_id = s.id AND a.created_at > now() - interval '7 days'
                   AND a.status = 'sent') AS alerts_7d
        FROM sources s
        WHERE s.in_registry
        ORDER BY s.enabled DESC, s.source_type, s.key
        """
    ).fetchall()


def input_spec(name: str, base: Settings, current: Any) -> dict[str, Any]:
    """How the Settings page edits a value: on/off, a fixed list, or a text box."""
    annotation = Settings.model_fields[name].annotation
    if annotation is bool:
        return {"kind": "bool"}
    if get_origin(annotation) is Literal:
        return {"kind": "choice", "options": [str(a) for a in get_args(annotation)]}
    if name in ("anthropic_screen_model", "anthropic_analysis_model"):
        options = list(dict.fromkeys([*base.model_choice_list(), current, getattr(base, name)]))
        return {"kind": "choice", "options": [o for o in options if o]}
    return {"kind": "text"}


def can_edit(user: dict[str, Any], key: str) -> bool:
    t = overrides.TUNABLE.get(key)
    return t is not None and (user["role"] == "admin" or t.role == "editor")


def settings_groups(base: Settings, eff: overrides.Effective) -> list[dict[str, Any]]:
    rows = overrides.describe(base, eff)
    for r in rows:
        r["input"] = input_spec(r["key"], base, r["value"])
    return [
        {"key": g, "title": title, "rows": [r for r in rows if r["group"] == g]}
        for g, title in GROUPS.items()
    ]


@dataclass(frozen=True)
class Credential:
    name: str
    variables: tuple[str, ...]
    used_for: str
    source_type: str | None = None  # last success comes from this source type
    provider: str | None = None  # ... or from provider_usage


CREDENTIALS = (
    Credential("X API", ("x_api_bearer_token",), "Account timelines and searches", provider="x"),
    Credential("Claude", ("anthropic_api_key",), "Screening and write-ups", provider="anthropic"),
    Credential(
        "MuckRock",
        ("muckrock_username", "muckrock_password"),
        "Records requests",
        source_type="muckrock_api",
    ),
    Credential("SAM.gov", ("sam_gov_api_key",), "Federal solicitations", source_type="sam_gov_api"),
    Credential("SEC EDGAR", ("sec_edgar_user_agent",), "Palantir filings", source_type="sec_edgar"),
    Credential(
        "Congress.gov",
        ("congress_gov_api_key",),
        "Bills (not in use yet)",
        source_type="congress_gov_api",
    ),
    Credential("Telegram bot", ("telegram_bot_token",), "Alerts, reports, feedback"),
    Credential(
        "Telegram login",
        ("telegram_login_client_id", "telegram_login_client_secret"),
        "Dashboard sign-in",
    ),
    Credential("Dashboard sessions", ("dashboard_session_secret",), "Dashboard sign-in"),
)


def credentials(conn: psycopg.Connection, settings: Settings) -> list[dict[str, Any]]:
    """Set or missing, and when each was last used successfully. Never the values."""
    out = []
    for c in CREDENTIALS:
        is_set = all(bool(getattr(settings, v)) for v in c.variables)
        last_ok = last_error = None
        if c.provider:
            row = conn.execute(
                "SELECT max(created_at) AS at FROM provider_usage "
                "WHERE provider = %s AND status = 'final'",
                (c.provider,),
            ).fetchone()
            last_ok = row["at"]
        elif c.source_type:
            row = conn.execute(
                "SELECT max(last_success_at) AS at, "
                "max(last_error) FILTER (WHERE failure_count > 0) AS err "
                "FROM sources WHERE source_type = %s AND enabled AND in_registry",
                (c.source_type,),
            ).fetchone()
            last_ok, last_error = row["at"], row["err"]
        elif c.name == "Telegram bot":
            row = conn.execute(
                "SELECT max(attempted_at) AS at FROM deliveries WHERE status = 'sent'"
            ).fetchone()
            last_ok = row["at"]
        out.append(
            {
                "name": c.name,
                "variables": [v.upper() for v in c.variables],
                "used_for": c.used_for,
                "set": is_set,
                "last_ok": last_ok,
                "last_error": (last_error or "")[:160] or None,
            }
        )
    return out


def alerts(conn: psycopg.Connection, limit: int = 50) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT a.id, a.created_at, a.sent_at, a.status, a.lane, a.score, a.channel,
               e.public_id, e.title,
               count(f.id) FILTER (WHERE f.verdict = 'good') AS good,
               count(f.id) FILTER (WHERE f.verdict = 'not_useful') AS not_useful,
               count(f.id) FILTER (WHERE f.verdict = 'already_knew') AS already_knew,
               count(f.id) FILTER (WHERE f.kind = 'comment') AS comments
        FROM alerts a
        JOIN events e ON e.id = a.event_id
        LEFT JOIN alert_feedback f ON f.alert_id = a.id
        GROUP BY a.id, e.public_id, e.title
        ORDER BY a.created_at DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()


def changes(conn: psycopg.Connection, limit: int = 100) -> list[dict[str, Any]]:
    return conn.execute(
        """
        (SELECT changed_at AS at, changed_by AS actor, 'setting' AS kind, key AS what,
                old_value, new_value, note AS detail, id
           FROM settings_history)
        UNION ALL
        (SELECT at, actor, 'people' AS kind, action AS what, NULL, NULL, detail::text, NULL
           FROM dashboard_audit WHERE action NOT IN ('sign_in'))
        ORDER BY at DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()


def people(conn: psycopg.Connection) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT id, telegram_user_id, telegram_username, display_name, role, active, "
        "added_by, created_at, last_login_at FROM dashboard_users "
        "ORDER BY active DESC, role, lower(coalesce(telegram_username, display_name, ''))"
    ).fetchall()


SCORE_PARTS = (
    ("relevance", "Relevance", 25),
    ("freshness", "Freshness", 20),
    ("novelty", "Novelty", 20),
    ("evidence", "Evidence", 20),
    ("impact", "Impact", 10),
    ("opportunity", "Opportunity", 5),
)


def alert_cards(
    conn: psycopg.Connection, settings: Settings, limit: int = 50
) -> list[dict[str, Any]]:
    """Alerts with everything the Telegram message had, as fields for a web card."""
    from tftp.alerts import _clean

    rows = conn.execute(
        """
        SELECT a.id, a.created_at, a.sent_at, a.status, a.lane, a.score, a.classification,
               e.id AS event_id, e.public_id, e.title, e.jurisdiction,
               s.model, s.output, s.score_relevance, s.score_freshness, s.score_novelty,
               s.score_evidence, s.score_impact, s.score_opportunity,
               count(f.id) FILTER (WHERE f.verdict = 'good') AS good,
               count(f.id) FILTER (WHERE f.verdict = 'not_useful') AS not_useful,
               count(f.id) FILTER (WHERE f.verdict = 'already_knew') AS already_knew,
               coalesce(array_agg(f.comment ORDER BY f.created_at)
                        FILTER (WHERE f.kind = 'comment'), '{}') AS comments
        FROM alerts a
        JOIN events e ON e.id = a.event_id
        LEFT JOIN assessments s ON s.id = a.assessment_id
        LEFT JOIN alert_feedback f ON f.alert_id = a.id
        GROUP BY a.id, e.id, s.id
        ORDER BY a.created_at DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
    events = list({r["event_id"] for r in rows})
    evidence: dict[int, list[dict[str, Any]]] = {}
    if events:
        for ev in conn.execute(
            """
            SELECT ev.event_id, ev.url, ev.publisher, ev.published_at, ev.title,
                   si.excerpt AS post_text, si.source_type, si.author, s.name AS source_name
            FROM evidence ev
            LEFT JOIN source_items si ON si.id = ev.item_id
            LEFT JOIN sources s ON s.id = si.source_id
            WHERE ev.event_id = ANY(%s)
            ORDER BY ev.id
            """,
            (events,),
        ):
            evidence.setdefault(ev["event_id"], []).append(ev)

    cards = []
    for r in rows:
        out = r["output"] if isinstance(r["output"], dict) else {}
        evs = []
        for ev in evidence.get(r["event_id"], []):
            is_x = str(ev["source_type"] or "").startswith("x_")
            url = ev["url"] if str(ev["url"] or "").startswith(("https://", "http://")) else None
            evs.append(
                {
                    "url": url,
                    "is_x": is_x,
                    "label": (f"{ev['author'] or 'Post'} on X" if is_x else None)
                    or ev["publisher"]
                    or ev["source_name"]
                    or "Source",
                    "title": ev["title"],
                    "published_at": ev["published_at"],
                }
            )
        primary = (evidence.get(r["event_id"]) or [{}])[0]
        primary_is_x = str(primary.get("source_type") or "").startswith("x_")
        post = None
        # Same rule as the Telegram alert (Matt, 10 Dec 2026): X post text only when allowed.
        if primary_is_x and settings.x_post_text_in_alerts and primary.get("post_text"):
            post = primary["post_text"]
        limits = [_clean(str(x)).strip() for x in out.get("limitations") or []]
        if out.get("claim_type") == "allegation":
            limits.insert(0, "Claims are allegations, not verified facts")
        if r["model"] is None and r["output"] is not None:
            limits.insert(0, "Scored by keyword rules, not AI review")
        parts = [
            {
                "label": label,
                "value": r[f"score_{key}"],
                "max": top,
                "pct": int(100 * (r[f"score_{key}"] or 0) / top),
            }
            for key, label, top in SCORE_PARTS
            if r[f"score_{key}"] is not None
        ]
        cards.append(
            {
                **{
                    k: r[k]
                    for k in (
                        "id",
                        "created_at",
                        "sent_at",
                        "status",
                        "lane",
                        "score",
                        "public_id",
                        "jurisdiction",
                        "good",
                        "not_useful",
                        "already_knew",
                        "comments",
                        "model",
                    )
                },
                "follow_up": str(r["classification"] or "").startswith("follow_up:"),
                "headline": _clean(out.get("headline") or r["title"]),
                "summary": _clean(out.get("factual_summary") or ""),
                "notes": [
                    (label, _clean(out[key]))
                    for key, label in (
                        ("what_changed", "What's new"),
                        ("why_it_matters", "Why it matters"),
                        ("reporting_angle", "Reporting angle"),
                    )
                    if out.get(key)
                ],
                "chatter": [str(h) for h in out.get("cross_feed_x") or []][:5],
                "limits": [x for x in limits if x],
                "post": post,
                "primary": evs[0] if evs else None,
                "evidence": evs,
                "parts": parts,
            }
        )
    return cards

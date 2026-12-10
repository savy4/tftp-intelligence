"""Run bookkeeping and the daily admin health report."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

from tftp import budget, telegram
from tftp.alerts import esc
from tftp.config import Settings
from tftp.outbox import Sender, mode

PROVIDERS = ("x", "anthropic")


def record_run(conn: psycopg.Connection, now: datetime, summary: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES ('last_run', %s::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        (json.dumps({"at": now.isoformat(), **summary}, default=str),),
    )
    conn.commit()


@dataclass
class Report:
    text: str
    problems: list[str]


def build_report(conn: psycopg.Connection, settings: Settings, now: datetime) -> Report:
    day_ago = now - timedelta(hours=24)
    problems: list[str] = []

    last = conn.execute("SELECT value FROM app_settings WHERE key = 'last_run'").fetchone()
    last_at = None
    if last:
        last_at = datetime.fromisoformat(last["value"]["at"])
        if now - last_at > timedelta(minutes=30):
            problems.append(f"no scheduled run since {last_at:%Y-%m-%d %H:%M} UTC")
    else:
        problems.append("no scheduled run recorded yet")

    src = conn.execute(
        """
        SELECT count(*) FILTER (WHERE enabled) AS enabled,
               count(*) FILTER (WHERE enabled AND failure_count > 0) AS failing,
               count(*) FILTER (
                   WHERE enabled AND (last_success_at IS NULL
                       OR last_success_at < %s - make_interval(mins => 3 * interval_min))
               ) AS stale
        FROM sources WHERE in_registry
        """,
        (now,),
    ).fetchone()
    failing = conn.execute(
        "SELECT key, failure_count, last_error FROM sources WHERE in_registry AND enabled "
        "AND failure_count > 0 ORDER BY failure_count DESC, key LIMIT 5"
    ).fetchall()
    for f in failing:
        problems.append(f"{f['key']} failing {f['failure_count']}x: {(f['last_error'] or '')[:80]}")

    items = conn.execute(
        """
        SELECT count(*) AS discovered,
               count(*) FILTER (WHERE status = 'screened_out') AS screened_out,
               count(*) FILTER (WHERE status = 'duplicate') AS duplicate,
               count(*) FILTER (WHERE status = 'assessed') AS assessed,
               count(*) FILTER (WHERE status IN ('new', 'processing')) AS waiting
        FROM source_items WHERE discovered_at >= %s
        """,
        (day_ago,),
    ).fetchone()
    lanes = conn.execute(
        "SELECT lane, count(*) AS n FROM assessments WHERE created_at >= %s "
        "GROUP BY lane ORDER BY lane",
        (day_ago,),
    ).fetchall()
    alert_rows = conn.execute(
        "SELECT status, count(*) AS n FROM alerts WHERE created_at >= %s "
        "GROUP BY status ORDER BY status",
        (day_ago,),
    ).fetchall()
    pending = conn.execute(
        "SELECT count(*) AS n FROM alerts WHERE status IN ('pending', 'ambiguous')"
    ).fetchone()["n"]

    spend_lines = []
    for provider in PROVIDERS:
        today, month = budget.spent(conn, provider)
        caps = budget.caps_for(provider, settings)
        spend_lines.append(
            f"{provider}: ${today:.2f} today / ${caps.daily:.2f}, "
            f"${month:.2f} this month / ${caps.monthly:.2f}"
        )

    def fmt(rows: list[dict], key: str) -> str:
        return ", ".join(f"{r[key]} {r['n']}" for r in rows) or "none"

    switches = [
        name
        for name, on in (
            ("X", settings.x_api_enabled),
            ("X search", settings.x_keyword_search_enabled),
            ("Claude", settings.ai_analysis_enabled),
            ("web search", settings.paid_search_enabled),
            ("X text to Claude", settings.x_content_to_ai_enabled),
        )
        if on
    ]
    lines = [
        "<b>TFTP Intelligence: daily health report</b>",
        f"Last run: {last_at:%Y-%m-%d %H:%M} UTC" if last_at else "Last run: none",
        f"Delivery: {mode(settings)} ({settings.telegram_channel} channel)",
        "Paid features on: " + (", ".join(switches) if switches else "none"),
        f"Sources: {src['enabled']} enabled, {src['failing']} failing, {src['stale']} stale",
        f"Last 24 h: {items['discovered']} items found, {items['assessed']} assessed, "
        f"{items['screened_out']} screened out, {items['duplicate']} duplicates, "
        f"{items['waiting']} waiting",
        f"Lanes: {fmt(lanes, 'lane')}",
        f"Alerts: {fmt(alert_rows, 'status')}; {pending} pending or ambiguous",
        "Spend: " + "; ".join(spend_lines),
    ]
    if problems:
        lines.append("<b>Problems:</b>")
        lines.extend(f"• {p}" for p in problems)
    else:
        lines.append("No problems found.")
    text = "\n".join(esc(line) if not line.startswith("<b>") else line for line in lines)
    return Report(text, problems)


def maybe_send_daily_report(
    conn: psycopg.Connection,
    settings: Settings,
    now: datetime,
    sender: Sender = telegram.send_message,
) -> bool:
    """Send the report once per UTC day, at or after HEALTH_REPORT_HOUR_UTC."""
    if mode(settings) == "disabled" or now.hour < settings.health_report_hour_utc:
        return False
    key = f"health_report:{now.date().isoformat()}"
    claimed = conn.execute(
        "INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(now()::text)) "
        "ON CONFLICT (key) DO NOTHING RETURNING key",
        (key,),
    ).fetchone()
    conn.commit()
    if not claimed:
        return False
    report = build_report(conn, settings, now)
    if mode(settings) == "live" and settings.telegram_admin_chat_id:
        result = sender(settings, settings.telegram_admin_chat_id, report.text)
        return result.status == "sent"
    return True  # dry run: built and logged by the caller

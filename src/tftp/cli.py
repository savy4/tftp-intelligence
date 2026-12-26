"""Command-line interface: `tftp --help`."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated

import psycopg
import typer
from pydantic import ValidationError

from tftp import db, registry
from tftp import migrate as migrations
from tftp.config import PAUSED_INDEFINITELY, Settings
from tftp.logs import configure_logging

app = typer.Typer(
    no_args_is_help=True,
    help="TFTP Intelligence Engine",
    pretty_exceptions_show_locals=False,  # never print locals (may hold secrets)
)
config_app = typer.Typer(no_args_is_help=True, help="Configuration")
sources_app = typer.Typer(no_args_is_help=True, help="Source registry")
x_app = typer.Typer(no_args_is_help=True, help="X API utilities (paid)")
alerts_app = typer.Typer(no_args_is_help=True, help="Alert outbox and Telegram delivery")
telegram_app = typer.Typer(no_args_is_help=True, help="Telegram utilities")
app.add_typer(config_app, name="config")
app.add_typer(sources_app, name="sources")
app.add_typer(x_app, name="x")
app.add_typer(alerts_app, name="alerts")
app.add_typer(telegram_app, name="telegram")
settings_app = typer.Typer(
    no_args_is_help=True, help="Dashboard settings (applied on top of the environment)"
)
app.add_typer(settings_app, name="settings")

RegistryPath = Annotated[Path, typer.Option("--file", help="Registry YAML")]


def _settings() -> Settings:
    try:
        settings = Settings()
    except ValidationError as exc:
        typer.secho(f"Invalid configuration:\n{exc}", fg="red", err=True)
        raise typer.Exit(2) from exc
    configure_logging(settings.log_level, settings.secret_values())
    return settings


def _effective(conn: psycopg.Connection, settings: Settings, save_env: bool = False) -> Settings:
    """Environment settings with the dashboard's values applied on top."""
    from tftp import overrides

    try:
        eff = overrides.apply(conn, settings, save_env=save_env)
    except psycopg.errors.UndefinedTable:
        conn.rollback()  # migration 010 not applied yet
        return settings
    configure_logging(eff.settings.log_level, eff.settings.secret_values())
    return eff.settings


@config_app.command("validate")
def config_validate(
    file: RegistryPath = registry.DEFAULT_PATH,
) -> None:
    """Validate environment settings and the source registry."""
    settings = _settings()
    typer.echo("Settings: OK")
    for w in settings.warnings():
        typer.secho(f"  warning: {w}", fg="yellow")
    switches = {
        "DRY_RUN": settings.dry_run,
        "NOTIFICATIONS_ENABLED": settings.notifications_enabled,
        "X_API_ENABLED": settings.x_api_enabled,
        "X_KEYWORD_SEARCH_ENABLED": settings.x_keyword_search_enabled,
        "PAID_SEARCH_ENABLED": settings.paid_search_enabled,
        "AI_ANALYSIS_ENABLED": settings.ai_analysis_enabled,
        "X_CONTENT_TO_AI_ENABLED": settings.x_content_to_ai_enabled,
    }
    for name, value in switches.items():
        typer.echo(f"  {name}={str(value).lower()}")
    try:
        reg = registry.load_registry(file)
    except (ValidationError, OSError) as exc:
        typer.secho(f"Registry invalid:\n{exc}", fg="red", err=True)
        raise typer.Exit(2) from exc
    enabled = sum(s.enabled for s in reg.all_sources())
    typer.echo(
        f"Registry: OK ({len(reg.x_accounts)} X accounts, {len(reg.x_searches)} X searches, "
        f"{len(reg.direct_sources)} direct sources; {enabled} enabled)"
    )


@app.command("migrate")
def migrate_cmd(
    status: Annotated[bool, typer.Option("--status", help="Only list pending")] = False,
) -> None:
    """Apply pending SQL migrations."""
    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        if status:
            pend = migrations.pending(conn)
            typer.echo("Pending: " + (", ".join(pend) if pend else "none"))
            return
        applied = migrations.migrate(conn)
    typer.echo("Applied: " + (", ".join(applied) if applied else "nothing (up to date)"))


items_app = typer.Typer(help="Collected items.", no_args_is_help=True)
app.add_typer(items_app, name="items")


@items_app.command("rescreen")
def items_rescreen(
    hours: Annotated[int, typer.Option(help="Items discovered in the last N hours")] = 24,
    x_only: Annotated[bool, typer.Option(help="Only X posts")] = True,
) -> None:
    """Send items the keyword filter dropped back through processing (after a filter change)."""
    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        cur = conn.execute(
            """
            UPDATE source_items SET status = 'new', reject_reason = NULL, claimed_at = NULL
            WHERE status = 'screened_out' AND reject_reason = 'no topic or entity match'
              AND discovered_at > now() - make_interval(hours => %s)
              AND (NOT %s OR source_type LIKE 'x\\_%%')
            """,
            (hours, x_only),
        )
        conn.commit()
    typer.echo(f"{cur.rowcount} items queued for processing again")


@sources_app.command("sync")
def sources_sync(file: RegistryPath = registry.DEFAULT_PATH) -> None:
    """Sync the YAML registry into the database (idempotent)."""
    settings = _settings()
    reg = registry.load_registry(file)
    with db.connect(settings.require_database_url()) as conn:
        result = registry.sync_registry(conn, reg)
    typer.echo(
        f"Synced: {result.inserted} inserted, {result.updated} updated, {result.retired} retired"
    )


@sources_app.command("list")
def sources_list(
    enabled_only: Annotated[bool, typer.Option("--enabled")] = False,
) -> None:
    """List sources in the database."""
    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        rows = conn.execute(
            """
            SELECT key, source_type, enabled, priority, interval_min, failure_count,
                   last_success_at, next_due_at
            FROM sources WHERE in_registry AND (NOT %s OR enabled)
            ORDER BY enabled DESC, priority DESC, key
            """,
            (enabled_only,),
        ).fetchall()
    for r in rows:
        flag = "on " if r["enabled"] else "off"
        last = r["last_success_at"].isoformat(timespec="minutes") if r["last_success_at"] else "-"
        typer.echo(
            f"{flag} {r['priority']:>3} {r['interval_min']:>5}m fail={r['failure_count']:<2} "
            f"last={last:<22} {r['key']}"
        )
    typer.echo(f"{len(rows)} sources")


@sources_app.command("test")
def sources_test(
    key: Annotated[str, typer.Argument(help="Source key, e.g. rss:flock_globenewswire")],
    file: RegistryPath = registry.DEFAULT_PATH,
) -> None:
    """Fetch and parse one source from the YAML registry and print what it finds.

    Makes real HTTP requests to that source but writes nothing to the database.
    Works for disabled sources, so it is the way to validate one before enabling it.
    Refuses paid sources (X).
    """
    import httpx

    from tftp.adapters import COLLECTORS
    from tftp.adapters.base import AdapterError, utcnow
    from tftp.dates import classify_freshness
    from tftp.net import ResponseTooLargeError, UnsafeURLError

    settings = _settings()
    reg = registry.load_registry(file)
    match = next((s for s in reg.all_sources() if s.key == key), None)
    if match is None:
        typer.secho(f"No source with key {key!r}", fg="red", err=True)
        raise typer.Exit(2)
    row = registry.source_row(match)
    collect = COLLECTORS.get(row["source_type"])
    if collect is None:
        typer.secho(f"No free adapter for {row['source_type']} (paid or not built yet)", fg="red")
        raise typer.Exit(2)
    now = utcnow()
    try:
        items = collect(None, row, {}, now, settings)
    except (AdapterError, UnsafeURLError, ResponseTooLargeError, httpx.HTTPError) as exc:
        typer.secho(f"Source test failed: {type(exc).__name__}: {exc}", fg="red", err=True)
        raise typer.Exit(1) from exc
    for item in items:
        fresh = classify_freshness(
            item.published_at,
            item.date_status,
            now,
            settings.breaking_window_hours,
            settings.standard_window_hours,
        )
        when = item.published_at.isoformat(timespec="minutes") if item.published_at else "-"
        typer.echo(f"[{item.date_status:<11}] [{fresh:<17}] {when:<25} {item.title}")
        typer.echo(f"    {item.url}")
    typer.echo(f"{len(items)} items")


@app.command("dispatch")
def dispatch_cmd(
    source_type: Annotated[
        list[str] | None, typer.Option("--type", help="Only these source types")
    ] = None,
) -> None:
    """Run one dispatcher cycle (what the scheduled job runs)."""
    from tftp.adapters import ADAPTERS
    from tftp.dispatch import dispatch
    from tftp.pipeline import process

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        settings = _effective(conn, settings)
        summary = dispatch(conn, settings, adapters=ADAPTERS, source_types=source_type)
        processed = None if summary.stopped_for_time else process(conn, settings)
        delivered = _run_outbox(conn, settings)
    typer.echo(
        f"leased={summary.leased} ok={summary.succeeded} partial={summary.partial} "
        f"failed={summary.failed} skipped={summary.skipped}"
        + (" (stopped for time)" if summary.stopped_for_time else "")
    )
    if processed is not None:
        _echo_process(processed)
    typer.echo(delivered)
    if summary.failed:
        raise typer.Exit(1)


def _echo_process(p: object) -> None:
    from tftp.pipeline import ProcessSummary

    assert isinstance(p, ProcessSummary)
    lanes = ", ".join(f"{k}={v}" for k, v in sorted(p.lanes.items())) or "none"
    typer.echo(
        f"processed={p.processed} screened_out={p.screened_out} ai={p.assessed_ai} "
        f"deterministic={p.assessed_deterministic} ai_errors={p.ai_errors} "
        f"new_events={p.new_events} follow_ups={p.material_changes} lanes: {lanes}"
        + (" (AI budget reached)" if p.budget_stopped else "")
    )


def _run_outbox(conn: psycopg.Connection, settings: Settings) -> str:
    """Queue alerts for newly assessed events, deliver them, send admin notices."""
    from tftp.adapters.base import utcnow
    from tftp.alerts import queue_alerts
    from tftp.feedback import collect
    from tftp.outbox import admin_notices, deliver, mode

    now = utcnow()
    fb = collect(conn, settings) if mode(settings) == "live" else None
    queued = queue_alerts(conn, settings, now)
    d = deliver(conn, settings, now)
    notices = admin_notices(conn, settings, now)
    return (
        f"alerts: queued={queued.queued} (follow-ups {queued.follow_ups}) mode={d.mode}"
        + (" PAUSED" if d.paused else "")
        + f" sent={d.sent} previewed={d.previewed} retry={d.retry_later} failed={d.failed} "
        f"ambiguous={d.ambiguous + d.recovered_ambiguous} expired={d.expired} "
        f"admin_notices={len(notices)}"
        + (
            f" feedback: votes={fb.votes} comments={fb.comments} buttons_added={fb.buttons_added}"
            if fb and (fb.updates or fb.buttons_added)
            else ""
        )
    )


atlas_app = typer.Typer(help="EFF Atlas of Surveillance reference data.", no_args_is_help=True)
app.add_typer(atlas_app, name="atlas")


@atlas_app.command("refresh")
def atlas_refresh() -> None:
    """Download the Atlas CSV now (needs ATLAS_ENABLED=true)."""
    from tftp import atlas
    from tftp.adapters.base import utcnow

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        result = atlas.refresh(conn, settings, utcnow(), force=True)
    if result.skipped:
        typer.echo("Atlas is off (set ATLAS_ENABLED=true).")
    elif result.error:
        typer.echo(f"Atlas refresh failed: {result.error} ({result.rows} rows parsed)")
        raise typer.Exit(1)
    else:
        typer.echo(f"Atlas refreshed: {result.rows} rows")


feedback_app = typer.Typer(help="Staff feedback from Telegram.", no_args_is_help=True)
app.add_typer(feedback_app, name="feedback")


@feedback_app.command("list")
def feedback_list(days: Annotated[int, typer.Option(help="Look back this many days")] = 7) -> None:
    """Votes and comments on recent alerts, newest first."""
    from tftp.feedback import recent

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        rows = recent(conn, days)
    if not rows:
        typer.echo("No feedback yet.")
        return
    for r in rows:
        what = r["verdict"] if r["kind"] == "vote" else f"comment: {r['comment']}"
        typer.echo(
            f"{r['created_at']:%Y-%m-%d %H:%M} {r['public_id']} [{r['lane']} {r['score']}] "
            f"{r['telegram_user_name'] or '?'}: {what} | {r['title'][:80]}"
        )


@app.command("run")
def run_cmd() -> None:
    """The scheduled job: migrate, sync the registry, collect, process, deliver, report.

    Exits 0 even when individual sources fail (failures go to admin notices and the
    daily report); exits non-zero only if the run itself cannot proceed.
    """
    import logging

    from tftp.adapters import ADAPTERS
    from tftp.adapters.base import utcnow
    from tftp.dispatch import dispatch
    from tftp.health import build_report, maybe_send_daily_report, record_run
    from tftp.outbox import mode
    from tftp.pipeline import process
    from tftp.retention import purge_x_content

    settings = _settings()
    log = logging.getLogger("tftp.run")
    reg = registry.load_registry(registry.DEFAULT_PATH)
    with db.connect(settings.require_database_url()) as conn:
        applied = migrations.migrate(conn)
        settings = _effective(conn, settings, save_env=True)  # the dashboard reads this
        resumes = settings.paused_until(utcnow())
        if resumes:
            _paused_run(conn, settings, resumes)
            return
        synced = registry.sync_registry(conn, reg)
        summary = dispatch(conn, settings, adapters=ADAPTERS)
        processed = None if summary.stopped_for_time else process(conn, settings)
        delivered = _run_outbox(conn, settings)
        now = utcnow()
        purged = purge_x_content(conn, now, settings.x_retention_days)
        if not summary.stopped_for_time:
            from tftp import atlas

            atlas.refresh(conn, settings, now)  # weekly; no-op when off or fresh
        record_run(
            conn,
            now,
            {
                "leased": summary.leased,
                "ok": summary.succeeded,
                "failed": summary.failed,
                "processed": processed.processed if processed else 0,
            },
        )
        reported = maybe_send_daily_report(conn, settings, now)
        if reported:
            log.info("health.report", extra={"text": build_report(conn, settings, now).text})
    if applied:
        typer.echo("Applied migrations: " + ", ".join(applied))
    typer.echo(
        f"Registry: {synced.inserted} new, {synced.updated} updated, {synced.retired} retired"
    )
    typer.echo(
        f"leased={summary.leased} ok={summary.succeeded} partial={summary.partial} "
        f"failed={summary.failed} skipped={summary.skipped}"
        + (" (stopped for time)" if summary.stopped_for_time else "")
    )
    if processed is not None:
        _echo_process(processed)
    report_state = "sent" if mode(settings) == "live" else "previewed"
    typer.echo(delivered + (f" health_report={report_state}" if reported else ""))
    if purged:
        typer.echo(f"Purged text of {purged} X posts older than {settings.x_retention_days} days")


def _paused_run(conn: psycopg.Connection, settings: Settings, resumes: datetime) -> None:
    """A run while the feed is paused: no fetching, scoring, alerts or reports.

    The X text purge keeps its deadline, and staff feedback is still read because
    Telegram drops unread updates after 24 hours. Neither costs anything.
    """
    from tftp.adapters.base import utcnow
    from tftp.feedback import collect
    from tftp.health import record_run
    from tftp.outbox import mode
    from tftp.retention import purge_x_content

    now = utcnow()
    purged = purge_x_content(conn, now, settings.x_retention_days)
    if mode(settings) == "live":
        collect(conn, settings)
    record_run(conn, now, {"leased": 0, "ok": 0, "failed": 0, "processed": 0, "paused": True})
    until = (
        "indefinitely" if resumes == PAUSED_INDEFINITELY else f"until {resumes:%Y-%m-%d %H:%M} UTC"
    )
    typer.echo(f"Feed paused {until}. Purged text of {purged} X posts.")


@app.command("process")
def process_cmd(
    limit: Annotated[int | None, typer.Option(help="Max items this run")] = None,
) -> None:
    """Screen and assess stored items into events (no fetching)."""
    from tftp.pipeline import process

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        settings = _effective(conn, settings)
        _echo_process(process(conn, settings, limit=limit))


@app.command("usage")
def usage_cmd() -> None:
    """Paid-provider spend today and this month (UTC), against the caps."""
    from tftp import budget

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        settings = _effective(conn, settings)
        for provider in ("x", "anthropic"):
            today, month = budget.spent(conn, provider)
            caps = budget.caps_for(provider, settings)
            typer.echo(
                f"{provider:<9} today ${today:.4f} / ${caps.daily:.2f}   "
                f"month ${month:.4f} / ${caps.monthly:.2f}"
            )


@x_app.command("resolve-ids")
def x_resolve_ids(
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the paid lookup")] = False,
) -> None:
    """Look up stable user IDs for registry X accounts that lack one (paid, one batch).

    Costs about X_PRICE_USER_READ per account found. Stores IDs in the database only.
    """
    from tftp.adapters import x

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        rows = conn.execute(
            "SELECT id, handle FROM sources WHERE source_type = 'x_account' AND in_registry "
            "AND external_id IS NULL ORDER BY handle"
        ).fetchall()
        if not rows:
            typer.echo("All X accounts already have IDs.")
            return
        price = settings.x_price_user_read
        if price is None:
            typer.echo(f"{len(rows)} accounts to look up; set X_PRICE_USER_READ to see the cost.")
        else:
            typer.echo(f"{len(rows)} accounts to look up, est. ${len(rows) * price:.2f}")
        if not yes:
            typer.echo("Re-run with --yes to make the paid lookup.")
            raise typer.Exit(1)
        found = x.resolve_user_ids(conn, settings, [r["handle"] for r in rows])
        for r in rows:
            info = found.get(r["handle"].lower())
            if info and "id" in info:
                conn.execute(
                    "UPDATE sources SET external_id = %s, updated_at = now() WHERE id = %s",
                    (info["id"], r["id"]),
                )
                note = " (PROTECTED: not public)" if info["protected"] else ""
                renamed = (
                    ""
                    if info["username"].lower() == r["handle"].lower()
                    else (f" (now @{info['username']})")
                )
                typer.echo(f"ok      @{r['handle']} -> {info['id']}{renamed}{note}")
            else:
                reason = (info or {}).get("error", "not found")
                typer.echo(f"MISSING @{r['handle']}: {reason}")
        conn.commit()


@x_app.command("names")
def x_names(
    yes: Annotated[bool, typer.Option("--yes", help="Confirm the paid lookup")] = False,
) -> None:
    """Name X accounts on the dashboard with their X display names (paid, one batch).

    Costs about X_PRICE_USER_READ per account. Skips accounts already named on the
    dashboard. Names are stored as dashboard edits, so they show in the change log.
    """
    from tftp import source_admin

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        todo = conn.execute(
            "SELECT count(*) AS n FROM sources WHERE source_type = 'x_account' AND in_registry "
            "AND NOT (overrides ? 'name') AND name = '@' || handle"
        ).fetchone()["n"]
        if not todo:
            typer.echo("Every X account already has a name.")
            return
        price = settings.x_price_user_read
        cost = f", est. ${todo * price:.2f}" if price is not None else ""
        typer.echo(f"{todo} accounts to name{cost}")
        if not yes:
            typer.echo("Re-run with --yes to make the paid lookup.")
            raise typer.Exit(1)
        actor = source_admin.Actor("cli (x names)", "admin")
        for key, name, msg in source_admin.fetch_x_names(conn, settings, actor):
            typer.echo(f"ok      {key} -> {name}" if name else f"MISSING {key}: {msg}")
        conn.commit()


@alerts_app.command("deliver")
def alerts_deliver() -> None:
    """Queue alerts for assessed events and deliver them (respects all safety switches)."""
    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        settings = _effective(conn, settings)
        typer.echo(_run_outbox(conn, settings))


@alerts_app.command("preview")
def alerts_preview(
    limit: Annotated[int, typer.Option(help="How many alerts to show")] = 5,
    status: Annotated[str, typer.Option(help="pending, previewed, sent, ...")] = "pending",
) -> None:
    """Print rendered alerts exactly as Telegram would receive them (HTML). Sends nothing."""
    from tftp.adapters.base import utcnow
    from tftp.alerts import queue_alerts

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        queue_alerts(conn, settings, utcnow())
        rows = conn.execute(
            "SELECT id, classification, status, created_at, rendered_text FROM alerts "
            "WHERE status = %s ORDER BY created_at DESC LIMIT %s",
            (status, limit),
        ).fetchall()
    for r in rows:
        typer.echo(f"----- alert {r['id']} [{r['classification']}] {r['status']} {r['created_at']}")
        typer.echo(r["rendered_text"])
    typer.echo(f"{len(rows)} alert(s)")


@alerts_app.command("status")
def alerts_status() -> None:
    """Delivery mode, pause state and alert counts."""
    from tftp.outbox import is_paused, mode

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        counts = conn.execute(
            "SELECT status, count(*) AS n FROM alerts GROUP BY status ORDER BY status"
        ).fetchall()
        paused = is_paused(conn)
    typer.echo(
        f"mode={mode(settings)} channel={settings.telegram_channel} paused={paused} "
        f"lanes={','.join(settings.alert_lane_list())}"
    )
    typer.echo(" ".join(f"{r['status']}={r['n']}" for r in counts) or "no alerts yet")


@alerts_app.command("pause")
def alerts_pause() -> None:
    """Stop channel delivery (admin notices continue). Pending alerts wait, then expire."""
    from tftp.outbox import set_paused

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        set_paused(conn, True)
    typer.echo("Channel delivery paused.")


@alerts_app.command("resume")
def alerts_resume() -> None:
    """Resume channel delivery."""
    from tftp.outbox import set_paused

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        set_paused(conn, False)
    typer.echo("Channel delivery resumed.")


@alerts_app.command("retry")
def alerts_retry(alert_id: int) -> None:
    """Re-queue an ambiguous or failed alert after checking it never reached the channel."""
    from tftp.outbox import retry_alert

    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        ok = retry_alert(conn, alert_id)
    if not ok:
        typer.echo(f"Alert {alert_id} is not ambiguous or failed; nothing changed.")
        raise typer.Exit(1)
    typer.echo(f"Alert {alert_id} queued again.")


@telegram_app.command("test")
def telegram_test(
    to: Annotated[str, typer.Option(help="test, production or admin")] = "test",
    yes: Annotated[bool, typer.Option("--yes", help="Confirm sending a real message")] = False,
) -> None:
    """Send one plain test message to a private chat to check the bot token and chat ID."""
    from tftp import telegram

    settings = _settings()
    chat = {
        "test": settings.telegram_test_channel_id,
        "production": settings.telegram_prod_channel_id,
        "admin": settings.telegram_admin_chat_id,
    }.get(to)
    if to not in ("test", "production", "admin") or not chat:
        typer.echo(f"No chat ID configured for {to!r}.")
        raise typer.Exit(1)
    if not yes:
        typer.echo(f"Would send a test message to the {to} chat. Re-run with --yes.")
        raise typer.Exit(1)
    result = telegram.send_message(
        settings, chat, "<b>TFTP Intelligence</b> test message. No action needed."
    )
    typer.echo(f"{result.status}" + (f": {result.error}" if result.error else ""))
    if result.status != "sent":
        raise typer.Exit(1)


@app.command("health")
def health(
    report: Annotated[
        bool, typer.Option("--report", help="Print the daily admin report (sends nothing)")
    ] = False,
) -> None:
    """Basic health: database reachable, migrations current, source status."""
    settings = _settings()
    with db.connect(settings.require_database_url()) as conn:
        settings = _effective(conn, settings)
        if report:
            from tftp.adapters.base import utcnow
            from tftp.health import build_report

            typer.echo(build_report(conn, settings, utcnow()).text)
            return
        pend = migrations.pending(conn)
        if pend:
            typer.secho(f"Pending migrations: {', '.join(pend)}", fg="yellow")
            raise typer.Exit(1)
        stats = conn.execute(
            """
            SELECT count(*) FILTER (WHERE enabled) AS enabled,
                   count(*) FILTER (WHERE enabled AND failure_count > 0) AS failing,
                   count(*) FILTER (WHERE lease_expires_at > now()) AS leased,
                   max(last_success_at) AS last_success
            FROM sources WHERE in_registry
            """
        ).fetchone()
    typer.echo(
        f"DB: OK, migrations current. Sources enabled={stats['enabled']} "
        f"failing={stats['failing']} leased={stats['leased']} "
        f"last_success={stats['last_success'] or '-'}"
    )


if __name__ == "__main__":
    app()


By = Annotated[str, typer.Option("--by", help="Who is making the change (for the log)")]


@settings_app.command("list")
def settings_list(
    group: Annotated[str | None, typer.Option(help="Only this group")] = None,
) -> None:
    """Every adjustable setting: effective value, and where it comes from."""
    from tftp import overrides

    base = _settings()
    with db.connect(base.require_database_url()) as conn:
        eff = overrides.resolve(base, overrides.load(conn))
    for row in overrides.describe(base, eff):
        if group and row["group"] != group:
            continue
        where = "dashboard" if row["overridden"] else "env/default"
        extra = f"  (env: {row['env_value']})" if row["overridden"] else ""
        bad = f"  REJECTED: {row['rejected']}" if row["rejected"] else ""
        typer.echo(
            f"[{row['group']}/{row['role']}] {row['key']} = {row['value']} [{where}]{extra}{bad}"
        )


@settings_app.command("set")
def settings_set(
    key: str,
    value: str,
    by: By,
    note: Annotated[str | None, typer.Option(help="Why")] = None,
) -> None:
    """Save a dashboard value; the next run uses it."""
    from tftp import overrides

    base = _settings()
    with db.connect(base.require_database_url()) as conn:
        try:
            saved = overrides.set_value(conn, base, key, value, by, note)
        except overrides.SettingError as exc:
            typer.secho(str(exc), fg="red", err=True)
            raise typer.Exit(2) from exc
    typer.echo(f"{key} = {overrides.to_json(key, saved)}")


@settings_app.command("unset")
def settings_unset(key: str, by: By) -> None:
    """Remove a dashboard value; the Railway/default value applies again."""
    from tftp import overrides

    base = _settings()
    with db.connect(base.require_database_url()) as conn:
        try:
            removed = overrides.unset(conn, base, key, by)
        except overrides.SettingError as exc:
            typer.secho(str(exc), fg="red", err=True)
            raise typer.Exit(2) from exc
    typer.echo(f"{key}: back to env/default" if removed else f"{key}: no dashboard value")


@settings_app.command("history")
def settings_history(
    limit: Annotated[int, typer.Option(help="How many changes")] = 30,
) -> None:
    """The change log, newest first."""
    from tftp import overrides

    base = _settings()
    with db.connect(base.require_database_url()) as conn:
        rows = overrides.history(conn, limit)
    for r in rows:
        new = "(removed)" if r["new_value"] is None else r["new_value"]
        old = "(env/default)" if r["old_value"] is None else r["old_value"]
        typer.echo(
            f"#{r['id']} {r['changed_at']:%Y-%m-%d %H:%M} {r['changed_by']}: "
            f"{r['key']} {old} -> {new}" + (f"  ({r['note']})" if r["note"] else "")
        )


@settings_app.command("undo")
def settings_undo(change_id: int, by: By) -> None:
    """Put a setting back to what it was before a change in the history."""
    from tftp import overrides

    base = _settings()
    with db.connect(base.require_database_url()) as conn:
        try:
            overrides.undo(conn, base, change_id, by)
        except overrides.SettingError as exc:
            typer.secho(str(exc), fg="red", err=True)
            raise typer.Exit(2) from exc
    typer.echo(f"Undid change #{change_id}")


@app.command("web")
def web_cmd(
    port: Annotated[int, typer.Option(envvar="PORT", help="Port to listen on")] = 8000,
    host: Annotated[str, typer.Option(help="Interface to bind")] = "0.0.0.0",  # noqa: S104
) -> None:
    """Run the staff dashboard (a long-running web service, separate from the cron)."""
    import uvicorn

    from tftp.web.app import create_app

    settings = _settings()
    problems = settings.web_problems()
    if problems:
        typer.secho("Dashboard not configured:\n  " + "\n  ".join(problems), fg="red", err=True)
        raise typer.Exit(2)
    with db.connect(settings.require_database_url()) as conn:
        migrations.migrate(conn)
    uvicorn.run(
        create_app(settings),
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",  # Railway's proxy sets X-Forwarded-For
        server_header=False,
        log_level=settings.log_level.lower(),
    )

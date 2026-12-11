"""Run bookkeeping, daily health report, and deploy-related config checks."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.helpers import NOW, settings_with
from tests.test_alerts import LIVE, FakeSender
from tftp import health, telegram

pytestmark = pytest.mark.db


def test_report_flags_missing_runs_and_failing_sources(conn, settings):
    conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min, enabled, failure_count, "
        "last_error) VALUES ('rss:a', 'rss', 'A', 60, true, 3, 'HTTP 503 from <feed>')"
    )
    conn.commit()
    report = health.build_report(conn, settings, NOW)
    assert "no scheduled run recorded yet" in report.problems
    assert any("rss:a failing 3x" in p for p in report.problems)
    assert "&lt;feed&gt;" in report.text  # escaped for Telegram HTML
    assert "Paid features on: none" in report.text

    health.record_run(conn, NOW - timedelta(minutes=5), {"ok": 1})
    conn.execute("UPDATE sources SET failure_count = 0")
    conn.commit()
    report = health.build_report(conn, settings, NOW)
    assert report.problems == []
    assert "No problems found." in report.text

    report = health.build_report(conn, settings, NOW + timedelta(hours=2))
    assert any("no scheduled run since" in p for p in report.problems)


def test_daily_report_once_per_day_after_hour(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE, health_report_hour_utc="13")
    sender = FakeSender()
    early = NOW.replace(hour=12)
    assert not health.maybe_send_daily_report(conn, s, early, sender)
    late = NOW.replace(hour=13, minute=5)
    assert health.maybe_send_daily_report(conn, s, late, sender)
    assert not health.maybe_send_daily_report(conn, s, late + timedelta(hours=1), sender)
    assert len(sender.calls) == 1 and sender.calls[0][0] == "42"
    assert "daily health report" in sender.calls[0][1]
    assert health.maybe_send_daily_report(conn, s, late + timedelta(days=1), sender)


def test_daily_report_not_sent_when_disabled(conn, settings):
    sender = FakeSender()
    assert not health.maybe_send_daily_report(conn, settings, NOW.replace(hour=20), sender)
    assert sender.calls == []


def test_failed_report_send_is_reported(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    sender = FakeSender(telegram.SendResult("failed", error="HTTP 403"))
    assert not health.maybe_send_daily_report(conn, s, NOW.replace(hour=20), sender)


def test_transaction_pooler_rejected(monkeypatch):
    url = "postgresql://postgres.ref:pw@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
    with pytest.raises(ValueError, match="session pooler"):
        settings_with(monkeypatch, database_url=url)
    ok = url.replace(":6543/", ":5432/")
    assert settings_with(monkeypatch, database_url=ok).database_url is not None


def test_run_command_end_to_end(db_url, monkeypatch):
    """`tftp run` migrates, syncs, dispatches (mocked adapters), processes and reports."""
    from typer.testing import CliRunner

    from tftp import cli
    from tftp.adapters import base

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(base, "utcnow", lambda: NOW)
    monkeypatch.setattr("tftp.adapters.ADAPTERS", {})  # no network: every source skipped
    result = CliRunner().invoke(cli.app, ["run"])
    assert result.exit_code == 0, result.output
    assert "Applied migrations" in result.output
    assert "Registry: 67 new" in result.output
    assert "mode=disabled" in result.output

"""Pausing the whole feed until a set time: nothing runs but the X purge and feedback."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from typer.testing import CliRunner

from tests.helpers import NOW, settings_with
from tests.test_retention import _x_event
from tests.test_web import MATT, sign_in
from tftp import cli, overrides
from tftp.adapters import base

RESUMES = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)  # 6 AM Central


def test_pause_is_local_time_and_ends_by_itself(monkeypatch):
    s = settings_with(monkeypatch, feed_paused_until="2026-12-26 06:00")
    assert s.paused_until(RESUMES - timedelta(minutes=1)) == RESUMES
    assert s.paused_until(RESUMES) is None


def test_off_and_bad_values(settings):
    assert settings.paused_until(NOW) is None
    eff = overrides.resolve(settings, {"feed_paused_until": "after christmas"})
    assert "feed_paused_until" in eff.rejected


@pytest.fixture
def run_at(db_url, conn, monkeypatch):
    calls: list[str] = []

    def stop(name):
        def record(*a, **k):
            calls.append(name)
            raise RuntimeError(name)

        return record

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("FEED_PAUSED_UNTIL", "2026-12-26 06:00")
    monkeypatch.setattr("tftp.dispatch.dispatch", stop("dispatch"))
    monkeypatch.setattr("tftp.pipeline.process", stop("process"))
    monkeypatch.setattr(cli, "_run_outbox", stop("outbox"))
    monkeypatch.setattr("tftp.health.maybe_send_daily_report", stop("report"))
    monkeypatch.setattr("tftp.feedback.collect", lambda *a, **k: calls.append("feedback"))

    def run(now):
        monkeypatch.setattr(base, "utcnow", lambda: now)
        return CliRunner().invoke(cli.app, ["run"]), calls

    return run


def test_paused_run_only_purges(run_at, conn):
    _x_event(conn, days_old=11)
    result, calls = run_at(NOW)
    assert result.exit_code == 0, result.output
    assert "Feed paused until 2026-12-26 12:00 UTC. Purged text of 1 X posts." in result.output
    assert calls == []  # nothing fetched, scored or sent
    assert conn.execute("SELECT title FROM source_items").fetchone()["title"] is None


def test_paused_live_run_still_reads_feedback(run_at, monkeypatch):
    for key, value in {
        "NOTIFICATIONS_ENABLED": "true",
        "DRY_RUN": "false",
        "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_ADMIN_CHAT_ID": "1",
        "TELEGRAM_TEST_CHANNEL_ID": "-1001",
    }.items():
        monkeypatch.setenv(key, value)
    result, calls = run_at(NOW)
    assert result.exit_code == 0, result.output
    assert calls == ["feedback"]


def test_run_resumes_after_the_pause(run_at):
    _, calls = run_at(RESUMES)
    assert calls == ["dispatch"]


def test_dashboard_shows_the_pause_and_off_ends_it(web):
    overrides.set_value(web.conn, web.settings, "feed_paused_until", "2099-12-26 06:00", "matt")
    web.conn.commit()
    sign_in(web, MATT)
    assert "Feed paused until Dec 26, 6:00 AM" in web.client.get("/").text
    overrides.set_value(web.conn, web.settings, "feed_paused_until", "off", "matt")
    web.conn.commit()
    assert "Feed paused until" not in web.client.get("/").text


def test_indefinite_pause_never_ends(run_at, monkeypatch):
    monkeypatch.setenv("FEED_PAUSED_UNTIL", "indefinitely")
    result, calls = run_at(datetime(2030, 1, 1, tzinfo=UTC))
    assert result.exit_code == 0, result.output
    assert "Feed paused indefinitely." in result.output and calls == []


def test_dashboard_shows_an_indefinite_pause(web):
    overrides.set_value(web.conn, web.settings, "feed_paused_until", "indefinitely", "matt")
    web.conn.commit()
    sign_in(web, MATT)
    assert "Feed paused indefinitely" in web.client.get("/").text

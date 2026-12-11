"""Alert queueing and Telegram rendering. No network."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from tests.helpers import NOW, install, settings_with
from tftp import alerts, outbox, telegram

pytestmark = pytest.mark.db


def make_event(
    conn,
    *,
    lane="high_priority",
    score=78,
    model=None,
    output=None,
    title="Council approves Flock Safety ALPR contract",
    source_type="rss",
    author=None,
    excerpt="The council voted 5-2 to approve 40 cameras.",
    url="https://example.gov/news/flock",
    version=1,
    assessed_at=NOW,
    event_id=None,
):
    key = f"{source_type}:src"
    conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min, provenance) "
        "VALUES (%s, %s, 'Example City', 15, 'official') ON CONFLICT (key) DO NOTHING",
        (key, source_type),
    )
    src = conn.execute("SELECT id FROM sources WHERE key = %s", (key,)).fetchone()
    item = conn.execute(
        """
        INSERT INTO source_items (source_id, source_type, external_id, canonical_url, title,
            author, publisher, excerpt, published_at, discovered_at, date_status, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'Example City', %s, %s, %s, 'verified', 'assessed')
        RETURNING id
        """,
        (
            src["id"],
            source_type,
            f"ext-{url}-{version}",
            url,
            title,
            author,
            excerpt,
            NOW - timedelta(hours=1),
            NOW - timedelta(minutes=30),
        ),
    ).fetchone()
    if event_id is None:
        event_id = conn.execute(
            "INSERT INTO events (public_id, title, version) VALUES (%s, %s, %s) RETURNING id",
            (f"E{abs(hash((title, url))) % 10**6:06d}", title, version),
        ).fetchone()["id"]
    else:
        conn.execute("UPDATE events SET version = %s WHERE id = %s", (version, event_id))
    conn.execute(
        "INSERT INTO evidence (event_id, item_id, title, publisher, url, published_at, excerpt) "
        "VALUES (%s, %s, %s, 'Example City', %s, %s, %s)",
        (event_id, item["id"], title, url, NOW - timedelta(hours=1), excerpt),
    )
    conn.execute(
        """
        INSERT INTO assessments (event_id, event_version, model, prompt_version, output,
            score_relevance, score_freshness, score_novelty, score_evidence, score_impact,
            score_opportunity, score_total, lane, created_at)
        VALUES (%s, %s, %s, 'v', %s, 20, 20, 10, 12, 5, 3, %s, %s, %s)
        """,
        (event_id, version, model, json.dumps(output or {}), score, lane, assessed_at),
    )
    conn.commit()
    return event_id


AI_OUTPUT = {
    "headline": "Example City buys 40 Flock cameras <despite> objections",
    "factual_summary": "The council approved a $480,000 contract & a 5-year term.",
    "what_changed": "Contract approved tonight.",
    "why_it_matters": "Expands plate reading citywide.",
    "reporting_angle": "Ask about data sharing with ICE.",
    "limitations": ["Vote count from one source"],
    "claim_type": "official_statement",
}


def test_queue_once_and_render_deterministic(conn, settings):
    make_event(conn, title="Council approves <b>Flock</b> & ALPR contract")
    first = alerts.queue_alerts(conn, settings, NOW)
    second = alerts.queue_alerts(conn, settings, NOW)
    assert (first.queued, second.queued) == (1, 0)
    a = conn.execute("SELECT * FROM alerts").fetchone()
    assert a["status"] == "pending" and a["lane"] == "high_priority" and a["score"] == 78
    text = a["rendered_text"]
    assert "🟠 <b>HIGH PRIORITY</b> · 78/100" in text
    assert "&lt;b&gt;Flock&lt;/b&gt; &amp; ALPR" in text  # escaped
    assert '<a href="https://example.gov/news/flock">Open source: Example City</a>' in text
    assert "keyword rules" in text
    assert "(date " not in text and "CST" in text  # verified; America/Chicago default


def test_lanes_and_age_filter(conn, monkeypatch):
    make_event(conn, lane="standard", url="https://example.gov/a")
    make_event(conn, url="https://example.gov/b", assessed_at=NOW - timedelta(hours=13))
    s = settings_with(monkeypatch)
    assert alerts.queue_alerts(conn, s, NOW).queued == 0
    make_event(conn, url="https://example.gov/c")
    only_breaking = settings_with(monkeypatch, alert_lanes="breaking")
    assert alerts.queue_alerts(conn, only_breaking, NOW).queued == 0


def test_x_post_text_not_pasted_by_default(conn, settings):
    make_event(
        conn,
        source_type="x_account",
        author="@EFF",
        title="RAW POST TEXT about flock cameras",
        excerpt="RAW POST TEXT about flock cameras",
        url="https://x.com/i/web/status/123",
    )
    alerts.queue_alerts(conn, settings, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "RAW POST TEXT" not in text
    assert "Post by @EFF on X" in text
    assert 'href="https://x.com/i/web/status/123"' in text


def test_x_post_text_quoted_when_enabled(conn, monkeypatch):
    s = settings_with(monkeypatch, x_post_text_in_alerts="true")
    make_event(
        conn,
        source_type="x_account",
        author="@EFF",
        title="Flock <cameras> & more",
        excerpt="Flock <cameras> & more",
        url="https://x.com/i/web/status/124",
    )
    alerts.queue_alerts(conn, s, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "<blockquote>Flock &lt;cameras&gt; &amp; more</blockquote>" in text
    assert conn.execute("SELECT preview_url FROM alerts").fetchone()["preview_url"] is None


def test_ai_reviewed_x_alert_quotes_full_post_not_claude_snippet(conn, monkeypatch):
    s = settings_with(monkeypatch, x_post_text_in_alerts="true")
    make_event(
        conn,
        source_type="x_account",
        author="@EFF",
        model="analysis-model",
        output=AI_OUTPUT,
        title="Full post about Flock cameras in Denver",
        excerpt="Full post about Flock cameras in Denver",
        url="https://x.com/i/web/status/126",
    )
    conn.execute("UPDATE evidence SET excerpt = 'cameras in Denver'")  # Claude's quote
    conn.commit()
    alerts.queue_alerts(conn, s, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "<blockquote>Full post about Flock cameras in Denver</blockquote>" in text


def test_long_x_post_uses_link_preview(conn, monkeypatch):
    s = settings_with(monkeypatch, x_post_text_in_alerts="true", x_post_text_max_chars="100")
    long_text = "Flock " * 40
    make_event(
        conn,
        source_type="x_account",
        author="@EFF",
        title=long_text[:140],
        excerpt=long_text,
        url="https://x.com/i/web/status/125",
    )
    alerts.queue_alerts(conn, s, NOW)
    row = conn.execute("SELECT rendered_text, preview_url FROM alerts").fetchone()
    assert "<blockquote>" not in row["rendered_text"]
    assert row["preview_url"] == "https://x.com/i/web/status/125"
    sender = FakeSender()
    live = settings_with(monkeypatch, x_post_text_in_alerts="true", **LIVE)
    outbox.deliver(conn, live, NOW, sender)
    assert sender.previews == ["https://x.com/i/web/status/125"]


def test_ai_alert_uses_model_wording_escaped(conn, settings):
    make_event(conn, lane="breaking", score=90, model="analysis-model", output=AI_OUTPUT)
    alerts.queue_alerts(conn, settings, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert text.startswith("🔴 <b>BREAKING</b> · 90/100")
    assert "&lt;despite&gt;" in text and "<despite>" not in text
    assert "$480,000 contract &amp; a 5-year term" in text
    assert "🆕 <b>What's new:</b> Contract approved tonight." in text
    assert "<b>Angle:</b>" in text and "AI-assessed" in text


def test_follow_up_after_material_change(conn, settings):
    eid = make_event(conn, model="m", output=AI_OUTPUT)
    alerts.queue_alerts(conn, settings, NOW)
    conn.execute("UPDATE alerts SET status = 'sent'")
    make_event(
        conn,
        model="m",
        output=AI_OUTPUT,
        version=2,
        event_id=eid,
        url="https://example.gov/news/flock-2",
    )
    summary = alerts.queue_alerts(conn, settings, NOW)
    assert summary.follow_ups == 1
    a = conn.execute("SELECT * FROM alerts WHERE event_version = 2").fetchone()
    assert a["classification"] == "follow_up:high_priority"
    assert "🔁 <b>FOLLOW-UP</b>" in a["rendered_text"]


def test_long_fields_fit_telegram_limit(conn, settings):
    long = {k: ("word " * 2000) for k in AI_OUTPUT if isinstance(AI_OUTPUT[k], str)}
    long["limitations"] = ["x " * 500] * 5
    make_event(conn, model="m", output=long, title="t " * 1000)
    alerts.queue_alerts(conn, settings, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert len(text) <= alerts.SAFE_LIMIT
    assert "<code>E" in text


# --------------------------------------------------------------------------- outbox

LIVE = {
    "notifications_enabled": "true",
    "dry_run": "false",
    "telegram_bot_token": "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw",
    "telegram_test_channel_id": "-100111",
    "telegram_admin_chat_id": "42",
}


class FakeSender:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []
        self.previews = []
        self.markups = []

    def __call__(self, settings, chat_id, text, preview_url=None, reply_markup=None):
        self.calls.append((chat_id, text))
        self.previews.append(preview_url)
        self.markups.append(reply_markup)
        if self.results:
            return self.results.pop(0)
        return telegram.SendResult("sent", message_id=str(len(self.calls)))


def _queued(conn, settings, n=1, lane="high_priority"):
    for i in range(n):
        make_event(conn, lane=lane, url=f"https://example.gov/{lane}/{i}")
    alerts.queue_alerts(conn, settings, NOW)


def _statuses(conn):
    return [r["status"] for r in conn.execute("SELECT status FROM alerts ORDER BY id")]


def test_disabled_sends_nothing_and_old_alerts_expire(conn, settings):
    _queued(conn, settings)
    sender = FakeSender()
    d = outbox.deliver(conn, settings, NOW, sender)
    assert d.mode == "disabled" and sender.calls == [] and _statuses(conn) == ["pending"]
    d = outbox.deliver(conn, settings, NOW + timedelta(hours=13), sender)
    assert d.expired == 1 and _statuses(conn) == ["cancelled"]


def test_dry_run_marks_previewed_without_sending(conn, monkeypatch):
    s = settings_with(monkeypatch, notifications_enabled="true")
    _queued(conn, s, 2)
    sender = FakeSender()
    d = outbox.deliver(conn, s, NOW, sender)
    assert d.previewed == 2 and sender.calls == []
    assert _statuses(conn) == ["previewed", "previewed"]


def test_live_delivery_records_message_ids(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    _queued(conn, s, 1, lane="high_priority")
    _queued(conn, s, 1, lane="breaking")
    sender = FakeSender()
    d = outbox.deliver(conn, s, NOW, sender)
    assert d.sent == 2
    assert sender.calls[0][0] == "-100111"
    assert "BREAKING" in sender.calls[0][1]  # breaking goes first
    rows = conn.execute("SELECT * FROM deliveries ORDER BY id").fetchall()
    assert [r["status"] for r in rows] == ["sent", "sent"]
    assert {r["channel"] for r in rows} == {"test"}
    a = conn.execute("SELECT * FROM alerts WHERE lane = 'breaking'").fetchone()
    assert a["status"] == "sent" and a["telegram_message_id"] == "1"
    # nothing left to send; a second run is a no-op
    assert outbox.deliver(conn, s, NOW, sender).sent == 0 and len(sender.calls) == 2


def test_pause_blocks_channel_not_admin(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    _queued(conn, s)
    outbox.set_paused(conn, True)
    sender = FakeSender()
    d = outbox.deliver(conn, s, NOW, sender)
    assert d.paused and sender.calls == [] and _statuses(conn) == ["pending"]
    conn.execute(
        "INSERT INTO app_settings (key, value) VALUES ('budget_exhausted:x:daily', %s)",
        (json.dumps(NOW.date().isoformat()),),
    )
    conn.commit()
    items = outbox.admin_notices(conn, s, NOW, sender)
    assert items and sender.calls[0][0] == "42"
    assert outbox.admin_notices(conn, s, NOW, sender) == []  # reported once
    outbox.set_paused(conn, False)
    assert outbox.deliver(conn, s, NOW, sender).sent == 1


def test_definite_failures_retry_then_give_up(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE, delivery_max_attempts="2")
    _queued(conn, s)
    bad = telegram.SendResult("failed", error="HTTP 400: chat not found")
    sender = FakeSender(bad, bad)
    outbox.deliver(conn, s, NOW, sender)  # attempt 1 -> back to pending (loop continues)
    assert _statuses(conn) == ["failed"]  # attempt 2 in the same run hit the limit
    assert len(sender.calls) == 2
    attempts = [r["attempt"] for r in conn.execute("SELECT attempt FROM deliveries ORDER BY id")]
    assert attempts == [1, 2]


def test_rate_limit_stops_the_run(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    _queued(conn, s, 3)
    sender = FakeSender(telegram.SendResult("retry", error="rate limited", retry_after=30))
    d = outbox.deliver(conn, s, NOW, sender)
    assert d.rate_limited and len(sender.calls) == 1
    assert _statuses(conn) == ["pending", "pending", "pending"]


def test_ambiguous_never_auto_retried_and_admin_told(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    _queued(conn, s)
    sender = FakeSender(telegram.SendResult("ambiguous", error="no confirmation (ReadTimeout)"))
    outbox.deliver(conn, s, NOW, sender)
    outbox.deliver(conn, s, NOW, sender)
    assert len(sender.calls) == 1 and _statuses(conn) == ["ambiguous"]
    items = outbox.admin_notices(conn, s, NOW, sender)
    assert any("ambiguous" in i and "alerts retry" in i for i in items)
    alert_id = conn.execute("SELECT id FROM alerts").fetchone()["id"]
    assert outbox.retry_alert(conn, alert_id)
    outbox.deliver(conn, s, NOW, sender)
    assert _statuses(conn) == ["sent"]


def test_crash_while_sending_becomes_ambiguous(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE)
    _queued(conn, s)
    outbox._claim(conn, NOW - timedelta(minutes=20))  # claimed, then the process died
    sender = FakeSender()
    d = outbox.deliver(conn, s, NOW, sender)
    assert d.recovered_ambiguous == 1 and sender.calls == []
    assert _statuses(conn) == ["ambiguous"]


def test_live_config_requires_channel(monkeypatch):
    env = {**LIVE, "telegram_test_channel_id": ""}
    with pytest.raises(ValueError, match="TELEGRAM_TEST_CHANNEL_ID"):
        settings_with(monkeypatch, **env)
    with pytest.raises(ValueError, match="TELEGRAM_PROD_CHANNEL_ID"):
        settings_with(monkeypatch, **LIVE, telegram_channel="production")


# --------------------------------------------------------------------------- Telegram client

SEND = "https://api.telegram.org/bot"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"ok": True, "result": {"message_id": 77}}, "sent"),
        (
            429,
            {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 9}},
            "retry",
        ),
        (400, {"ok": False, "description": "Bad Request: chat not found"}, "failed"),
        (403, {"ok": False, "description": "Forbidden: bot is not a member"}, "failed"),
        (502, {}, "ambiguous"),
    ],
)
def test_send_message_outcomes(monkeypatch, status, body, expected):
    mock = install(monkeypatch)
    mock.add(SEND, lambda r: httpx.Response(status, json=body))
    s = settings_with(monkeypatch, **LIVE)
    result = telegram.send_message(s, "-100111", "<b>hi</b>")
    assert result.status == expected
    sent = json.loads(mock.calls[0].content)
    assert sent == {
        "chat_id": "-100111",
        "text": "<b>hi</b>",
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    assert "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw" not in (result.error or "")
    if expected == "sent":
        assert result.message_id == "77"
    if expected == "retry":
        assert result.retry_after == 9


@pytest.mark.parametrize(
    ("exc", "expected"),
    [(httpx.ConnectError("refused"), "retry"), (httpx.ReadTimeout("slow"), "ambiguous")],
)
def test_send_message_network_errors(monkeypatch, exc, expected):
    mock = install(monkeypatch)

    def boom(request):
        raise exc

    mock.add(SEND, boom)
    s = settings_with(monkeypatch, **LIVE)
    result = telegram.send_message(s, "-100111", "x")
    assert result.status == expected
    assert "AAHdq" not in (result.error or "")


def test_pipeline_to_preview_end_to_end(conn, monkeypatch):
    from tests.test_pipeline import _item, _source
    from tftp import pipeline

    install(monkeypatch)
    s = settings_with(monkeypatch, notifications_enabled="true")  # dry run
    _item(
        conn,
        _source(conn),
        "1",
        "Flock Safety ALPR license plate reader surveillance contract approved",
        hours_ago=0.5,
    )
    out = pipeline.process(conn, s, now=NOW)
    assert out.lanes == {"high_priority": 1}
    assert alerts.queue_alerts(conn, s, NOW).queued == 1
    sender = FakeSender()
    assert outbox.deliver(conn, s, NOW, sender).previewed == 1 and sender.calls == []


def test_evidence_refs_hidden_and_only_top_caveat(conn, settings):
    out = dict(AI_OUTPUT)
    out["factual_summary"] = "Council approved the deal (E1). Vendor confirmed [E1, E2]."
    out["limitations"] = ["One source only.", "Date inferred;"]
    make_event(conn, model="m", output=out)
    alerts.queue_alerts(conn, settings, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "Council approved the deal. Vendor confirmed." in text
    assert "(E1)" not in text and "[E1" not in text
    assert "⚠️ <i>One source only.</i>" in text and "Date inferred" not in text  # top caveat only


def test_late_alerts_are_flagged(conn, settings):
    make_event(conn)
    alerts.queue_alerts(conn, settings, NOW + timedelta(hours=2, minutes=30))
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "⏳ <b>Late:</b> found 3 h ago" in text


def test_very_old_posts_flagged_by_post_age(conn, settings):
    make_event(conn)
    alerts.queue_alerts(conn, settings, NOW + timedelta(hours=9))
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "⏳ <b>Late:</b> posted 10 h ago" in text


def test_prompt_alerts_not_flagged(conn, settings):
    make_event(conn)
    alerts.queue_alerts(conn, settings, NOW)
    assert (
        "Late" not in conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    )


def test_cross_feed_line(conn, settings):
    make_event(conn, model="m", output={**AI_OUTPUT, "cross_feed_x": ["@EFF", "@404mediaco"]})
    alerts.queue_alerts(conn, settings, NOW)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "📣 On X this week: @EFF, @404mediaco" in text

"""Processing pipeline tests: screening, freshness gates, AI gating and fallbacks."""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.helpers import AI_ENV, NOW, claude_message, install, install_claude, settings_with
from tests.test_ai import assessment
from tftp import events, pipeline
from tftp.dates import DateStatus
from tftp.items import NormalizedItem
from tftp.screening import default_screener
from tftp.store import persist_items

pytestmark = pytest.mark.db


def _source(conn, key="rss:council", source_type="rss", provenance="official"):
    conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min, enabled, provenance) "
        "VALUES (%s, %s, %s, 15, true, %s)",
        (key, source_type, key, provenance),
    )
    conn.commit()
    return conn.execute("SELECT * FROM sources WHERE key = %s", (key,)).fetchone()


def _item(conn, source, ext, title, *, hours_ago=1.0, status=DateStatus.VERIFIED, summary=None):
    item = NormalizedItem(
        external_id=ext,
        title=title,
        url=f"https://example.gov/{source['key'].replace(':', '-')}/{ext}",
        publisher="Example",
        summary=summary,
        published_at=NOW - timedelta(hours=hours_ago) if status != DateStatus.UNKNOWN else None,
        date_status=status,
    )
    persist_items(conn, source, [item], NOW)
    conn.commit()


def _ai_mock(monkeypatch, assess_body=None, relevant=True):
    install(monkeypatch)

    def respond(body):
        if body["model"] == "screen-model":
            verdict = {"relevant": relevant, "reason": "about Flock"}
            return 200, claude_message(verdict, tokens=(100, 10), model="screen-model")
        return 200, claude_message(assess_body or assessment())

    return install_claude(monkeypatch, respond)


def _assessment_rows(conn):
    return conn.execute("SELECT * FROM assessments ORDER BY id").fetchall()


def test_off_topic_item_screened_out_without_ai(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "City council approves new park benches")
    out = pipeline.process(conn, s, now=NOW)
    assert out.screened_out == 1 and mock.requests == []
    row = conn.execute("SELECT status, reject_reason FROM source_items").fetchone()
    assert row["status"] == "screened_out"


def test_deterministic_without_ai_never_breaks(conn, monkeypatch):
    install(monkeypatch)
    s = settings_with(monkeypatch)
    _item(conn, _source(conn), "1", "Council approves Flock Safety ALPR contract", hours_ago=0.5)
    out = pipeline.process(conn, s, now=NOW)
    assert out.assessed_deterministic == 1
    (row,) = _assessment_rows(conn)
    assert row["model"] is None and row["prompt_version"] == pipeline.DETERMINISTIC_VERSION
    assert row["lane"] != "breaking"
    assert conn.execute("SELECT status FROM source_items").fetchone()["status"] == "assessed"


def test_fresh_official_item_with_ai_can_break(conn, monkeypatch):
    quote = [{"evidence_id": "E1", "quote": "approves Flock Safety ALPR contract"}]
    mock = _ai_mock(monkeypatch, assessment(supporting_quotes=quote))
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Council approves Flock Safety ALPR contract", hours_ago=0.5)
    out = pipeline.process(conn, s, now=NOW)
    assert out.assessed_ai == 1 and len(mock.requests) == 2
    (row,) = _assessment_rows(conn)
    assert row["lane"] == "breaking"
    assert row["score_freshness"] == 20
    evidence = conn.execute("SELECT excerpt FROM evidence").fetchone()
    assert evidence["excerpt"] == "approves Flock Safety ALPR contract"
    event = conn.execute("SELECT * FROM events").fetchone()
    assert event["status"] == "awarded" and event["entities"] == ["flock"]


def test_muckrock_requests_never_break(conn, monkeypatch):
    quote = [{"evidence_id": "E1", "quote": "approves Flock Safety ALPR contract"}]
    _ai_mock(monkeypatch, assessment(supporting_quotes=quote))
    s = settings_with(monkeypatch, **AI_ENV)
    src = _source(
        conn, key="muckrock_api:records", source_type="muckrock_api", provenance="primary"
    )
    _item(conn, src, "1", "Council approves Flock Safety ALPR contract", hours_ago=0.5)
    pipeline.process(conn, s, now=NOW)
    (row,) = _assessment_rows(conn)
    assert row["lane"] != "breaking"


def test_unverifiable_quote_lowers_evidence_below_breaking(conn, monkeypatch):
    _ai_mock(monkeypatch)  # quote not present in the stored title/excerpt
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Council approves Flock Safety ALPR contract", hours_ago=0.5)
    pipeline.process(conn, s, now=NOW)
    (row,) = _assessment_rows(conn)
    assert row["score_evidence"] == 10 and row["lane"] == "high_priority"
    assert row["output"]["dropped_references"]


def test_stale_item_cannot_break_even_with_perfect_ai_scores(conn, monkeypatch):
    perfect = assessment(
        scores={"relevance": 25, "novelty": 20, "evidence": 20, "impact": 10, "opportunity": 5}
    )
    _ai_mock(monkeypatch, perfect)
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Flock Safety ALPR contract approved", hours_ago=72)
    pipeline.process(conn, s, now=NOW)
    (row,) = _assessment_rows(conn)
    assert row["lane"] not in ("breaking", "high_priority")


def test_undated_item_cannot_break(conn, monkeypatch):
    _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Flock Safety ALPR contract", status=DateStatus.UNKNOWN)
    pipeline.process(conn, s, now=NOW)
    assert _assessment_rows(conn)[0]["lane"] != "breaking"


def test_x_content_not_sent_to_ai_without_approval(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV)
    src = _source(conn, key="x:EFF", source_type="x_account", provenance="commentary")
    _item(conn, src, "1", "New Flock Safety cameras found in city park", hours_ago=0.2)
    out = pipeline.process(conn, s, now=NOW)
    assert mock.requests == []
    assert out.assessed_deterministic == 1


def test_x_content_sent_when_approved(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV, x_content_to_ai_enabled="true")
    src = _source(conn, key="x:EFF", source_type="x_account", provenance="commentary")
    _item(conn, src, "1", "New Flock Safety cameras found in city park", hours_ago=0.2)
    pipeline.process(conn, s, now=NOW)
    assert len(mock.requests) == 2


def test_ai_screen_rejects(conn, monkeypatch):
    mock = _ai_mock(monkeypatch, relevant=False)
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Flock of geese closes surveillance road", hours_ago=0.5)
    out = pipeline.process(conn, s, now=NOW)
    assert out.screened_out == 1 and len(mock.requests) == 1
    assert _assessment_rows(conn) == []


def test_budget_stop_falls_back_for_rest_of_run(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV, budget_anthropic_daily="0.000001")
    src = _source(conn)
    _item(conn, src, "1", "Flock Safety ALPR contract one", hours_ago=0.5)
    _item(conn, src, "2", "Palantir surveillance deal two", hours_ago=0.5)
    out = pipeline.process(conn, s, now=NOW)
    assert out.budget_stopped is True
    assert out.assessed_deterministic == 2 and mock.requests == []
    keys = [r["key"] for r in conn.execute("SELECT key FROM app_settings")]
    assert "budget_exhausted:anthropic:daily" in keys


def test_ai_error_falls_back_and_continues(conn, monkeypatch):
    install(monkeypatch)
    err = {"type": "error", "error": {"type": "api_error", "message": "boom"}}
    install_claude(monkeypatch, lambda body: (500, err))
    s = settings_with(monkeypatch, **AI_ENV)
    _item(conn, _source(conn), "1", "Flock Safety ALPR contract", hours_ago=0.5)
    out = pipeline.process(conn, s, now=NOW)
    assert out.ai_errors == 1 and out.assessed_deterministic == 1
    assert "ai_error" in _assessment_rows(conn)[0]["output"]


def test_stale_claims_recovered(conn, monkeypatch):
    install(monkeypatch)
    s = settings_with(monkeypatch)
    _item(conn, _source(conn), "1", "Flock Safety ALPR contract", hours_ago=0.5)
    conn.execute(
        "UPDATE source_items SET status = 'processing', claimed_at = now() - interval '1 hour'"
    )
    conn.commit()
    out = pipeline.process(conn, s, now=NOW)
    assert out.processed == 1


def test_items_cluster_and_material_follow_up_bumps_version(conn, monkeypatch):
    install(monkeypatch)
    src = _source(conn)
    _item(conn, src, "1", "Flock Safety ALPR contract SOL-2026-0042 proposed", hours_ago=2)
    _item(conn, src, "2", "Update on Flock Safety contract SOL-2026-0042", hours_ago=1)
    first, second = conn.execute("SELECT * FROM source_items ORDER BY id").fetchall()
    kw = {"entities": ["flock"], "jurisdiction": None, "now": NOW}
    a = events.match_or_create(conn, first, title=first["title"], status="proposed", **kw)
    b = events.match_or_create(conn, second, title=second["title"], status="awarded", **kw)
    assert a.created and not b.created
    assert b.event_id == a.event_id
    assert b.material_change and b.version == 2
    c = events.match_or_create(conn, second, title=second["title"], status="proposed", **kw)
    assert not c.material_change and c.version == 2  # moving backwards is not material


def test_similar_titles_same_entity_cluster(conn, monkeypatch):
    install(monkeypatch)
    src = _source(conn)
    other = _source(conn, key="rss:news", provenance="secondary")
    _item(conn, src, "1", "Austin council votes to end Flock camera program")
    _item(conn, other, "2", "Austin ends Flock camera program after council votes")
    rows = conn.execute("SELECT * FROM source_items ORDER BY id").fetchall()
    kw = {"entities": ["flock"], "status": "other", "jurisdiction": None, "now": NOW}
    a = events.match_or_create(conn, rows[0], title=rows[0]["title"], **kw)
    b = events.match_or_create(conn, rows[1], title=rows[1]["title"], **kw)
    assert a.event_id == b.event_id


def test_muckrock_requests_to_different_agencies_stay_separate(conn, monkeypatch):
    install(monkeypatch)
    src = _source(conn, key="muckrock_api:records", source_type="muckrock_api")
    _item(conn, src, "1", "Records request (Healdsburg PD): Flock Safety ALPR audit logs")
    _item(conn, src, "2", "Records request (Santa Rosa PD): Flock Safety ALPR audit logs")
    rows = [
        dict(r, source_type="muckrock_api")
        for r in conn.execute("SELECT * FROM source_items ORDER BY id").fetchall()
    ]
    kw = {"entities": ["flock"], "status": "other", "jurisdiction": None, "now": NOW}
    a = events.match_or_create(conn, rows[0], title=rows[0]["title"], **kw)
    b = events.match_or_create(conn, rows[1], title=rows[1]["title"], **kw)
    assert a.event_id != b.event_id


def test_unrelated_titles_do_not_cluster(conn, monkeypatch):
    install(monkeypatch)
    src = _source(conn)
    _item(conn, src, "1", "Austin council votes to end Flock camera program")
    _item(conn, src, "2", "Flock Safety raises new funding round")
    rows = conn.execute("SELECT * FROM source_items ORDER BY id").fetchall()
    kw = {"entities": ["flock"], "status": "other", "jurisdiction": None, "now": NOW}
    a = events.match_or_create(conn, rows[0], title=rows[0]["title"], **kw)
    b = events.match_or_create(conn, rows[1], title=rows[1]["title"], **kw)
    assert a.event_id != b.event_id


def test_is_material():
    assert events.is_material("proposed", "awarded")
    assert events.is_material("filed", "ruled")
    assert not events.is_material("awarded", "proposed")
    assert not events.is_material("announced", "awarded")


def test_screener_entities_and_weak_topics():
    scr = default_screener()
    assert scr.screen("Palantir wins ICE deal").entities == ["palantir"]
    weak = scr.screen("City awards paving contract")
    assert weak.topics == ["contracts"] and not weak.passes
    assert scr.screen("License plate readers installed downtown").passes
    assert not scr.screen("A flock of birds").passes


def test_claude_screens_x_posts_the_keywords_miss(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV, x_content_to_ai_enabled="true")
    src = _source(conn, key="x:jsrailton", source_type="x_account", provenance="commentary")
    _item(conn, src, "1", "Opposition leader's phone infected without a click", hours_ago=0.2)
    out = pipeline.process(conn, s, now=NOW)
    assert mock.requests[0]["model"] == "screen-model"
    assert out.screened_out == 0


def test_keyword_miss_still_dropped_when_claude_cannot_judge(conn, monkeypatch):
    mock = _ai_mock(monkeypatch)
    s = settings_with(monkeypatch, **AI_ENV, x_content_to_ai_enabled="true")
    src = _source(conn, key="x:jsrailton", source_type="x_account", provenance="commentary")
    # Too old to be worth an AI call: must not become a deterministic alert.
    _item(conn, src, "1", "Opposition leader's phone infected without a click", hours_ago=24 * 30)
    out = pipeline.process(conn, s, now=NOW)
    assert mock.requests == [] and out.screened_out == 1


def test_spyware_terms_pass_keyword_filter():
    assert default_screener().screen("Paragon spyware found on phone", None).passes


def test_x_thread_posts_become_one_event(conn):
    def post(ext, author="111", conv="900"):
        return {
            "source_type": "x_account",
            "external_id": ext,
            "url_hash": f"h{ext}",
            "raw": {"author_id": author, "conversation_id": conv},
        }

    kw = {"entities": [], "status": "other", "jurisdiction": None, "now": NOW}
    a = events.match_or_create(conn, post("900"), title="Paragon spyware found on phone", **kw)
    b = events.match_or_create(conn, post("901"), title="Forensics confirm it", **kw)
    c = events.match_or_create(conn, post("902", author="222"), title="Reply by someone", **kw)
    assert a.event_id == b.event_id and not b.created and not b.material_change
    assert c.event_id != a.event_id  # other people's replies are not merged into the thread
    assert "xthread:111:900" in events.dedupe_keys(post("903"))


def test_cross_feed_boost_when_x_accounts_discussed_the_company(conn, monkeypatch):
    install(monkeypatch)
    s = settings_with(monkeypatch)
    x_src = _source(conn, key="x_account:EFF", source_type="x_account", provenance="unknown")
    post = NormalizedItem(
        external_id="555",
        title="Flock Safety cameras are spreading again",
        url="https://x.com/i/web/status/555",
        author="@EFF",
        published_at=NOW - timedelta(hours=2),
        date_status=DateStatus.VERIFIED,
    )
    persist_items(conn, x_src, [post], NOW)
    conn.commit()
    pipeline.process(conn, s, now=NOW)
    _item(conn, _source(conn), "c1", "Council approves Flock Safety ALPR contract")
    pipeline.process(conn, s, now=NOW)
    row = _assessment_rows(conn)[-1]
    assert row["output"]["cross_feed_x"] == ["@EFF"]
    assert row["score_opportunity"] == 5


def test_no_boost_without_x_chatter(conn, monkeypatch):
    install(monkeypatch)
    s = settings_with(monkeypatch)
    _item(conn, _source(conn), "c1", "Council approves Flock Safety ALPR contract")
    pipeline.process(conn, s, now=NOW)
    assert "cross_feed_x" not in _assessment_rows(conn)[-1]["output"]

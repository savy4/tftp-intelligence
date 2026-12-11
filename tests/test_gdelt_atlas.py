"""GDELT news search adapter and Atlas of Surveillance reference data. No network."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.helpers import NOW, install, settings_with
from tests.test_alerts import AI_OUTPUT, make_event
from tftp import alerts, atlas
from tftp.adapters import gdelt
from tftp.adapters.base import AdapterError
from tftp.dates import DateStatus

CONFIG = {"terms": ["license plate reader", "ShotSpotter"], "max_detail_fetches": 2, "pause_sec": 0}

ARTICLES = {
    "articles": [
        {
            "url": "https://localpaper.example/news/council-flock?utm_source=x",
            "title": "Council weighs Flock license plate reader deal",
            "seendate": "20261210T113000Z",
            "domain": "localpaper.example",
            "language": "English",
            "sourcecountry": "United States",
        },
        {  # same article, tracking parameter differs
            "url": "https://localpaper.example/news/council-flock",
            "title": "dup",
            "domain": "localpaper.example",
        },
        {"url": "https://aggregator.example/a", "title": "Reprint", "domain": "aggregator.example"},
        {"url": "https://tv.example/shotspotter", "title": "ShotSpotter expands", "domain": "tv"},
        {"url": "javascript:alert(1)", "title": "bad"},
    ]
}

PAGE = """<html><head><title>Council weighs Flock license plate reader deal | Local Paper</title>
<meta property="article:published_time" content="2026-12-10T10:15:00Z">
<meta property="og:site_name" content="Local Paper"></head><body>x</body></html>"""


def test_query_ors_terms_and_quotes_phrases():
    url = gdelt.gdelt_url(CONFIG)
    q = parse_qs(urlsplit(url).query)
    assert q["query"] == [
        '("license plate reader" OR ShotSpotter) sourcecountry:US sourcelang:english'
    ]
    assert q["mode"] == ["artlist"] and q["format"] == ["json"] and q["timespan"] == ["120min"]


def test_long_term_lists_split_under_gdelt_limit():
    terms = [f"surveillance term number {i}" for i in range(12)]
    groups = gdelt.term_groups({"terms": terms})
    assert len(groups) > 1 and sum(len(g) for g in groups) == 12
    for g in groups:
        assert len(gdelt.build_query(g, "US", "english")) <= 150


def test_query_needs_terms():
    with pytest.raises(AdapterError):
        gdelt.gdelt_url({"terms": []})


def test_parse_dedupes_and_excludes():
    arts = gdelt.parse_articles(json.dumps(ARTICLES).encode(), ["aggregator.example"])
    assert [a["url"] for a in arts] == [
        "https://localpaper.example/news/council-flock?utm_source=x",
        "https://tv.example/shotspotter",
    ]
    assert gdelt.parse_articles(b"") == []
    with pytest.raises(AdapterError):
        gdelt.parse_articles(b"Please limit requests to one every 5 seconds")


def test_collect_reads_dates_from_article_pages_not_gdelt(monkeypatch):
    mock = install(monkeypatch)
    mock.add(gdelt.GDELT_DOC_URL, lambda r: httpx.Response(200, json=ARTICLES))
    mock.add("https://localpaper.example/", lambda r: httpx.Response(200, text=PAGE))
    mock.add("https://tv.example/", lambda r: httpx.Response(500))
    settings = settings_with(monkeypatch)
    source = {"config": {**CONFIG, "exclude_domains": ["aggregator.example"]}}
    items = gdelt._collect(None, source, {}, NOW, settings)
    assert len(items) == 2
    dated, undated = items
    assert dated.published_at is not None and dated.date_status == DateStatus.VERIFIED
    assert dated.published_at.hour == 10  # page metadata, not GDELT's 11:30 crawl time
    assert dated.raw["gdelt_seendate"] == "20261210T113000Z"
    assert undated.published_at is None and undated.date_status == DateStatus.UNKNOWN
    assert undated.title == "ShotSpotter expands"
    gdelt_calls = [c for c in mock.calls if str(c.url).startswith(gdelt.GDELT_DOC_URL)]
    assert len(gdelt_calls) == 1  # both short terms fit in one query


def test_rate_limit_on_later_query_keeps_earlier_results(monkeypatch):
    mock = install(monkeypatch)
    calls = {"n": 0}

    def respond(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=ARTICLES)
        return httpx.Response(429, text="Please limit requests to one every 5 seconds")

    mock.add(gdelt.GDELT_DOC_URL, respond)
    mock.add("https://localpaper.example/", lambda r: httpx.Response(200, text=PAGE))
    terms = [f"surveillance term number {i}" for i in range(12)]
    cursor: dict = {}
    source = {"config": {"terms": terms, "pause_sec": 0, "max_detail_fetches": 1}}
    items = gdelt._collect(None, source, cursor, NOW, settings_with(monkeypatch))
    assert len(items) == 1 and "partial_at" in cursor


# --------------------------------------------------------------------------- Atlas

CSV = "AOSNUMBER,City,County,State,Agency,Technology,Vendor\n" + "\n".join(
    [
        "1,Denver,Denver County,CO,Denver Police Department,Automated License Plate Readers,Flock",
        "2,Austin,Travis County,Texas,Austin Police Department,Face Recognition,Clearview AI",
    ]
    + [f"{i},Town{i},X County,OH,Town{i} Police,Drones,DJI" for i in range(3, 120)]
)


def test_parse_csv_maps_columns_and_states():
    rows = atlas.parse_csv(CSV)
    assert rows[1]["state"] == "TX" and rows[0]["vendor"] == "Flock"
    with pytest.raises(ValueError):
        atlas.parse_csv("a,b\n1,2\n")


def test_place_and_tech_detection():
    assert atlas.parse_place("Denver, Colorado") == ("denver", "CO")
    assert atlas.parse_place("City of Austin, TX") == ("austin", "TX")
    assert atlas.parse_place("Nationwide") is None
    assert atlas.detect_tech("Council approves Flock cameras") == "alpr"
    assert atlas.detect_tech("budget hearing") is None


@pytest.mark.db
def test_refresh_off_by_default_and_weekly(conn, monkeypatch):
    mock = install(monkeypatch)
    mock.add("https://atlasofsurveillance.org/", lambda r: httpx.Response(200, text=CSV))
    assert atlas.refresh(conn, settings_with(monkeypatch), NOW).skipped
    on = settings_with(monkeypatch, atlas_enabled="true")
    assert atlas.refresh(conn, on, NOW).rows == 119
    assert atlas.refresh(conn, on, NOW).skipped  # refreshed less than a week ago
    mock.add("https://atlasofsurveillance.org/", lambda r: httpx.Response(200, text="x,y\n"))
    bad = atlas.refresh(conn, on, NOW, force=True)
    assert (
        bad.error and conn.execute("SELECT count(*) AS n FROM atlas_entries").fetchone()["n"] == 119
    )  # a broken download keeps the old copy


@pytest.mark.db
def test_alert_shows_atlas_line(conn, monkeypatch):
    mock = install(monkeypatch)
    mock.add("https://atlasofsurveillance.org/", lambda r: httpx.Response(200, text=CSV))
    on = settings_with(monkeypatch, atlas_enabled="true")
    atlas.refresh(conn, on, NOW)
    out = {**AI_OUTPUT, "jurisdiction": "Denver, Colorado"}
    make_event(conn, model="m", output=out, title="Denver approves more Flock cameras")
    out2 = {**AI_OUTPUT, "jurisdiction": "Boise, Idaho"}
    make_event(
        conn, model="m", output=out2, title="Boise buys license plate readers", url="https://b.gov"
    )
    alerts.queue_alerts(conn, on, NOW)
    texts = [r["rendered_text"] for r in conn.execute("SELECT * FROM alerts ORDER BY id")]
    assert "📚 Atlas: Denver Police Department (Flock) already listed" in texts[0]
    assert "no Boise, ID listing for license plate readers yet" in texts[1]

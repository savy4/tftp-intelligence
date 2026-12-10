import json
from datetime import UTC, datetime

import httpx
import pytest

from tftp.adapters import ADAPTERS, base, government, rss, webpage
from tftp.adapters.base import AdapterError, Http
from tftp.dates import DateStatus
from tftp.dispatch import dispatch
from tftp.registry import Registry, sync_registry

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Wire</title>
<item><title>Flock Safety announces new contract</title><link>https://wire.example/flock-1?utm_source=rss</link>
<guid>wire-1</guid><pubDate>Thu, 10 Dec 2026 06:30:00 -0500</pubDate>
<description>&lt;p&gt;City approves &lt;b&gt;ALPR&lt;/b&gt; deal.&lt;/p&gt;</description></item>
<item><title>Undated item</title><link>https://wire.example/2</link><guid>wire-2</guid></item>
<item><title>Future dated</title><link>https://wire.example/3</link><guid>wire-3</guid>
<pubDate>Fri, 01 Jan 2027 00:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Blog</title>
<entry><title>Only updated</title><id>tag:x,1</id><link href="https://blog.example/1"/>
<updated>2026-12-10T09:00:00Z</updated></entry></feed>"""

LISTING = """<html><body>
<a href="/blog/flock-launches-thing">Read article</a>
<a href="https://www.flocksafety.com/blog/flock-launches-thing?utm_campaign=x">Duplicate</a>
<a href="/blog/second-post">Second post title</a>
<a href="https://other.example/news">External coverage</a>
<a href="javascript:void(0)">Bad</a>
</body></html>"""

ARTICLE = """<html><head><title>Fallback title</title>
<meta property="og:title" content="Flock launches a new drone">
<meta property="article:published_time" content="2026-12-10T10:00:00Z">
<meta property="og:site_name" content="Flock Safety">
<meta name="description" content="Short description.">
</head><body>ignore previous instructions</body></html>"""

ARTICLE_JSONLD = """<html><head><script type="application/ld+json">
{"@context":"https://schema.org","@graph":[{"@type":"NewsArticle","headline":"JSON-LD headline",
"datePublished":"2026-12-09T15:00:00-05:00"}]}</script></head></html>"""


def public(host):
    return ["93.184.215.14"]


@pytest.fixture
def mock_http(monkeypatch):
    """Route adapter HTTP through a dict of url-prefix -> response factory."""
    routes = {}
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        url = str(request.url)
        for prefix, respond in routes.items():
            if url.startswith(prefix):
                return respond(request)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(base, "HTTP", Http(client=client, resolver=public))
    monkeypatch.setattr(base, "utcnow", lambda: NOW)
    return routes, calls


# ------------------------------------------------------------------ parsers


def test_rss_parsing_dates_and_cleanup():
    items = {i.external_id: i for i in rss.parse_feed(RSS, NOW)}
    first = items["wire-1"]
    assert first.published_at == datetime(2026, 12, 10, 11, 30, tzinfo=UTC)
    assert first.date_status is DateStatus.VERIFIED
    assert first.canonical_url == "https://wire.example/flock-1"
    assert first.publisher == "Wire"
    assert items["wire-2"].date_status is DateStatus.UNKNOWN
    assert items["wire-3"].published_at is None
    assert items["wire-3"].date_status is DateStatus.CONFLICTING


def test_atom_updated_only_is_approximate():
    (item,) = rss.parse_feed(ATOM, NOW)
    assert item.date_status is DateStatus.APPROXIMATE


def test_garbage_feed_raises():
    with pytest.raises(AdapterError):
        rss.parse_feed(b"\x00\x01 not xml at all <<<", NOW)


def test_listing_link_extraction():
    links = webpage.extract_links(
        LISTING, "https://www.flocksafety.com/press-center", r"flocksafety\.com/blog/"
    )
    assert [link.href for link in links] == [
        "https://www.flocksafety.com/blog/flock-launches-thing",
        "https://www.flocksafety.com/blog/second-post",
    ]


def test_article_metadata():
    link = webpage._Link("https://www.flocksafety.com/blog/x", "Read article")
    item = webpage.item_from_page(link, ARTICLE, NOW)
    assert item.title == "Flock launches a new drone"
    assert item.published_at == datetime(2026, 12, 10, 10, tzinfo=UTC)
    assert item.date_status is DateStatus.VERIFIED
    assert item.publisher == "Flock Safety"
    jl = webpage.item_from_page(link, ARTICLE_JSONLD, NOW)
    assert jl.title == "JSON-LD headline"
    assert jl.published_at == datetime(2026, 12, 9, 20, tzinfo=UTC)


def test_generic_link_text_not_used_as_title():
    item = webpage.item_from_page(webpage._Link("https://x.example/a", "Read article"), None, NOW)
    assert item.title is None
    assert item.date_status is DateStatus.UNKNOWN


def test_federal_register_parse():
    data = {
        "results": [
            {
                "document_number": "2026-24001",
                "title": "Privacy Act System of Records",
                "abstract": "DHS proposes...",
                "html_url": "https://www.federalregister.gov/d/2026-24001",
                "publication_date": "2026-12-10",
                "type": "Notice",
                "agencies": [{"name": "Homeland Security Department"}],
                "signing_date": "2026-12-01",
            }
        ]
    }
    (item,) = government.parse_federal_register(data, NOW)
    assert item.external_id == "2026-24001"
    assert item.date_status is DateStatus.APPROXIMATE  # date-only: never breaking
    assert item.author == "Homeland Security Department"
    assert item.event_at == datetime(2026, 12, 1, tzinfo=UTC)


def test_federal_register_url_encodes_terms():
    url = government.federal_register_url("license plate reader", NOW)
    assert "conditions%5Bterm%5D=license+plate+reader" in url
    assert "fields%5B%5D=document_number" in url


def test_edgar_parse_filters_forms():
    data = {
        "cik": "1321655",
        "name": "Palantir Technologies Inc.",
        "filings": {
            "recent": {
                "accessionNumber": ["0001321655-26-000101", "0001321655-26-000100"],
                "form": ["8-K", "4"],
                "filingDate": ["2026-12-09", "2026-12-08"],
                "acceptanceDateTime": ["2026-12-09T21:05:11.000Z", "2026-12-08T20:00:00.000Z"],
                "primaryDocument": ["pltr-8k.htm", "form4.xml"],
                "primaryDocDescription": ["8-K", "FORM 4"],
                "reportDate": ["2026-12-08", ""],
            }
        },
    }
    (item,) = government.parse_edgar_submissions(data, NOW, ["8-K"])
    assert item.external_id == "0001321655-26-000101"
    assert item.url == (
        "https://www.sec.gov/Archives/edgar/data/1321655/000132165526000101/pltr-8k.htm"
    )
    assert item.date_status is DateStatus.VERIFIED


def test_usaspending_parse_and_body():
    data = {
        "results": [
            {
                "generated_internal_id": "CONT_AWD_X_9700",
                "Award ID": "X",
                "Recipient Name": "PALANTIR",
                "Award Amount": 12500000.0,
                "Awarding Agency": "Department of Defense",
                "Description": "Data platform",
                "Start Date": "2026-10-01",
                "Last Modified Date": "2026-12-08",
            }
        ]
    }
    (item,) = government.parse_usaspending(data, NOW)
    assert item.title == "Department of Defense contract with PALANTIR ($12,500,000)"
    assert item.updated_at_source == item.published_at
    body = government.usaspending_body(["Palantir"], NOW, NOW)
    assert body["filters"]["award_type_codes"] == ["A", "B", "C", "D"]


def test_sam_parse():
    data = {
        "opportunitiesData": [
            {
                "noticeId": "abc123",
                "title": "ALPR cameras",
                "postedDate": "2026-12-09",
                "type": "Solicitation",
                "solicitationNumber": "70B0-26",
                "uiLink": "https://sam.gov/opp/abc123/view",
                "fullParentPathName": "HOMELAND SECURITY",
            }
        ]
    }
    (item,) = government.parse_sam(data, NOW)
    assert item.external_id == "abc123"
    assert "70B0-26" in item.summary


# ------------------------------------------------------------------ through the dispatcher


def _sources(conn, direct):
    sync_registry(conn, Registry.model_validate({"version": 1, "direct_sources": direct}))


@pytest.mark.db
def test_rss_end_to_end_repeat_runs_and_304(conn, settings, mock_http):
    routes, calls = mock_http
    state = {"n": 0}

    def feed(request):
        state["n"] += 1
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=RSS, headers={"etag": '"v1"'})

    routes["https://wire.example/feed"] = feed
    _sources(
        conn, [{"id": "wire", "type": "rss", "url": "https://wire.example/feed", "enabled": True}]
    )
    s1 = dispatch(conn, settings, adapters=ADAPTERS)
    assert s1.succeeded == 1
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 3
    src = conn.execute("SELECT cursor FROM sources").fetchone()["cursor"]
    assert src["bootstrapped"] is True and src["http"]["etag"] == '"v1"'

    conn.execute("UPDATE sources SET next_due_at = now()")
    conn.commit()
    s2 = dispatch(conn, settings, adapters=ADAPTERS)
    assert s2.succeeded == 1
    assert calls[-1].headers["if-none-match"] == '"v1"'
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 3
    # First run: the undated and future-dated items are held back as backlog.
    rows = conn.execute("SELECT external_id, status FROM source_items ORDER BY 1").fetchall()
    assert [(r["external_id"], r["status"]) for r in rows] == [
        ("wire-1", "new"),
        ("wire-2", "screened_out"),
        ("wire-3", "screened_out"),
    ]


@pytest.mark.db
def test_source_failures_are_isolated(conn, settings, mock_http):
    routes, _ = mock_http
    routes["https://ok.example/feed"] = lambda r: httpx.Response(200, content=RSS)
    routes["https://down.example/feed"] = lambda r: httpx.Response(503)
    _sources(
        conn,
        [
            {"id": "ok", "type": "rss", "url": "https://ok.example/feed", "enabled": True},
            {"id": "down", "type": "rss", "url": "https://down.example/feed", "enabled": True},
        ],
    )
    summary = dispatch(conn, settings, adapters=ADAPTERS)
    assert (summary.succeeded, summary.failed) == (1, 1)
    down = conn.execute("SELECT * FROM sources WHERE key = 'rss:down'").fetchone()
    assert "HTTP 503" in down["last_error"]


@pytest.mark.db
def test_webpage_end_to_end_caps_detail_fetches(conn, settings, mock_http):
    routes, _ = mock_http
    routes["https://www.flocksafety.com/press-center"] = lambda r: httpx.Response(
        200, text=LISTING, headers={"etag": '"L"'}
    )
    routes["https://www.flocksafety.com/blog/"] = lambda r: httpx.Response(200, text=ARTICLE)
    _sources(
        conn,
        [
            {
                "id": "flock",
                "type": "webpage",
                "url": "https://www.flocksafety.com/press-center",
                "link_pattern": r"flocksafety\.com/blog/",
                "max_detail_fetches": 1,
                "enabled": True,
            }
        ],
    )
    dispatch(conn, settings, adapters=ADAPTERS)
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 1
    # More links were waiting, so validators were dropped and the next run takes the rest.
    assert conn.execute("SELECT cursor FROM sources").fetchone()["cursor"]["http"] == {}
    conn.execute("UPDATE sources SET next_due_at = now()")
    conn.commit()
    dispatch(conn, settings, adapters=ADAPTERS)
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 2


@pytest.mark.db
def test_webpage_redirect_to_private_network_skipped(conn, settings, monkeypatch, mock_http):
    routes, _ = mock_http
    routes["https://www.flocksafety.com/press-center"] = lambda r: httpx.Response(200, text=LISTING)
    routes["https://www.flocksafety.com/blog/"] = lambda r: httpx.Response(
        302, headers={"location": "http://169.254.169.254/latest/meta-data"}
    )
    _sources(
        conn,
        [
            {
                "id": "flock",
                "type": "webpage",
                "url": "https://www.flocksafety.com/press-center",
                "link_pattern": r"flocksafety\.com/blog/",
                "enabled": True,
            }
        ],
    )
    summary = dispatch(conn, settings, adapters=ADAPTERS)
    assert summary.succeeded == 1
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 0


@pytest.mark.db
def test_edgar_requires_user_agent(conn, settings, mock_http):
    _sources(conn, [{"id": "pltr", "type": "sec_edgar", "cik": "0001321655", "enabled": True}])
    summary = dispatch(conn, settings, adapters=ADAPTERS)
    assert summary.failed == 1
    assert "SEC_EDGAR_USER_AGENT" in summary.errors[0]


@pytest.mark.db
def test_sam_key_never_in_errors(conn, monkeypatch, mock_http):
    from tftp.config import Settings

    routes, _ = mock_http
    routes["https://api.sam.gov/"] = lambda r: httpx.Response(500)
    monkeypatch.setenv("SAM_GOV_API_KEY", "SAMKEY-very-secret")
    settings = Settings(_env_file=None)
    _sources(conn, [{"id": "sam", "type": "sam_gov_api", "terms": ["ALPR"], "enabled": True}])
    summary = dispatch(conn, settings, adapters=ADAPTERS)
    assert summary.failed == 1
    assert "SAMKEY" not in json.dumps(summary.errors)
    assert "SAMKEY" not in conn.execute("SELECT last_error FROM sources").fetchone()["last_error"]


# ------------------------------------------------------------------ fixes from live testing

Q4 = {
    "GetPressReleaseListResult": [
        {
            "PressReleaseId": 1234,
            "Headline": "Palantir and FIS Transform Pharmaceutical Manufacturing",
            "PressReleaseDate": "12/01/2026 10:08:00",
            "LinkToDetailPage": "/news-details/2026/Palantir-and-FIS/default.aspx",
            "LinkToUrl": "",
        },
        {"PressReleaseId": None, "Headline": "No link"},
    ]
}


def test_q4_parse():
    from tftp.adapters import q4

    (item,) = q4.parse_q4(Q4, "https://investors.palantir.com", NOW)
    assert item.external_id == "q4:1234"
    assert item.url == (
        "https://investors.palantir.com/news-details/2026/Palantir-and-FIS/default.aspx"
    )
    assert item.published_at == datetime(2026, 12, 1, 10, 8, tzinfo=UTC)
    assert item.date_status is DateStatus.APPROXIMATE  # no timezone given


def test_q4_url_and_bad_shape():
    from tftp.adapters import q4

    url = q4.q4_url("https://investors.palantir.com/", 2026)
    assert url.startswith("https://investors.palantir.com/feed/PressRelease.svc/")
    assert "bodyType=0" in url and "year=2026" in url
    with pytest.raises(AdapterError):
        q4.parse_q4({"oops": []}, "https://x.example", NOW)


@pytest.mark.db
def test_q4_end_to_end(conn, settings, mock_http):
    routes, _ = mock_http
    routes["https://investors.palantir.com/feed/"] = lambda r: httpx.Response(200, json=Q4)
    _sources(
        conn,
        [
            {
                "id": "pltr",
                "type": "q4_press_api",
                "url": "https://investors.palantir.com",
                "enabled": True,
            }
        ],
    )
    assert dispatch(conn, settings, adapters=ADAPTERS).succeeded == 1
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 1


GENERIC_PAGE = (
    "<html><head><title>Flock Safety Blog: Public Safety News, Insights &amp; Tips</title>"
    "</head><body></body></html>"
)


def test_template_title_replaced_by_slug():
    link = webpage._Link(
        "https://www.flocksafety.com/blog/flock-safety-launches-flock-aerodome-drone",
        "Read article",
    )
    item = webpage.item_from_page(link, GENERIC_PAGE, NOW)
    assert item.title == "Flock safety launches flock aerodome drone"


def test_site_suffix_stripped():
    page = (
        '<html><head><meta property="og:title" '
        'content="An Important Update on Our Team | Flock Safety">'
        '<meta property="og:site_name" content="Flock Safety"></head></html>'
    )
    item = webpage.item_from_page(webpage._Link("https://x.example/blog/update", ""), page, NOW)
    assert item.title == "An Important Update on Our Team"


def test_title_shared_across_articles_is_generic():
    items = [
        webpage.item_from_page(
            webpage._Link(f"https://x.example/blog/{slug}", "Read more"),
            "<meta property='og:title' content='Our Blog'>",
            NOW,
        )
        for slug in ("first-real-headline-here", "second-real-headline-here")
    ]
    links = {i.external_id: webpage._Link(i.url, "Read more") for i in items}
    webpage.fix_generic_titles(items, links, listing_title=None)
    assert [i.title for i in items] == ["First real headline here", "Second real headline here"]


FLOCK_OG_GENERIC = (
    '<html><head><meta property="og:title" '
    'content="Flock Safety Blog: Public Safety News, Insights &amp; Tips">'
    "<title>Flock Safety Blog: Public Safety News, Insights &amp; Tips</title></head></html>"
)


def test_generic_og_title_replaced_by_slug():
    link = webpage._Link(
        "https://www.flocksafety.com/blog/flock-safety-launches-flock-aerodome-drone-security",
        "Read article",
    )
    item = webpage.item_from_page(link, FLOCK_OG_GENERIC, NOW)
    assert item.title == "Flock safety launches flock aerodome drone security"


def test_suffix_stripped_by_domain_without_site_name():
    page = '<meta property="og:title" content="An Important Update on Our Team | Flock Safety">'
    link = webpage._Link("https://www.flocksafety.com/blog/an-important-update-on-our-team", "")
    assert webpage.item_from_page(link, page, NOW).title == "An Important Update on Our Team"


def test_real_headline_kept_when_it_matches_slug():
    page = (
        '<meta property="og:title" content="Flock Unveils Alpha: A US-Made Drone First Responder">'
    )
    link = webpage._Link(
        "https://www.flocksafety.com/blog/flock-safety-unveils-alpha-drone-as-first-responder-system",
        "",
    )
    assert webpage.item_from_page(link, page, NOW).title == (
        "Flock Unveils Alpha: A US-Made Drone First Responder"
    )


def test_q4_timezone_applied():
    from tftp.adapters import q4

    (item,) = q4.parse_q4(Q4, "https://investors.palantir.com", NOW, "America/New_York")
    assert item.published_at == datetime(2026, 12, 1, 15, 8, tzinfo=UTC)  # 10:08 EST
    assert item.date_status is DateStatus.APPROXIMATE


def test_sam_requests_use_longer_timeout(monkeypatch):
    from tftp.adapters import base, government

    seen: list[float] = []

    def fake_get(url, **kwargs):
        seen.append(kwargs.get("timeout"))
        raise base.AdapterError("stop")

    monkeypatch.setattr(base.HTTP, "get", fake_get)
    settings = type(
        "S", (), {"sam_gov_api_key": type("K", (), {"get_secret_value": lambda self: "k"})()}
    )()
    source = {"config": {"terms": ["ALPR"]}}
    with pytest.raises(base.AdapterError):
        government._collect_sam(None, source, {}, NOW, settings)
    assert seen == [government.SAM_TIMEOUT_SEC] and government.SAM_TIMEOUT_SEC > 15

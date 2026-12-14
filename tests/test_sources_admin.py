"""Dashboard source and keyword management: edits survive the YAML sync, safety rules."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from tests.helpers import NOW, X_ENV, install, settings_with
from tests.test_adapters import RSS
from tests.web_support import JASON, MATT, csrf, sign_in
from tftp import source_admin as sa
from tftp.registry import load_registry, sync_registry
from tftp.screening import apply_overrides, default_screener, screener_for

ADMIN = sa.Actor("@matt", "admin")
EDITOR = sa.Actor("@jason", "editor")


@pytest.fixture
def synced(conn):
    sync_registry(conn, load_registry())
    conn.commit()
    return conn


def _src(conn, key):
    return conn.execute("SELECT * FROM sources WHERE key = %s", (key,)).fetchone()


def test_dashboard_edits_survive_the_yaml_sync(synced):
    conn = synced
    sa.edit_field(conn, "legistar_api:legistar_councils", "interval_min", "240", EDITOR)
    sa.edit_list(conn, "legistar_api:legistar_councils", "clients", "seattle\noakland\n", EDITOR)
    sa.edit_field(conn, "rss:media_404", "enabled", "false", EDITOR)
    conn.commit()
    sync_registry(conn, load_registry())  # every run does this
    leg = _src(conn, "legistar_api:legistar_councils")
    assert leg["interval_min"] == 240
    assert leg["config"]["clients"] == ["seattle", "oakland"]
    assert "flock" in leg["config"]["terms"]  # untouched YAML list still applies
    assert _src(conn, "rss:media_404")["enabled"] is False
    hist = [r["key"] for r in conn.execute("SELECT key FROM settings_history")]
    assert "source:legistar_api:legistar_councils:clients" in hist


def test_display_names_come_from_yaml_and_dashboard_edits_stick(synced):
    conn = synced
    assert _src(conn, "rss:eff_updates")["name"] == "Electronic Frontier Foundation"
    assert _src(conn, "x:bennjordan")["name"] == "@bennjordan"  # no YAML name: the handle
    sa.edit_field(conn, "rss:eff_updates", "name", "  EFF updates  ", EDITOR)
    with pytest.raises(sa.SourceError, match="display name"):
        sa.edit_field(conn, "rss:media_404", "name", "x", EDITOR)
    conn.commit()
    sync_registry(conn, load_registry())
    assert _src(conn, "rss:eff_updates")["name"] == "EFF updates"
    key = sa.add_direct(
        conn,
        EDITOR,
        "rss",
        "eff_deeplinks",
        "https://www.eff.org/rss/deeplinks.xml",
        display_name="EFF Deeplinks",
    )
    assert _src(conn, key)["name"] == "EFF Deeplinks"


def test_x_accounts_need_admin_and_an_id_to_turn_on(synced):
    conn = synced
    key = conn.execute(
        "SELECT key FROM sources WHERE source_type = 'x_account' AND NOT enabled "
        "AND external_id IS NOT NULL LIMIT 1"
    ).fetchone()
    if key:
        with pytest.raises(sa.SourceError, match="only admins"):
            sa.edit_field(conn, key["key"], "enabled", "true", EDITOR)
        sa.edit_field(conn, key["key"], "enabled", "true", ADMIN)
    new = sa.add_x_account(conn, ADMIN, "@SomeWatchdog")
    with pytest.raises(sa.SourceError, match="X ID first"):
        sa.edit_field(conn, new, "enabled", "true", ADMIN)
    with pytest.raises(sa.SourceError, match="only admins"):
        sa.add_x_account(conn, EDITOR, "another")
    # Editors may always switch an X account off.
    on = conn.execute(
        "SELECT key FROM sources WHERE source_type = 'x_account' AND enabled LIMIT 1"
    ).fetchone()
    sa.edit_field(conn, on["key"], "enabled", "false", EDITOR)


def test_added_feed_stays_off_until_a_test_finds_items(synced, monkeypatch):
    conn = synced
    key = sa.add_direct(conn, EDITOR, "rss", "wire_feed", "https://wire.example/feed", "flock")
    assert _src(conn, key)["enabled"] is False
    with pytest.raises(sa.SourceError, match="test"):
        sa.edit_field(conn, key, "enabled", "true", EDITOR)
    mock = install(monkeypatch)
    mock.add("https://wire.example/feed", lambda r: httpx.Response(200, content=RSS))
    s = settings_with(monkeypatch)
    result = sa.run_test(conn, s, key, EDITOR)
    assert result["ok"] and result["items"] > 0 and result["rows"][0]["title"]
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 0
    sa.edit_field(conn, key, "enabled", "true", EDITOR, now=NOW)
    # The YAML sync leaves dashboard sources alone.
    sync_registry(conn, load_registry())
    row = _src(conn, key)
    assert row["enabled"] and row["in_registry"] and row["origin"] == "dashboard"


def test_stale_or_failed_tests_do_not_unlock(synced):
    conn = synced
    key = sa.add_direct(conn, EDITOR, "rss", "old_feed", "https://old.example/rss")
    old = {"at": (NOW - timedelta(days=8)).isoformat(), "ok": True, "items": 3}
    conn.execute("UPDATE sources SET last_test = %s::jsonb WHERE key = %s", (json.dumps(old), key))
    with pytest.raises(sa.SourceError):
        sa.edit_field(conn, key, "enabled", "true", EDITOR, now=NOW)


@pytest.mark.parametrize(
    ("kind", "sid", "url", "pattern", "match"),
    [
        ("rss", "ok_name", "ftp://x.example/feed", "", "http"),
        ("rss", "Bad Name", "https://x.example/feed", "", "short name"),
        ("webpage", "page", "https://x.example/news", "", "link pattern"),
        ("webpage", "page", "https://x.example/news", "([", "valid pattern"),
        ("sec_edgar", "x", "https://x.example", "", "only RSS"),
    ],
)
def test_add_direct_validation(conn, kind, sid, url, pattern, match):
    with pytest.raises(sa.SourceError, match=match):
        sa.add_direct(conn, EDITOR, kind, sid, url, link_pattern=pattern)


def test_list_validation(synced):
    with pytest.raises(sa.SourceError, match="Legistar"):
        sa.edit_list(synced, "legistar_api:legistar_councils", "clients", "Not A City!", EDITOR)
    with pytest.raises(sa.SourceError, match="at least one"):
        sa.edit_list(synced, "legistar_api:legistar_councils", "terms", "  \n", EDITOR)
    with pytest.raises(sa.SourceError, match="isn't a list"):
        sa.edit_list(synced, "legistar_api:legistar_councils", "lookback_days", "3", EDITOR)


def test_paid_x_lookup_is_admin_only_and_budgeted(synced, monkeypatch):
    conn = synced
    key = sa.add_x_account(conn, ADMIN, "NewWatchdog")
    s = settings_with(monkeypatch, **X_ENV, budget_x_daily="1.00")
    with pytest.raises(sa.SourceError, match="only admins"):
        sa.lookup_x_id(conn, s, key, EDITOR)
    mock = install(monkeypatch)
    body = {"data": [{"id": "1234567890123456789", "username": "NewWatchdog"}]}
    mock.add("https://api.x.com/2/users/by", lambda r: httpx.Response(200, json=body))
    assert sa.lookup_x_id(conn, s, key, ADMIN) == "1234567890123456789"
    usage = conn.execute("SELECT provider, status FROM provider_usage").fetchall()
    assert [(u["provider"], u["status"]) for u in usage] == [("x", "final")]
    sa.edit_field(conn, key, "enabled", "true", ADMIN)
    assert _src(conn, key)["enabled"]


def test_keyword_edits_apply_over_yaml(conn):
    sa.edit_topic(conn, EDITOR, "topic", "spyware", "pegasus\nparagon\n")
    sa.edit_topic(conn, EDITOR, "entity", "anduril", "anduril\nlattice os")
    sa.edit_topic(conn, EDITOR, "topic", "contracts", "", weak=True)  # switch off
    conn.commit()
    scr = screener_for(conn)
    assert scr.screen("Anduril wins deal").entities == ["anduril"]
    assert scr.screen("Paragon found on phones").passes
    assert not scr.screen("NSO Group sued").passes  # removed from spyware here
    assert "contracts" not in scr.config.topics
    groups = sa.topic_groups(conn)
    spy = next(g for g in groups["topic"] if g["name"] == "spyware")
    assert spy["terms"] == ["pegasus", "paragon"] and spy["edited_by"] == "@jason"
    with pytest.raises(sa.SourceError):
        sa.edit_topic(conn, EDITOR, "topic", "Bad Name", "x y")


def test_no_overrides_means_yaml_screener(conn):
    assert screener_for(conn) is default_screener()
    base = default_screener().config
    assert apply_overrides(base, []).topics == base.topics


# --- through the web app -------------------------------------------------------------


def test_web_source_pages_and_edits(web):
    sync_registry(web.conn, load_registry())
    web.conn.commit()
    sign_in(web, MATT)
    token = csrf(web)
    listing = web.client.get("/sources").text
    assert 'href="/sources/legistar_api%3Alegistar_councils"' in listing
    assert "Electronic Frontier Foundation" in listing and "rss:eff_updates" in listing
    page = web.client.get("/sources/legistar_api:legistar_councils")
    assert page.status_code == 200 and "seattle" in page.text and "Test now" in page.text
    r = web.client.post(
        "/sources/legistar_api:legistar_councils/list/clients",
        data={"terms": "seattle\ndenver", "csrf": token},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("?saved=1")
    r = web.client.post(
        "/sources/legistar_api:legistar_councils/fields",
        data={"enabled": "true", "interval_min": "3", "priority": "70", "csrf": token},
    )
    assert "interval must be" in r.text
    assert web.client.get("/sources/nope:nothing").status_code == 404


def test_web_add_feed_and_keywords(web):
    web.conn.execute(
        "INSERT INTO dashboard_users (telegram_username, role, added_by) "
        "VALUES ('jasonr', 'editor', 'test')"
    )
    web.conn.commit()
    sign_in(web, JASON)
    token = csrf(web)
    new_page = web.client.get("/sources/new").text
    assert "Add RSS feed" in new_page and "X account (admins)" not in new_page
    r = web.client.post(
        "/sources/new",
        data={
            "kind": "rss",
            "source_id": "wire",
            "url": "https://wire.example/feed",
            "interval_min": "60",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == "/sources/rss%3Awire?saved=1"
    r = web.client.post("/sources/new", data={"kind": "x_account", "handle": "x", "csrf": token})
    assert "only admins" in r.text
    r = web.client.post(
        "/keywords",
        data={
            "kind": "topic",
            "name": "drones",
            "terms": "drone as first responder\nDFR",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/keywords?saved=drones")
    assert "drone as first responder" in web.client.get("/keywords").text
    assert "topic:drones" in web.client.get("/changes").text.replace(" ", "")

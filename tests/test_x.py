"""X adapter tests. All HTTP is mocked; nothing reaches api.x.com."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.helpers import NOW, X_ENV, install, settings_with
from tftp import budget
from tftp.adapters import x
from tftp.adapters.base import AdapterError
from tftp.dispatch import AdapterSkippedError, dispatch

pytestmark = pytest.mark.db

TIMELINE = "https://api.x.com/2/users/111/tweets"
SEARCH = "https://api.x.com/2/tweets/search/recent"


def _post(pid: int, minutes_ago: int = 10, text: str | None = None, refs=None) -> dict:
    post = {
        "id": str(pid),
        "text": text or f"Flock Safety camera contract news {pid}",
        "author_id": "111",
        "created_at": (NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "lang": "en",
    }
    if refs:
        post["referenced_tweets"] = [{"type": r, "id": "1"} for r in refs]
    return post


def _page(posts, next_token=None):
    meta = {"result_count": len(posts)}
    if posts:
        meta["newest_id"] = max(p["id"] for p in posts)
    if next_token:
        meta["next_token"] = next_token
    body = {"meta": meta}
    if posts:
        body["data"] = posts
    return httpx.Response(200, content=json.dumps(body).encode())


def _source(conn, key="x:EFF", source_type="x_account", cursor=None, **cols):
    cols = {"handle": "EFF", "external_id": "111", **cols}
    names = ", ".join(cols)
    marks = ", ".join(["%s"] * len(cols))
    conn.execute(
        f"INSERT INTO sources (key, source_type, name, interval_min, enabled, cursor, {names}) "
        f"VALUES (%s, %s, %s, 15, true, %s, {marks})",
        (key, source_type, key, json.dumps(cursor or {}), *cols.values()),
    )
    conn.commit()
    return _reload(conn, key)


def _reload(conn, key):
    return conn.execute("SELECT * FROM sources WHERE key = %s", (key,)).fetchone()


def _params(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}


def _x_settings(monkeypatch, **extra):
    return settings_with(monkeypatch, **X_ENV, **extra)


def test_disabled_x_is_skipped_without_requests(conn, monkeypatch):
    mock = install(monkeypatch)
    s = settings_with(monkeypatch)
    src = _source(conn)
    with pytest.raises(AdapterSkippedError):
        x.timeline_adapter(conn, src, s)
    assert mock.calls == []


def test_dispatch_records_skip_and_does_not_count_failure(conn, monkeypatch):
    install(monkeypatch)
    s = settings_with(monkeypatch)
    _source(conn)
    summary = dispatch(conn, s)
    assert summary.skipped == 1 and summary.failed == 0
    assert _reload(conn, "x:EFF")["failure_count"] == 0


def test_bootstrap_one_small_page_backlog_not_new(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    mock.add(TIMELINE, lambda r: _page([_post(5, 10), _post(4, 60 * 30)], next_token="T2"))
    src = _source(conn)
    result = x.timeline_adapter(conn, src, s)
    assert len(mock.calls) == 1  # bootstrap never pages
    params = _params(mock.calls[0])
    assert params["max_results"] == "10"
    assert "expansions" not in params
    assert params["exclude"] == "retweets"
    assert "since_id" not in params
    assert result.items_seen == 2
    assert result.items_rejected == 1  # the 30-hour-old post is stored as backlog
    statuses = dict(
        (r["external_id"], r["status"])
        for r in conn.execute("SELECT external_id, status FROM source_items")
    )
    assert statuses == {"5": "new", "4": "screened_out"}
    assert result.partial is False
    assert result.cursor == {"since_id": "5"}
    row = conn.execute("SELECT * FROM source_items WHERE external_id = '5'").fetchone()
    assert row["canonical_url"] == "https://x.com/i/web/status/5"
    assert row["author"] == "@EFF"
    cost = conn.execute("SELECT sum(estimated_cost_usd) AS c FROM provider_usage").fetchone()["c"]
    assert cost == Decimal("0.010")  # 2 posts, not the 10 reserved


def test_zero_new_posts(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    mock.add(TIMELINE, lambda r: _page([]))
    src = _source(conn, cursor={"since_id": "900"})
    result = x.timeline_adapter(conn, src, s)
    assert _params(mock.calls[0])["since_id"] == "900"
    assert (result.items_seen, result.items_new, result.partial) == (0, 0, False)
    assert result.cursor == {"since_id": "900"}


def test_multiple_pages_then_partial_then_resume(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch, x_timeline_max_pages_per_run="2")
    pages = {
        None: _page([_post(30), _post(29)], "P2"),
        "P2": _page([_post(28)], "P3"),
        "P3": _page([_post(27)]),
    }
    mock.add(TIMELINE, lambda r: pages[_params(r).get("pagination_token")])
    src = _source(conn, cursor={"since_id": "10"})
    first = x.timeline_adapter(conn, src, s)
    assert first.partial is True
    assert first.items_new == 3
    assert first.cursor == {"since_id": "10", "pending": {"newest_id": "30", "next_token": "P3"}}
    # pending cursor was committed mid-run, before the run finished
    assert _reload(conn, "x:EFF")["cursor"]["pending"]["next_token"] == "P3"

    second = x.timeline_adapter(conn, _reload(conn, "x:EFF"), s)
    assert _params(mock.calls[-1])["pagination_token"] == "P3"
    assert _params(mock.calls[-1])["since_id"] == "10"
    assert second.partial is False
    assert second.cursor == {"since_id": "30"}  # newest from the first page, not page 3


def test_crash_mid_run_resumes_without_rebuying(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)

    def respond(r):
        if _params(r).get("pagination_token") == "P2":
            return httpx.Response(503)
        return _page([_post(50), _post(49)], "P2")

    mock.add(TIMELINE, respond)
    _source(conn, cursor={"since_id": "1"})
    with pytest.raises(AdapterError):
        x.timeline_adapter(conn, _reload(conn, "x:EFF"), s)
    conn.rollback()
    # page 1 persisted, cursor points at page 2, failed request's reservation released
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 2
    assert _reload(conn, "x:EFF")["cursor"]["pending"]["next_token"] == "P2"
    statuses = [r["status"] for r in conn.execute("SELECT status FROM provider_usage ORDER BY id")]
    assert statuses == ["final", "released"]

    mock.add(TIMELINE, lambda r: _page([_post(48)]))
    result = x.timeline_adapter(conn, _reload(conn, "x:EFF"), s)
    assert _params(mock.calls[-1])["pagination_token"] == "P2"
    assert result.cursor == {"since_id": "50"}
    assert conn.execute("SELECT count(*) AS n FROM source_items").fetchone()["n"] == 3


def test_same_post_twice_is_duplicate(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    mock.add(TIMELINE, lambda r: _page([_post(70)]))
    _source(conn, cursor={"since_id": "1"})
    x.timeline_adapter(conn, _reload(conn, "x:EFF"), s)
    again = x.timeline_adapter(conn, _source(conn, key="x:EFF2", cursor={"since_id": "1"}), s)
    assert again.items_new == 0


def test_rate_limit_raises_and_releases_budget(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    mock.add(TIMELINE, lambda r: httpx.Response(429, headers={"x-rate-limit-reset": "1765400000"}))
    src = _source(conn, cursor={"since_id": "1"})
    with pytest.raises(x.XRateLimitedError, match="1765400000"):
        x.timeline_adapter(conn, src, s)
    assert budget.spent(conn, "x")[0] == 0


def test_auth_error_does_not_leak_token(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    mock.add(TIMELINE, lambda r: httpx.Response(401))
    src = _source(conn, cursor={"since_id": "1"})
    with pytest.raises(AdapterError) as exc:
        x.timeline_adapter(conn, src, s)
    assert "xtok" not in str(exc.value)
    assert mock.calls[0].headers["authorization"] == "Bearer xtok-secret-123456"


def test_budget_cap_stops_before_request(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch, budget_x_daily="0.01")
    src = _source(conn, cursor={"since_id": "1"})
    with pytest.raises(budget.BudgetExceededError):
        x.timeline_adapter(conn, src, s)
    assert mock.calls == []


def test_missing_user_id_fails_clearly(conn, monkeypatch):
    install(monkeypatch)
    s = _x_settings(monkeypatch)
    src = _source(conn, external_id=None)
    with pytest.raises(AdapterError, match="resolve-ids"):
        x.timeline_adapter(conn, src, s)


def test_repost_quote_reply_filters(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch, x_include_quotes="false", x_include_replies="false")
    posts = [
        _post(81),
        _post(82, refs=["retweeted"]),
        _post(83, refs=["quoted"]),
        _post(84, refs=["replied_to"]),
    ]
    mock.add(TIMELINE, lambda r: _page(posts))
    src = _source(conn, cursor={"since_id": "1"})
    result = x.timeline_adapter(conn, src, s)
    assert _params(mock.calls[0])["exclude"] == "retweets,replies"
    assert result.items_seen == 4 and result.items_new == 1 and result.items_rejected == 3
    ids = [r["external_id"] for r in conn.execute("SELECT external_id FROM source_items")]
    assert ids == ["81"]


def test_search_daily_cap_and_next_token(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch, x_keyword_search_enabled="true", x_search_daily_post_cap="25")
    pages = {None: _page([_post(i) for i in range(100, 110)], "S2"), "S2": _page([_post(99)])}
    mock.add(SEARCH, lambda r: pages[_params(r).get("next_token")])
    src = _source(
        conn,
        key="x_search:flock",
        source_type="x_search",
        handle=None,
        external_id=None,
        query='"flock safety" -is:retweet',
        cursor={"since_id": "1"},
    )
    result = x.search_adapter(conn, src, s)
    assert [_params(c)["max_results"] for c in mock.calls] == ["10", "10"]
    assert result.cursor["daily"] == {"date": NOW.date().isoformat(), "posts": 11}
    conn.execute(
        "UPDATE sources SET cursor = %s::jsonb WHERE key = 'x_search:flock'",
        (json.dumps({**result.cursor, "daily": {"date": NOW.date().isoformat(), "posts": 16}}),),
    )
    conn.commit()
    with pytest.raises(AdapterSkippedError, match="daily post cap"):
        x.search_adapter(conn, _reload(conn, "x_search:flock"), s)


def test_search_needs_its_own_switch(conn, monkeypatch):
    install(monkeypatch)
    s = _x_settings(monkeypatch)
    src = _source(conn, key="x_search:q", source_type="x_search", query="flock")
    with pytest.raises(AdapterSkippedError):
        x.search_adapter(conn, src, s)


def test_resolve_user_ids_batches_and_reports_errors(conn, monkeypatch):
    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    body = {
        "data": [{"id": 222, "username": "EFF", "protected": False}],
        "errors": [{"value": "gone_user", "detail": "Could not find user"}],
    }
    mock.add("https://api.x.com/2/users/by", lambda r: httpx.Response(200, json=body))
    out = x.resolve_user_ids(conn, s, ["EFF", "gone_user"])
    assert out["eff"]["id"] == "222"  # stored as text
    assert "error" in out["gone_user"]
    assert budget.spent(conn, "x")[0] == Decimal("0.01")  # billed per user returned
    assert len(mock.calls) == 1


def test_fetch_x_names_names_unnamed_accounts_only(conn, monkeypatch):
    from tftp import source_admin as sa

    mock = install(monkeypatch)
    s = _x_settings(monkeypatch)
    for handle, extra in (("EFF", "{}"), ("kept", '{"name": "Typed by staff"}')):
        conn.execute(
            "INSERT INTO sources (key, source_type, name, handle, group_name, overrides, "
            "interval_min, enabled, cursor) "
            "VALUES (%s, 'x_account', %s, %s, 'g', %s::jsonb, 15, true, '{}')",
            (f"x:{handle.lower()}", f"@{handle}", handle, extra),
        )
    conn.execute("UPDATE sources SET name = 'Typed by staff' WHERE key = 'x:kept'")
    body = {"data": [{"id": 222, "username": "EFF", "name": "EFF", "protected": False}]}
    mock.add("https://api.x.com/2/users/by", lambda r: httpx.Response(200, json=body))
    with pytest.raises(sa.SourceError, match="admins"):
        sa.fetch_x_names(conn, s, sa.Actor("@jason", "editor"))
    out = sa.fetch_x_names(conn, s, sa.Actor("@matt", "admin"))
    assert out == [("x:eff", "EFF", "ok")]
    q = parse_qs(urlsplit(str(mock.calls[0].url)).query)
    assert q["usernames"] == ["EFF"]  # the staff-named account isn't looked up or billed
    row = conn.execute("SELECT name, overrides FROM sources WHERE key = 'x:eff'").fetchone()
    assert row["name"] == "EFF" and row["overrides"]["name"] == "EFF"

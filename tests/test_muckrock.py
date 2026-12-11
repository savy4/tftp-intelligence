"""MuckRock adapter. No network."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.helpers import NOW, install, settings_with
from tftp.adapters import muckrock
from tftp.adapters.base import AdapterError

DATA = {
    "next": None,
    "results": [
        {
            "id": 101,
            "title": "Flock Safety contract and data-sharing records",
            "status": "done",
            "agency": 55,
            "slug": "flock-safety-contract",
            "datetime_done": "2026-12-09T18:00:00Z",
            "requested_docs": "All contracts with Flock Safety",
        },
        {"id": 102, "title": "Pending request", "status": "processed"},
    ],
}


TOKENS = {"access": "acc-1", "refresh": "ref-1"}


def _login(monkeypatch):
    return settings_with(monkeypatch, muckrock_username="tftp", muckrock_password="pw")


def test_url():
    q = parse_qs(urlsplit(muckrock.requests_url("Flock", NOW)).query)
    assert q["search"] == ["Flock"] and q["datetime_updated__gte"] == ["2026-12-10"]


def test_collect_keeps_completed_and_dedupes(monkeypatch):
    mock = install(monkeypatch)
    mock.add(muckrock.TOKEN_URL, lambda r: httpx.Response(200, json=TOKENS))
    mock.add(muckrock.API, lambda r: httpx.Response(200, json=DATA))
    _lookups(mock)
    source = {"config": {"terms": ["Flock", "ALPR"], "pause_sec": 0}}
    items = muckrock._collect(None, source, {}, NOW, _login(monkeypatch))
    (item,) = items
    assert item.title == (
        "Records request (Denver Police Department): Flock Safety contract and data-sharing records"
    )
    assert item.url == "https://www.muckrock.com/foi/denver-1/flock-safety-contract-101/"
    assert item.summary == (
        "Request status: completed, records released (latest update 09 Dec 2026)."
        " Requested: All contracts with Flock Safety"
    )
    login, *rest = mock.calls
    assert login.method == "POST"
    assert json.loads(login.content) == {"username": "tftp", "password": "pw"}
    searches = [c for c in rest if c.url.path == "/api_v2/requests/"]
    assert len(searches) == 2
    assert all(c.headers["authorization"] == "Bearer acc-1" for c in rest)
    # one agency and one jurisdiction lookup, cached
    assert [c.url.path for c in rest[2:]] == ["/api_v2/agencies/55/", "/api_v2/jurisdictions/1/"]


def _lookups(mock):
    mock.add(
        f"{muckrock.API_ROOT}agencies/55/",
        lambda r: httpx.Response(
            200, json={"id": 55, "name": "Denver Police Department", "jurisdiction": 1}
        ),
    )
    mock.add(
        f"{muckrock.API_ROOT}jurisdictions/1/",
        lambda r: httpx.Response(200, json={"id": 1, "slug": "denver", "name": "Denver"}),
    )


def test_follows_next_page_only_on_muckrock(monkeypatch):
    page2 = f"{muckrock.API}?page=2"
    first = {"next": page2, "results": [dict(DATA["results"][0], id=201, agency=None)]}
    second = {
        "next": "https://evil.example/api_v2/requests/?page=3",
        "results": [dict(DATA["results"][0], id=202, agency=None)],
    }
    mock = install(monkeypatch)
    mock.add(muckrock.TOKEN_URL, lambda r: httpx.Response(200, json=TOKENS))
    mock.add(
        muckrock.API,
        lambda r: httpx.Response(200, json=second if "page=2" in str(r.url) else first),
    )
    source = {"config": {"terms": ["Flock"], "pause_sec": 0}}
    items = muckrock._collect(None, source, {}, NOW, _login(monkeypatch))
    assert sorted(i.external_id for i in items) == ["201", "202"]
    assert all("evil" not in str(c.url) for c in mock.calls)


def test_failed_lookup_keeps_item_without_link(monkeypatch):
    mock = install(monkeypatch)
    mock.add(muckrock.TOKEN_URL, lambda r: httpx.Response(200, json=TOKENS))
    mock.add(muckrock.API, lambda r: httpx.Response(200, json=DATA))
    mock.add(f"{muckrock.API_ROOT}agencies/", lambda r: httpx.Response(500))
    source = {"config": {"terms": ["Flock"], "pause_sec": 0}}
    (item,) = muckrock._collect(None, source, {}, NOW, _login(monkeypatch))
    assert item.url is None and item.title.startswith("Records request: ")


def test_title_drops_repeated_agency(monkeypatch):
    data = {
        "next": None,
        "results": [dict(DATA["results"][0], title="ALPR logs (Denver Police Department)")],
    }
    mock = install(monkeypatch)
    mock.add(muckrock.TOKEN_URL, lambda r: httpx.Response(200, json=TOKENS))
    mock.add(muckrock.API, lambda r: httpx.Response(200, json=data))
    _lookups(mock)
    source = {"config": {"terms": ["Flock"], "pause_sec": 0}}
    (item,) = muckrock._collect(None, source, {}, NOW, _login(monkeypatch))
    assert item.title == "Records request (Denver Police Department): ALPR logs"
    assert item.url == "https://www.muckrock.com/foi/denver-1/flock-safety-contract-101/"


def test_request_page_rejects_odd_slugs():
    assert muckrock.request_page({"id": 1, "slug": "denver"}, "a-b", "9") == (
        "https://www.muckrock.com/foi/denver-1/a-b-9/"
    )
    assert muckrock.request_page({"id": 1, "slug": "x/y"}, "a", "9") is None
    assert muckrock.request_page({"slug": "denver"}, "a", "9") is None


def test_login_refused_is_clear_and_hides_password(monkeypatch):
    mock = install(monkeypatch)
    mock.add(muckrock.TOKEN_URL, lambda r: httpx.Response(401, json={"detail": "bad"}))
    with pytest.raises(AdapterError, match="login refused") as e:
        muckrock._collect(None, {"config": {"terms": ["Flock"]}}, {}, NOW, _login(monkeypatch))
    assert "pw" not in str(e.value)


def test_needs_login(monkeypatch):
    install(monkeypatch)
    with pytest.raises(AdapterError):
        muckrock._collect(
            None, {"config": {"terms": ["Flock"]}}, {}, NOW, settings_with(monkeypatch)
        )

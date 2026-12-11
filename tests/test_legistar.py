"""Legistar council records adapter. No network."""

from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlsplit

import httpx
import pytest

from tests.helpers import NOW, install, settings_with
from tftp.adapters import legistar
from tftp.adapters.base import AdapterError
from tftp.dates import DateStatus

MATTERS = [
    {
        "MatterId": 9876,
        "MatterGuid": "ABC-123",
        "MatterFile": "CB 120001",
        "MatterTitle": "AN ORDINANCE authorizing an agreement with Flock Group Inc. for license "
        "plate reader cameras",
        "MatterTypeName": "Ordinance",
        "MatterStatusName": "In Committee",
        "MatterBodyName": "Public Safety Committee",
        "MatterIntroDate": "2026-12-08T00:00:00",
        "MatterLastModifiedUtc": "2026-12-09T15:00:00.123",
    },
    {"MatterId": None, "MatterTitle": "skip"},
]


def test_url_filters_by_terms_and_date():
    url = legistar.matters_url("seattle", ["flock", "o'brien"], NOW, 20)
    assert url.startswith("https://webapi.legistar.com/v1/seattle/matters?")
    flt = parse_qs(urlsplit(url).query)["$filter"][0]
    assert "MatterLastModifiedUtc ge datetime'2026-12-10T12:00:00'" in flt
    assert "substringof('flock',tolower(MatterTitle))" in flt
    assert "'o''brien'" in unquote(flt)  # OData quote escaping
    with pytest.raises(AdapterError):
        legistar.matters_url("bad/../client", ["x"], NOW, 5)


def test_parse_matters():
    (item,) = legistar.parse_matters("seattle", MATTERS, NOW)
    assert item.external_id == "seattle:9876"
    assert item.url == "https://seattle.legistar.com/LegislationDetail.aspx?ID=9876&GUID=ABC-123"
    assert item.date_status != DateStatus.VERIFIED  # date only, never breaking
    assert item.raw["status"] == "In Committee" and item.author == "Public Safety Committee"


def test_collect_skips_failing_clients(monkeypatch):
    mock = install(monkeypatch)
    mock.add(f"{legistar.API}/seattle/", lambda r: httpx.Response(200, json=MATTERS))
    mock.add(f"{legistar.API}/nyc/", lambda r: httpx.Response(403, json={"Message": "token"}))
    source = {"config": {"clients": ["seattle", "nyc", "nowhere"], "terms": ["flock"]}}
    cursor: dict = {}
    items = legistar._collect(None, source, cursor, NOW, settings_with(monkeypatch))
    assert [i.external_id for i in items] == ["seattle:9876"]
    assert cursor["failed_clients"] == {"nyc": "token required", "nowhere": "HTTP 404"}


def test_collect_fails_when_every_client_fails(monkeypatch):
    install(monkeypatch)
    source = {"config": {"clients": ["nowhere"], "terms": ["flock"]}}
    with pytest.raises(AdapterError):
        legistar._collect(None, source, {}, NOW, settings_with(monkeypatch))

"""MuckRock adapter. No network."""

from __future__ import annotations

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
            "absolute_url": "/foi/denver-1/flock-safety-contract-101/",
            "datetime_done": "2026-12-09T18:00:00Z",
            "requested_docs": "All contracts with Flock Safety",
        },
        {"id": 102, "title": "Pending request", "status": "processed"},
    ],
}


def test_url():
    q = parse_qs(urlsplit(muckrock.requests_url("Flock", NOW)).query)
    assert q["search"] == ["Flock"] and q["datetime_updated__gte"] == ["2026-12-10"]


def test_collect_keeps_completed_and_dedupes(monkeypatch):
    mock = install(monkeypatch)
    mock.add(muckrock.API, lambda r: httpx.Response(200, json=DATA))
    source = {"config": {"terms": ["Flock", "ALPR"], "pause_sec": 0}}
    s = settings_with(monkeypatch, muckrock_api_token="secret")
    items = muckrock._collect(None, source, {}, NOW, s)
    (item,) = items
    assert item.title == "Records request: Flock Safety contract and data-sharing records"
    assert item.url == "https://www.muckrock.com/foi/denver-1/flock-safety-contract-101/"
    assert len(mock.calls) == 2
    assert mock.calls[0].headers["authorization"] == "Token secret"


def test_needs_token(monkeypatch):
    install(monkeypatch)
    with pytest.raises(AdapterError):
        muckrock._collect(
            None, {"config": {"terms": ["Flock"]}}, {}, NOW, settings_with(monkeypatch)
        )

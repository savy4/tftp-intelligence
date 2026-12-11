"""MuckRock public records requests about surveillance tools.

Searches MuckRock's API for requests updated
recently whose text matches a term, keeping those in useful statuses (by default
completed or partly completed, i.e. records came back). One request per term, paced to
stay under MuckRock's limit of 1 request per second.

Config (in config/sources.yaml):
  terms          search terms, e.g. Flock, ShotSpotter
  statuses       default ["done", "partial"]
  lookback_days  requests updated in the last N days, default 7
  pause_sec      pause between requests, default 1.1
  max_pages      result pages (50 each) per term, default 3
  max_agency_lookups  agency/jurisdiction lookups per run for links, default 60

Live check (10 Dec 2026): /api_v2/requests/ answers 401 without credentials. API v2
has no static key (the old profile-page token was API v1): as MuckRock's own
python-squarelet client does, each fetch posts MUCKROCK_USERNAME/MUCKROCK_PASSWORD to
accounts.muckrock.com/api/token/ and sends the short-lived access token as
"Bearer <access>". Field names follow MuckRock's Python client and are unverified until
a live test: run `tftp sources test muckrock_api:<id>` before enabling.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, check_status, run_collector
from tftp.config import Settings
from tftp.dates import resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem

SITE = "https://www.muckrock.com"
API_ROOT = f"{SITE}/api_v2/"
API = f"{API_ROOT}requests/"
TOKEN_URL = "https://accounts.muckrock.com/api/token/"  # noqa: S105 (a URL)


def access_token(settings: Settings) -> str:
    """Log in to MuckRock Accounts and return a short-lived access token."""
    if not (settings.muckrock_username and settings.muckrock_password):
        raise AdapterError("MuckRock needs MUCKROCK_USERNAME and MUCKROCK_PASSWORD")
    res = base.HTTP.request(
        "POST",
        TOKEN_URL,
        headers={"Accept": "application/json"},
        json={
            "username": settings.muckrock_username,
            "password": settings.muckrock_password.get_secret_value(),
        },
    )
    if res.status_code in (400, 401, 403):
        raise AdapterError(f"MuckRock login refused (HTTP {res.status_code}); check the login")
    check_status(res, TOKEN_URL)
    try:
        token = json.loads(res.content).get("access")
    except (ValueError, AttributeError) as e:
        raise AdapterError("MuckRock login: unexpected response") from e
    if not isinstance(token, str) or not token:
        raise AdapterError("MuckRock login: no access token in response")
    return token


def requests_url(term: str, since: datetime) -> str:
    params = {"search": term, "datetime_updated__gte": since.date().isoformat(), "format": "json"}
    return f"{API}?{urlencode(params)}"


_STATUS_TEXT = {
    "done": "completed, records released",
    "partial": "partly completed, some records released",
}


def _summary(r: dict[str, Any], when: datetime | None) -> str:
    """What Claude sees: the request's outcome first, then what was asked for."""
    status = r.get("status")
    text = _STATUS_TEXT.get(status, f"status '{status}'" if status else "status unknown")
    if when is not None:
        text += f" (latest update {when:%d %b %Y})"
    asked = (r.get("requested_docs") or "").strip()
    return (
        f"Request status: {text}. Requested: {asked}"[:700] if asked else f"Request status: {text}."
    )


def parse_requests(data: Any, statuses: set[str], now: datetime) -> list[NormalizedItem]:
    if not isinstance(data, dict):
        raise AdapterError("MuckRock: unexpected response")
    items = []
    for r in data.get("results") or []:
        rid, title = r.get("id"), (r.get("title") or "").strip()
        if rid is None or not title or (statuses and r.get("status") not in statuses):
            continue
        url = r.get("absolute_url")  # absent in api_v2 (live test 11 Dec); built later
        if isinstance(url, str) and url.startswith("/"):
            url = SITE + url
        if not (isinstance(url, str) and url.startswith("https://")):
            url = None
        published, status = resolve_published(
            [r.get("datetime_done") or r.get("datetime_updated")], now
        )
        items.append(
            NormalizedItem(
                external_id=str(rid),
                title=f"Records request: {title}"[:300],
                url=url,
                publisher="MuckRock",
                summary=_summary(r, published),
                published_at=published,
                date_status=status,
                raw={"status": r.get("status"), "agency": r.get("agency"), "slug": r.get("slug")},
            )
        )
    return items


def _collect(
    conn: psycopg.Connection | None,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    terms = [str(t) for t in config.get("terms") or [] if str(t).strip()]
    if not terms:
        raise AdapterError("muckrock_api source needs config.terms")
    statuses = set(config.get("statuses") or ["done", "partial"])
    since = now - timedelta(days=int(config.get("lookback_days", 7)))
    pause = float(config.get("pause_sec", 1.1))
    headers = {"Accept": "application/json", "Authorization": f"Bearer {access_token(settings)}"}
    max_pages = int(config.get("max_pages", 3))
    items: dict[str, NormalizedItem] = {}
    calls = 0
    for term in terms:
        url: str | None = requests_url(term, since)
        for _ in range(max_pages):
            if url is None:
                break
            if calls and pause:
                time.sleep(pause)
            calls += 1
            data = _get_json(url, headers)
            for item in parse_requests(data, statuses, now):
                items.setdefault(item.external_id, item)
            url = _next_page(data)
    kept = list(items.values())
    add_links(kept, headers, pause, int(config.get("max_agency_lookups", 60)))
    return kept


def _get_json(url: str, headers: dict[str, str]) -> Any:
    res = base.HTTP.get(url, headers=headers)
    check_status(res, url.split("?")[0])
    try:
        return json.loads(res.content)
    except ValueError as e:
        raise AdapterError("MuckRock: response was not JSON") from e


def _next_page(data: Any) -> str | None:
    nxt = data.get("next") if isinstance(data, dict) else None
    # Follow only MuckRock's own API (the link is downloaded data, not trusted).
    return nxt if isinstance(nxt, str) and nxt.startswith(API) else None


def _ref_id(value: Any) -> int | None:
    """An API reference: a bare id, or an object carrying one."""
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def request_page(jurisdiction: dict[str, Any], slug: str, rid: str) -> str | None:
    """Build /foi/<jurisdiction-slug>-<jurisdiction-id>/<slug>-<id>/, MuckRock's page path."""
    jslug, jid = jurisdiction.get("slug"), _ref_id(jurisdiction)
    ok = all(isinstance(v, str) and v and "/" not in v for v in (jslug, slug))
    if not (ok and jid is not None and rid.isdigit()):
        return None
    return f"{SITE}/foi/{jslug}-{jid}/{slug}-{rid}/"


def add_links(
    items: list[NormalizedItem], headers: dict[str, str], pause: float, max_lookups: int
) -> None:
    """Fill in request page links and agency names (api_v2 gives only an agency id).

    Lookups are cached per run and capped; a failed lookup leaves the item without a
    link rather than failing the source.
    """
    agencies: dict[int, dict[str, Any] | None] = {}
    jurisdictions: dict[int, dict[str, Any] | None] = {}
    lookups = 0

    def fetch(kind: str, ref: int, cache: dict[int, dict[str, Any] | None]) -> Any:
        nonlocal lookups
        if ref in cache:
            return cache[ref]
        if lookups >= max_lookups:
            return None
        if pause:
            time.sleep(pause)
        lookups += 1
        try:
            data = _get_json(f"{API_ROOT}{kind}/{ref}/", headers)
        except AdapterError:
            data = None
        cache[ref] = data if isinstance(data, dict) else None
        return cache[ref]

    for item in items:
        raw = item.raw
        agency_id = _ref_id(raw.get("agency"))
        agency = fetch("agencies", agency_id, agencies) if agency_id is not None else None
        if not agency:
            continue
        name = agency.get("name")
        if isinstance(name, str) and name.strip():
            agency_name = raw["agency_name"] = name.strip()[:200]
            title = (item.title or "").removeprefix("Records request: ")
            title = title.removesuffix(f"({agency_name})").rstrip(" -:\u2013")
            item.title = f"Records request ({agency_name}): {title}"[:300]
        if item.url:
            continue
        jur = agency.get("jurisdiction")
        if not isinstance(jur, dict) or not jur.get("slug"):
            jid = _ref_id(jur)
            jur = fetch("jurisdictions", jid, jurisdictions) if jid is not None else None
        slug = raw.get("slug")
        if isinstance(jur, dict) and isinstance(slug, str):
            item.url = request_page(jur, slug, item.external_id)


def muckrock_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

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

API = "https://www.muckrock.com/api_v2/requests/"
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


def parse_requests(data: Any, statuses: set[str], now: datetime) -> list[NormalizedItem]:
    if not isinstance(data, dict):
        raise AdapterError("MuckRock: unexpected response")
    items = []
    for r in data.get("results") or []:
        rid, title = r.get("id"), (r.get("title") or "").strip()
        if rid is None or not title or (statuses and r.get("status") not in statuses):
            continue
        url = r.get("absolute_url")
        if isinstance(url, str) and url.startswith("/"):
            url = "https://www.muckrock.com" + url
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
                summary=(r.get("requested_docs") or "")[:500] or None,
                published_at=published,
                date_status=status,
                raw={"status": r.get("status"), "agency": r.get("agency")},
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
    items: dict[str, NormalizedItem] = {}
    for i, term in enumerate(terms):
        if i and pause:
            time.sleep(pause)
        res = base.HTTP.get(requests_url(term, since), headers=headers)
        check_status(res, API)
        for item in parse_requests(json.loads(res.content), statuses, now):
            items.setdefault(item.external_id, item)
    return list(items.values())


def muckrock_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

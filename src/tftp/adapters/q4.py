"""Press releases from investor-relations sites hosted on the Q4 platform.

Some IR news pages (e.g. investors.palantir.com/news) are rendered by JavaScript, so
their HTML has no article links. The page loads a public JSON list instead:

    {base}/feed/PressRelease.svc/GetPressReleaseList?languageId=1&bodyType=0
        &year=YYYY&pressReleaseDateFilter=1

bodyType=0 keeps the response small (no release bodies). The list is per calendar
year, so in January the previous year is fetched too.

Source config: `url` is the IR site's base URL, e.g. https://investors.palantir.com.
Optional `timezone` (IANA name) says which zone the feed's clock times are in.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urljoin
from zoneinfo import ZoneInfo

import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, check_status, run_collector
from tftp.config import Settings
from tftp.dates import resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem

FEED_PATH = "/feed/PressRelease.svc/GetPressReleaseList"
MAX_ITEMS = 30


def q4_url(base_url: str, year: int) -> str:
    params = {"languageId": "1", "bodyType": "0", "year": str(year), "pressReleaseDateFilter": "1"}
    return f"{base_url.rstrip('/')}{FEED_PATH}?{urlencode(params)}"


def _localize(published: datetime | None, tz: str | None) -> datetime | None:
    """Q4 dates are local clock time with no offset. If the site's zone is known,
    reinterpret the clock time in that zone (still 'approximate')."""
    if published is None or not tz:
        return published
    local = published.replace(tzinfo=ZoneInfo(tz))
    return local.astimezone(UTC)


def parse_q4(
    data: dict[str, Any], base_url: str, now: datetime, timezone: str | None = None
) -> list[NormalizedItem]:
    releases = data.get("GetPressReleaseListResult")
    if not isinstance(releases, list):
        raise AdapterError("unexpected Q4 response: no GetPressReleaseListResult list")
    items = []
    for rel in releases[:MAX_ITEMS]:
        if not isinstance(rel, dict):
            continue
        link = rel.get("LinkToDetailPage") or rel.get("LinkToUrl")
        rel_id = rel.get("PressReleaseId")
        if not (link or rel_id):
            continue
        url = urljoin(base_url.rstrip("/") + "/", link) if link else None
        # Q4 gives local clock time with no timezone, so this is 'approximate' at best.
        published, status = resolve_published([rel.get("PressReleaseDate")], now)
        published = _localize(published, timezone)
        items.append(
            NormalizedItem(
                external_id=f"q4:{rel_id}" if rel_id else url,
                title=rel.get("Headline"),
                url=url,
                publisher=rel.get("Category") or None,
                summary=rel.get("ShortBody") or rel.get("SeoName") or None,
                published_at=published,
                date_status=status,
                raw={"press_release_id": rel_id, "raw_date": rel.get("PressReleaseDate")},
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
    base_url = source.get("url")
    if not base_url:
        raise AdapterError("q4_press_api source needs url (the IR site base URL)")
    years = [now.year, now.year - 1] if now.month == 1 else [now.year]
    items: list[NormalizedItem] = []
    for year in years:
        url = q4_url(base_url, year)
        res = base.HTTP.get(url, headers={"Accept": "application/json"})
        check_status(res, url)
        try:
            data = json.loads(res.content)
        except ValueError as exc:
            raise AdapterError(f"invalid JSON from Q4 feed: {exc}") from exc
        items += parse_q4(data, base_url, now, (source.get("config") or {}).get("timezone"))
    return items


def q4_press_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

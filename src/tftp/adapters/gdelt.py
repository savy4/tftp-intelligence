"""GDELT DOC 2.0 news search: local and national news coverage by keyword.

GDELT indexes online news worldwide and refreshes every 15 minutes. One request per
run searches all configured terms at once (GDELT asks for at most one request every
5 seconds, so we never loop over terms).

GDELT's `seendate` is when GDELT crawled the article, not when it was published, so
it is never used as the publication date. For new articles we fetch the page itself
(up to `max_detail_fetches` per run) and read its own date metadata; anything we
could not date stays `unknown` and can never trigger a breaking alert.

Config (in config/sources.yaml):
  terms               list of phrases, OR-ed together (quoted automatically)
  source_country      FIPS code or name, default "US"
  language            default "english"
  timespan_min        search window in minutes, default 120 (minimum 15)
  max_records         1-250, default 75
  max_detail_fetches  article pages fetched per run, default 10
  exclude_domains     domains to skip (aggregators, our own site)

Response shape follows GDELT's documentation and could not be fetched from the build
environment; run `tftp sources test gdelt_api:<id>` before enabling.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, check_status, run_collector
from tftp.adapters.webpage import _Link, item_from_page
from tftp.config import Settings
from tftp.dates import DateStatus
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem, canonicalize_url
from tftp.net import ResponseTooLargeError, UnsafeURLError

log = logging.getLogger(__name__)

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"


def build_query(terms: list[str], country: str | None, language: str | None) -> str:
    quoted = [f'"{t}"' if " " in t.strip() else t.strip() for t in terms if t.strip()]
    if not quoted:
        raise AdapterError("gdelt_api source needs config.terms")
    query = quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"
    if country:
        query += f" sourcecountry:{country}"
    if language:
        query += f" sourcelang:{language}"
    return query


def gdelt_url(config: dict[str, Any]) -> str:
    timespan = max(15, int(config.get("timespan_min", 120)))
    params = {
        "query": build_query(
            list(config.get("terms") or []),
            config.get("source_country", "US"),
            config.get("language", "english"),
        ),
        "mode": "artlist",
        "format": "json",
        "sort": "datedesc",
        "maxrecords": str(min(250, max(1, int(config.get("max_records", 75))))),
        "timespan": f"{timespan}min",
    }
    return f"{GDELT_DOC_URL}?{urlencode(params)}"


def parse_articles(content: bytes, exclude_domains: list[str] | None = None) -> list[dict]:
    """Articles from a DOC API artlist response. GDELT answers errors in plain text."""
    text = content.decode("utf-8", errors="replace").strip()
    if not text:
        return []  # no matches in the window
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AdapterError(f"GDELT returned non-JSON: {text[:120]!r}") from exc
    skip = {d.lower().removeprefix("www.") for d in exclude_domains or []}
    out, seen = [], set()
    for art in data.get("articles") or []:
        url = art.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            continue
        domain = (art.get("domain") or urlsplit(url).hostname or "").lower()
        if domain.removeprefix("www.") in skip:
            continue
        key = canonicalize_url(url)
        if key in seen:
            continue
        seen.add(key)
        out.append(art)
    return out


def _known(conn: psycopg.Connection | None, ids: list[str]) -> set[str]:
    if not ids or conn is None:
        return set()
    rows = conn.execute(
        "SELECT external_id FROM source_items WHERE source_type = 'gdelt_api' "
        "AND external_id = ANY(%s)",
        (ids,),
    ).fetchall()
    return {r["external_id"] for r in rows}


def _undated(art: dict, now: datetime) -> NormalizedItem:
    return NormalizedItem(
        external_id=canonicalize_url(art["url"]),
        title=art.get("title"),
        url=art["url"],
        publisher=art.get("domain"),
        published_at=None,
        date_status=DateStatus.UNKNOWN,
        raw={"gdelt_seendate": art.get("seendate"), "domain": art.get("domain")},
    )


def _collect(
    conn: psycopg.Connection | None,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    url = gdelt_url(config)
    res = base.HTTP.get(url, headers={"Accept": "application/json"})
    check_status(res, GDELT_DOC_URL)
    articles = parse_articles(res.content, config.get("exclude_domains"))
    known = _known(conn, [canonicalize_url(a["url"]) for a in articles])
    fresh = [a for a in articles if canonicalize_url(a["url"]) not in known]
    cap = int(config.get("max_detail_fetches", 10))
    items: list[NormalizedItem] = []
    # Articles past the cap are left for the next run (the search window overlaps runs).
    for art in fresh[:cap]:
        try:
            page = base.HTTP.get(art["url"])
            check_status(page, art["url"])
            item = item_from_page(_Link(art["url"], art.get("title") or ""), page.text, now)
        except (AdapterError, UnsafeURLError, ResponseTooLargeError, httpx.HTTPError) as exc:
            log.info("gdelt.detail_failed", extra={"url": art["url"], "error": str(exc)[:200]})
            item = _undated(art, now)
        if not item.title:
            item.title = art.get("title")
        item.publisher = item.publisher or art.get("domain")
        item.raw = {**(item.raw or {}), "gdelt_seendate": art.get("seendate")}
        items.append(item)
    return items


def gdelt_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

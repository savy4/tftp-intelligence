"""RSS / Atom feeds."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import feedparser
import psycopg

from tftp.adapters.base import AdapterError, conditional_get, run_collector
from tftp.config import Settings
from tftp.dates import DateStatus, parse_date, resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem, canonicalize_url

MAX_ENTRIES = 50


def parse_feed(content: bytes, now: datetime, publisher: str | None = None) -> list[NormalizedItem]:
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise AdapterError(f"unparseable feed: {feed.get('bozo_exception')}")
    publisher = publisher or feed.feed.get("title")
    items = []
    for entry in feed.entries[:MAX_ENTRIES]:
        link = entry.get("link")
        ext_id = entry.get("id") or (canonicalize_url(link) if link else None)
        if not ext_id:
            continue
        # dict.get bypasses feedparser's deprecated updated->published key aliasing.
        published_raw = dict.get(entry, "published")
        updated_raw = dict.get(entry, "updated")
        if published_raw:
            published, status = resolve_published([published_raw], now)
        elif updated_raw:
            # Only an "updated" time: usable, but never better than approximate.
            published, status = resolve_published([updated_raw], now)
            if status is DateStatus.VERIFIED:
                status = DateStatus.APPROXIMATE
        else:
            published, status = None, DateStatus.UNKNOWN
        updated = parse_date(updated_raw) if updated_raw and published_raw else None
        items.append(
            NormalizedItem(
                external_id=str(ext_id)[:1000],
                title=entry.get("title"),
                url=link,
                author=entry.get("author"),
                publisher=publisher,
                summary=entry.get("summary"),
                published_at=published,
                updated_at_source=updated.value if updated else None,
                date_status=status,
                language=entry.get("language") or feed.feed.get("language"),
                raw={
                    "feed_id": entry.get("id"),
                    "tags": [t.get("term") for t in entry.get("tags", [])][:10],
                },
            )
        )
    return items


def _collect(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    if not source.get("url"):
        raise AdapterError("rss source has no url")
    res = conditional_get(source["url"], cursor)
    if res is None:
        return []
    return parse_feed(res.content, now, publisher=source.get("config", {}).get("publisher"))


def rss_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

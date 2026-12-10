"""Shared plumbing for source adapters."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg

from tftp import net
from tftp.config import Settings
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem
from tftp.store import persist_items


class AdapterError(RuntimeError):
    """A source failed in a way worth recording (bad config, bad response)."""


class Http:
    """HTTP access for adapters. Tests swap in a mock client and resolver."""

    def __init__(
        self, client: httpx.Client | None = None, resolver: net.Resolver = net.system_resolver
    ) -> None:
        self.client = client
        self.resolver = resolver

    def request(self, method: str, url: str, **kwargs: Any) -> net.FetchResult:
        return net.safe_request(method, url, client=self.client, resolver=self.resolver, **kwargs)

    def get(self, url: str, **kwargs: Any) -> net.FetchResult:
        return self.request("GET", url, **kwargs)


HTTP = Http()


def utcnow() -> datetime:
    return datetime.now(UTC)


def conditional_get(
    url: str, cursor: dict[str, Any], headers: dict[str, str] | None = None
) -> net.FetchResult | None:
    """GET with ETag / Last-Modified validators stored in the cursor.

    Returns None when the server says nothing changed (304). Updates `cursor` in place.
    """
    validators = cursor.setdefault("http", {})
    req = dict(headers or {})
    if validators.get("etag"):
        req["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        req["If-Modified-Since"] = validators["last_modified"]
    res = HTTP.get(url, headers=req)
    if res.status_code == 304:
        return None
    check_status(res, url)
    validators["etag"] = res.headers.get("etag")
    validators["last_modified"] = res.headers.get("last-modified")
    return res


def check_status(res: net.FetchResult, url: str) -> None:
    if res.status_code == 429:
        raise AdapterError(f"rate limited by {url}")
    if res.status_code >= 400:
        raise AdapterError(f"HTTP {res.status_code} from {url}")


Collector = Callable[
    [psycopg.Connection, dict[str, Any], dict[str, Any], datetime, Settings],
    list[NormalizedItem],
]


def run_collector(
    conn: psycopg.Connection,
    source: dict[str, Any],
    settings: Settings,
    collect: Collector,
) -> AdapterResult:
    """Collect items, persist them, and return the new cursor.

    `collect` may mutate the cursor dict it is given (validators, high-water marks).
    """
    now = utcnow()
    cursor = dict(source.get("cursor") or {})
    items = collect(conn, source, cursor, now, settings)
    bootstrap = not cursor.get("bootstrapped")
    result = persist_items(
        conn,
        source,
        items,
        now,
        bootstrap=bootstrap,
        backlog_cutoff=now - timedelta(hours=settings.standard_window_hours),
    )
    cursor["bootstrapped"] = True
    return AdapterResult(
        items_seen=result.seen,
        items_new=result.new,
        items_duplicate=result.duplicate,
        items_rejected=result.backlog,
        cursor=cursor,
    )

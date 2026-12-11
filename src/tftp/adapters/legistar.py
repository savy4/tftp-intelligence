"""Legistar city and county council records: surveillance deals before they are approved.

Legistar's public Web API (webapi.legistar.com) has no cross-city search, so one source
lists many clients (cities/counties) and each run asks each client for legislation
("matters") changed since a date, then keeps only those whose title mentions a term
(matched here: the live API rejected tolower() inside $filter, 10 Dec 2026). Only
matching matters become items, so routine agenda business never reaches the pipeline.

Config (in config/sources.yaml):
  clients         Legistar client names (the part before .legistar.com)
  terms           words matched in matter titles (case-insensitive substring)
  lookback_days   matters modified in the last N days, default 3
  max_per_client  matters fetched per client, default 1000 (a busy city changed 278
                  in 3 days)

Some clients require an API token; those answer 401/403 and are skipped with a log
line (LEGISTAR_TOKENS is not supported yet). One failing client never stops the rest;
the source fails only when every client failed.

Matter dates are local calendar dates without a time, so items are dated
`approximate` and cannot trigger breaking alerts: these are early-warning leads.

Response fields follow the API's public examples; they could not be fetched from the
build environment, so run `tftp sources test legistar_api:<id>` before enabling.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, run_collector
from tftp.config import Settings
from tftp.dates import resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem
from tftp.net import ResponseTooLargeError, UnsafeURLError

log = logging.getLogger(__name__)

API = "https://webapi.legistar.com/v1"
_CLIENT_OK = set("abcdefghijklmnopqrstuvwxyz0123456789-")


def matters_url(client: str, since: datetime, top: int) -> str:
    if not client or set(client.lower()) - _CLIENT_OK:
        raise AdapterError(f"invalid Legistar client name: {client!r}")
    flt = f"MatterLastModifiedUtc ge datetime'{since.strftime('%Y-%m-%dT%H:%M:%S')}'"
    params = {"$filter": flt, "$orderby": "MatterLastModifiedUtc desc", "$top": str(top)}
    return f"{API}/{quote(client.lower())}/matters?{urlencode(params)}"


def matches(title: str, terms: list[str]) -> bool:
    low = title.lower()
    return any(t.lower() in low for t in terms)


def parse_matters(
    client: str, data: Any, now: datetime, terms: list[str] | None = None
) -> list[NormalizedItem]:
    if not isinstance(data, list):
        raise AdapterError(f"Legistar {client}: unexpected response")
    items = []
    for m in data:
        mid = m.get("MatterId")
        title = (m.get("MatterTitle") or m.get("MatterName") or "").strip()
        if mid is None or not title or (terms and not matches(title, terms)):
            continue
        published, status = resolve_published(
            [m.get("MatterIntroDate") or m.get("MatterAgendaDate")], now
        )
        guid = m.get("MatterGuid")
        url = f"https://{client}.legistar.com/LegislationDetail.aspx?ID={mid}"
        if guid:
            url += f"&GUID={guid}"
        body = m.get("MatterBodyName")
        items.append(
            NormalizedItem(
                external_id=f"{client}:{mid}",
                title=title[:300],
                url=url,
                publisher=f"{client} council records (Legistar)",
                author=body,
                summary=title if len(title) > 300 else None,
                published_at=published,
                date_status=status,
                raw={
                    "client": client,
                    "file": m.get("MatterFile"),
                    "type": m.get("MatterTypeName"),
                    "status": m.get("MatterStatusName"),
                    "body": body,
                    "agenda_date": m.get("MatterAgendaDate"),
                },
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
    clients = [str(c).strip().lower() for c in config.get("clients") or [] if str(c).strip()]
    terms = [str(t) for t in config.get("terms") or [] if str(t).strip()]
    if not clients or not terms:
        raise AdapterError("legistar_api source needs config.clients and config.terms")
    since = now - timedelta(days=int(config.get("lookback_days", 3)))
    top = min(1000, int(config.get("max_per_client", 1000)))
    items: list[NormalizedItem] = []
    failed: dict[str, str] = {}
    for client in clients:
        url = matters_url(client, since, top)
        try:
            res = base.HTTP.get(url, headers={"Accept": "application/json"})
            if res.status_code in (401, 403):
                failed[client] = "token required"
                continue
            if res.status_code >= 400:
                failed[client] = f"HTTP {res.status_code}"
                continue
            items += parse_matters(client, json.loads(res.content), now, terms)
        except (
            AdapterError,
            UnsafeURLError,
            ResponseTooLargeError,
            httpx.HTTPError,
            ValueError,
        ) as exc:
            failed[client] = type(exc).__name__
    cursor["failed_clients"] = failed
    if failed:
        log.info("legistar.clients_failed", extra={"failed": failed})
    if len(failed) == len(clients):
        raise AdapterError(f"all {len(clients)} Legistar clients failed")
    return items


def legistar_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

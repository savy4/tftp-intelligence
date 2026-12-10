"""Persist normalized items with document-level deduplication.

Dedupe layers, in order:
1. (source_type, external_id): the same post/document from the same kind of source.
2. canonical URL hash: the same document reached through a different source.
3. normalized title within a time window: syndicated copies with different URLs
   are stored but marked 'duplicate' so they never become separate leads.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

from tftp.items import NormalizedItem, clean_text, excerpt

TITLE_DUPLICATE_WINDOW = timedelta(days=3)
MIN_TITLE_LEN_FOR_MATCH = 25  # short titles ("Press release") collide too easily


@dataclass
class PersistResult:
    seen: int = 0
    new: int = 0
    duplicate: int = 0
    updated: int = 0
    backlog: int = 0  # stored but screened out during a source's first run


_INSERT = """
INSERT INTO source_items (
    source_id, source_type, external_id, canonical_url, url_hash, content_hash, title,
    normalized_title, author, publisher, excerpt, language, published_at, updated_at_source,
    event_at, date_status, status, reject_reason, raw, discovered_at, retrieved_at
) VALUES (
    %(source_id)s, %(source_type)s, %(external_id)s, %(canonical_url)s, %(url_hash)s,
    %(content_hash)s, %(title)s, %(normalized_title)s, %(author)s, %(publisher)s, %(excerpt)s,
    %(language)s, %(published_at)s, %(updated_at_source)s, %(event_at)s, %(date_status)s,
    %(status)s, %(reject_reason)s, %(raw)s, %(now)s, %(now)s
)
ON CONFLICT DO NOTHING
RETURNING id
"""


def persist_items(
    conn: psycopg.Connection,
    source: dict[str, Any],
    items: list[NormalizedItem],
    now: datetime,
    bootstrap: bool = False,
    backlog_cutoff: datetime | None = None,
) -> PersistResult:
    """Store items in one transaction. Safe to call repeatedly with the same items.

    On a source's first run (`bootstrap`), items published before `backlog_cutoff`
    (or undated) are stored as 'screened_out' so an initial backlog never alerts.
    """
    result = PersistResult(seen=len(items))
    with conn.transaction():
        for item in items:
            status, reason = "new", None
            if bootstrap and (
                item.published_at is None
                or (backlog_cutoff is not None and item.published_at < backlog_cutoff)
            ):
                status, reason = "screened_out", "bootstrap_backlog"
            row = {
                "source_id": source["id"],
                "source_type": source["source_type"],
                "external_id": item.external_id,
                "canonical_url": item.canonical_url,
                "url_hash": item.url_hash,
                "content_hash": item.content_hash,
                "title": clean_text(item.title),
                "normalized_title": item.normalized_title,
                "author": item.author,
                "publisher": item.publisher,
                "excerpt": excerpt(item.summary),
                "language": item.language,
                "published_at": item.published_at,
                "updated_at_source": item.updated_at_source,
                "event_at": item.event_at,
                "date_status": str(item.date_status),
                "status": status,
                "reject_reason": reason,
                "raw": json.dumps(item.raw, default=str),
                "now": now,
            }
            inserted = conn.execute(_INSERT, row).fetchone()
            if inserted is None:
                result.duplicate += 1
                if _record_update(conn, row):
                    result.updated += 1
                continue
            result.new += 1
            if status == "screened_out":
                result.backlog += 1
            elif _is_title_duplicate(conn, inserted["id"], row, now):
                conn.execute(
                    "UPDATE source_items SET status = 'duplicate', reject_reason = "
                    "'same title as recent item' WHERE id = %s",
                    (inserted["id"],),
                )
    return result


def _record_update(conn: psycopg.Connection, row: dict[str, Any]) -> bool:
    """If the source reports a newer material update, record it on the existing item.

    Turning an update into a follow-up lead is the event layer's job (Milestone 3).
    """
    if row["updated_at_source"] is None:
        return False
    cur = conn.execute(
        """
        UPDATE source_items
        SET updated_at_source = %(updated_at_source)s, title = %(title)s,
            normalized_title = %(normalized_title)s, excerpt = %(excerpt)s,
            content_hash = %(content_hash)s, retrieved_at = %(now)s
        WHERE source_type = %(source_type)s AND external_id = %(external_id)s
          AND (updated_at_source IS NULL OR updated_at_source < %(updated_at_source)s)
          AND content_hash IS DISTINCT FROM %(content_hash)s
        """,
        row,
    )
    return cur.rowcount == 1


def _is_title_duplicate(
    conn: psycopg.Connection, item_id: int, row: dict[str, Any], now: datetime
) -> bool:
    title = row["normalized_title"]
    if not title or len(title) < MIN_TITLE_LEN_FOR_MATCH:
        return False
    anchor = row["published_at"] or now
    found = conn.execute(
        """
        SELECT 1 FROM source_items
        WHERE normalized_title = %s AND id <> %s AND status <> 'duplicate'
          AND COALESCE(published_at, discovered_at) BETWEEN %s AND %s
        LIMIT 1
        """,
        (title, item_id, anchor - TITLE_DUPLICATE_WINDOW, anchor + TITLE_DUPLICATE_WINDOW),
    ).fetchone()
    return found is not None

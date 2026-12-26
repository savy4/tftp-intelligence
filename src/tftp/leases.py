"""Database leases so overlapping dispatcher runs never process the same source twice.

Railway already skips a cron run while the previous one is active, but leases
also protect against manual runs, crashes and clock drift. An expired lease
(e.g. from a crashed run) is simply taken over.
"""

from __future__ import annotations

import json
import random
from datetime import timedelta
from typing import Any

import psycopg

MAX_BACKOFF = timedelta(hours=6)


def lease_due_sources(
    conn: psycopg.Connection,
    owner: str,
    lease_seconds: int,
    limit: int = 50,
    source_types: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim up to `limit` due, enabled sources for `owner`."""
    rows = conn.execute(
        """
        WITH due AS (
            SELECT id FROM sources
            WHERE enabled AND in_registry
              AND next_due_at <= now()
              AND (lease_expires_at IS NULL OR lease_expires_at < now())
              AND (%(types)s::text[] IS NULL OR source_type = ANY(%(types)s::text[]))
            ORDER BY priority DESC, next_due_at
            LIMIT %(limit)s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE sources s
        SET lease_owner = %(owner)s,
            lease_expires_at = now() + make_interval(secs => %(secs)s),
            last_attempt_at = now()
        FROM due WHERE s.id = due.id
        RETURNING s.*
        """,
        {"owner": owner, "secs": lease_seconds, "limit": limit, "types": source_types},
    ).fetchall()
    conn.commit()
    return sorted(rows, key=lambda r: (-r["priority"], r["next_due_at"]))


def release_success(
    conn: psycopg.Connection, source_id: int, owner: str, cursor: dict | None = None
) -> bool:
    """Mark a run successful, schedule the next one, and drop the lease."""
    cur = conn.execute(
        """
        UPDATE sources
        SET lease_owner = NULL, lease_expires_at = NULL,
            last_success_at = now(), failure_count = 0, last_error = NULL,
            cursor = COALESCE(%(cursor)s::jsonb, cursor),
            next_due_at = now() + make_interval(mins => interval_min),
            updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s
        """,
        {"id": source_id, "owner": owner, "cursor": json_or_none(cursor)},
    )
    conn.commit()
    return cur.rowcount == 1


def release_failure(
    conn: psycopg.Connection, source_id: int, owner: str, error: str, cursor: dict | None = None
) -> bool:
    """Record a failure with exponential backoff plus jitter, and drop the lease.

    `cursor` lets a partially completed run keep its continuation state.
    """
    row = conn.execute(
        "SELECT failure_count, interval_min FROM sources WHERE id = %s AND lease_owner = %s",
        (source_id, owner),
    ).fetchone()
    if row is None:
        conn.commit()
        return False
    delay = backoff_delay(row["failure_count"] + 1, row["interval_min"])
    conn.execute(
        """
        UPDATE sources
        SET lease_owner = NULL, lease_expires_at = NULL,
            failure_count = failure_count + 1,
            last_error = left(%(error)s, 2000),
            cursor = COALESCE(%(cursor)s::jsonb, cursor),
            next_due_at = now() + make_interval(secs => %(delay)s),
            updated_at = now()
        WHERE id = %(id)s AND lease_owner = %(owner)s
        """,
        {
            "id": source_id,
            "owner": owner,
            "error": error,
            "cursor": json_or_none(cursor),
            "delay": delay.total_seconds(),
        },
    )
    conn.commit()
    return True


def backoff_delay(failures: int, interval_min: int, rng: random.Random | None = None) -> timedelta:
    """interval * 2^(failures-1), capped at MAX_BACKOFF, with +/-20% jitter."""
    rng = rng or random.Random()  # noqa: S311 - jitter, not cryptography
    # Limit the exponent first: a source failing for weeks would overflow timedelta
    # before the cap applies, and that crashed the whole run (Dec 2026).
    doublings = min(max(0, failures - 1), 10)
    base = timedelta(minutes=interval_min) * 2**doublings
    base = min(base, MAX_BACKOFF)
    return base * rng.uniform(0.8, 1.2)


def json_or_none(value: dict | None) -> str | None:
    return None if value is None else json.dumps(value)

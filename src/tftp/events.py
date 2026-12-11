"""Cluster items into real-world events, and detect material changes.

Matching, in order:
1. Shared dedupe keys: canonical URL hash, official document IDs (Federal Register
   document number, SEC accession, SAM notice, USAspending award), solicitation or
   contract numbers found in the text, and the X thread (same author, same
   conversation), so a multi-post thread becomes one event and one alert.
2. Same entity and a similar title (token overlap) within 72 hours.

A status change along a development path (e.g. proposed -> awarded) bumps the
event's version, which lets a follow-up alert go out for the same event.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

MATCH_WINDOW = timedelta(hours=72)
TITLE_OVERLAP = 0.5

_CONTRACT_NO = re.compile(
    r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9]{2,}(?:-[A-Z0-9]{2,}){1,4}\b"
)
_OFFICIAL_TYPES = {
    "federal_register_api",
    "sec_edgar",
    "sam_gov_api",
    "usaspending_api",
    "q4_press_api",
}
_STOP = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "by",
    "at",
    "is",
    "are",
    "as",
    "its",
    "new",
    "from",
    "after",
    "over",
    "says",
    "will",
}

# Later stages in each path; moving forward is a material change.
_PATHS = [
    ["proposed", "solicited", "awarded", "modified", "spent"],
    ["filed", "ruled"],
]


@dataclass
class EventMatch:
    event_id: int
    public_id: str
    version: int
    created: bool
    material_change: bool


# Sources whose items are separate stories even when titles match: the same MuckRock
# request is often filed with many agencies, and each answer is its own lead.
OWN_EVENT_TYPES = frozenset({"muckrock_api"})


def dedupe_keys(item: dict[str, Any]) -> list[str]:
    keys = []
    if item.get("url_hash"):
        keys.append(f"url:{item['url_hash']}")
    if item.get("source_type") in _OFFICIAL_TYPES:
        keys.append(f"doc:{item['source_type']}:{item['external_id']}")
    raw = item.get("raw") or {}
    if str(item.get("source_type") or "").startswith("x_"):
        conv, author = raw.get("conversation_id"), raw.get("author_id")
        if conv and author:
            keys.append(f"xthread:{author}:{conv}")
    for field in ("solicitation", "award_id"):
        if raw.get(field):
            keys.append(f"no:{str(raw[field]).upper()}")
    text = f"{item.get('title') or ''} {item.get('excerpt') or ''}"
    for match in _CONTRACT_NO.findall(text):
        if len(match) >= 7:
            keys.append(f"no:{match}")
    return sorted(set(keys))


def _tokens(title: str | None) -> set[str]:
    return {
        w for w in re.findall(r"[a-z0-9]+", (title or "").lower()) if w not in _STOP and len(w) > 2
    }


def _overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def is_material(old: str, new: str) -> bool:
    for path in _PATHS:
        if old in path and new in path:
            return path.index(new) > path.index(old)
    return False


def match_or_create(
    conn: psycopg.Connection,
    item: dict[str, Any],
    *,
    title: str,
    entities: list[str],
    status: str,
    jurisdiction: str | None,
    now: datetime,
) -> EventMatch:
    keys = dedupe_keys(item)
    event = None
    if keys:
        event = conn.execute(
            "SELECT * FROM events WHERE dedupe_keys && %s ORDER BY last_seen_at DESC LIMIT 1",
            (keys,),
        ).fetchone()
    if event is None and entities and item.get("source_type") not in OWN_EVENT_TYPES:
        tokens = _tokens(title)
        candidates = conn.execute(
            "SELECT * FROM events WHERE entities && %s AND last_seen_at >= %s "
            "ORDER BY last_seen_at DESC LIMIT 50",
            (entities, now - MATCH_WINDOW),
        ).fetchall()
        for cand in candidates:
            if _overlap(tokens, _tokens(cand["title"])) >= TITLE_OVERLAP:
                event = cand
                break
    if event is None:
        public_id = "E" + secrets.token_hex(3).upper()
        row = conn.execute(
            """
            INSERT INTO events (public_id, title, entities, jurisdiction, status, dedupe_keys,
                                event_at, first_seen_at, last_seen_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, public_id, version
            """,
            (
                public_id,
                title[:300],
                entities,
                jurisdiction,
                status,
                keys,
                item.get("event_at") or item.get("published_at"),
                now,
                now,
            ),
        ).fetchone()
        return EventMatch(row["id"], row["public_id"], row["version"], True, False)

    material = is_material(event["status"], status)
    row = conn.execute(
        """
        UPDATE events SET
            dedupe_keys = ARRAY(SELECT DISTINCT unnest(dedupe_keys || %s::text[])),
            entities = ARRAY(SELECT DISTINCT unnest(entities || %s::text[])),
            last_seen_at = %s,
            status = CASE WHEN %s THEN %s ELSE status END,
            title = CASE WHEN %s THEN %s ELSE title END,
            version = version + CASE WHEN %s THEN 1 ELSE 0 END
        WHERE id = %s RETURNING id, public_id, version
        """,
        (keys, entities, now, material, status, material, title[:300], material, event["id"]),
    ).fetchone()
    return EventMatch(row["id"], row["public_id"], row["version"], False, material)

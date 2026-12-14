"""Source and keyword management for the staff dashboard.

Edits are stored twice on purpose: in the live `sources` columns (so the next run uses
them) and in `sources.overrides` (so the YAML sync on every run doesn't undo them).
Every change is written to `settings_history` with a `source:` or `topic:` key, so it
appears in the dashboard's change log.

Rules (CLAUDE.md):
- Turning ON an X account or X search is admin-only, and an account needs its stable ID.
- A source staff added on the dashboard can be turned on only after a live test on the
  dashboard found items within the last 7 days.
- Adding an X account is admin-only; looking up its ID is one paid X call (~$0.01).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import psycopg

from tftp.config import Settings
from tftp.dates import classify_freshness
from tftp.net import ResponseTooLargeError, UnsafeURLError

FIELDS = ("enabled", "interval_min", "priority", "note", "name")
DASHBOARD_TYPES = ("rss", "webpage")
TEST_VALID_DAYS = 7
MAX_TERMS = 300
MAX_TERM_LEN = 120
_ID = re.compile(r"^[a-z0-9_]{3,40}$")
_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_GROUP = re.compile(r"^[a-z0-9_]{2,40}$")
_CLIENT = re.compile(r"^[a-z0-9-]{2,40}$")


class SourceError(ValueError):
    """An edit that can't be made; the message is shown to staff."""


@dataclass(frozen=True)
class Actor:
    label: str
    role: str  # "admin" or "editor"

    @property
    def admin(self) -> bool:
        return self.role == "admin"


def get(conn: psycopg.Connection, key: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM sources WHERE key = %s AND in_registry", (key,)).fetchone()
    if row is None:
        raise SourceError(f"no source {key}")
    return row


def list_keys(row: dict[str, Any]) -> list[str]:
    """Config settings that are lists of words (search terms, Legistar cities...)."""
    return sorted(
        k
        for k, v in (row["config"] or {}).items()
        if isinstance(v, list) and all(isinstance(x, str) for x in v)
    )


def _log(
    conn: psycopg.Connection, key: str, old: Any, new: Any, actor: Actor, note: str | None
) -> None:
    conn.execute(
        "INSERT INTO settings_history (key, old_value, new_value, changed_by, note) "
        "VALUES (%s, %s::jsonb, %s::jsonb, %s, %s)",
        (key, json.dumps(old), json.dumps(new), actor.label, note),
    )


def _recent_ok_test(row: dict[str, Any], now: datetime) -> bool:
    t = row.get("last_test") or {}
    if not (t.get("ok") and t.get("items", 0) > 0 and t.get("at")):
        return False
    return now - datetime.fromisoformat(t["at"]) <= timedelta(days=TEST_VALID_DAYS)


def parse_field(field: str, raw: str) -> Any:
    raw = raw.strip()
    if field == "enabled":
        if raw not in ("true", "false"):
            raise SourceError("enabled must be on or off")
        return raw == "true"
    if field == "interval_min":
        if not raw.isdigit() or not 5 <= int(raw) <= 10080:
            raise SourceError("interval must be 5 to 10080 minutes")
        return int(raw)
    if field == "priority":
        if not raw.isdigit() or not 0 <= int(raw) <= 100:
            raise SourceError("priority must be 0 to 100")
        return int(raw)
    if field == "note":
        return raw[:300]
    if field == "name":
        if not 2 <= len(raw) <= 80:
            raise SourceError("display name must be 2 to 80 characters")
        return raw
    raise SourceError(f"{field} can't be changed here")


def edit_field(
    conn: psycopg.Connection,
    key: str,
    field: str,
    raw: str,
    actor: Actor,
    now: datetime | None = None,
) -> None:
    now = now or datetime.now(UTC)
    row = get(conn, key)
    value = parse_field(field, raw)
    if value == row[field]:
        return
    if field == "enabled" and value:
        if row["source_type"].startswith("x_"):
            if not actor.admin:
                raise SourceError("only admins can turn on X accounts and searches (paid)")
            if row["source_type"] == "x_account" and not row["external_id"]:
                raise SourceError("look up this account's X ID first")
        elif row["origin"] == "dashboard" and not _recent_ok_test(row, now):
            raise SourceError("run a test that finds items before turning this source on")
    overrides = dict(row["overrides"] or {})
    overrides[field] = value
    conn.execute(
        f"UPDATE sources SET {field} = %s, overrides = %s::jsonb, updated_at = now(), "  # noqa: S608
        "next_due_at = CASE WHEN %s THEN now() ELSE next_due_at END WHERE id = %s",
        (value, json.dumps(overrides), field == "enabled" and value is True, row["id"]),
    )
    _log(conn, f"source:{key}:{field}", row[field], value, actor, None)


def parse_terms(cfg_key: str, text: str) -> list[str]:
    terms = list(dict.fromkeys(t.strip() for t in text.splitlines() if t.strip()))
    if not terms:
        raise SourceError("enter at least one line")
    if len(terms) > MAX_TERMS:
        raise SourceError(f"at most {MAX_TERMS} lines")
    for t in terms:
        if len(t) > MAX_TERM_LEN:
            raise SourceError(f"too long: {t[:40]}…")
        if cfg_key == "clients" and not _CLIENT.match(t):
            raise SourceError(f"not a Legistar client name: {t}")
    return terms


def edit_list(conn: psycopg.Connection, key: str, cfg_key: str, text: str, actor: Actor) -> None:
    row = get(conn, key)
    if cfg_key not in list_keys(row):
        raise SourceError(f"{cfg_key} isn't a list setting of this source")
    terms = parse_terms(cfg_key, text)
    old = row["config"][cfg_key]
    if terms == old:
        return
    config = {**row["config"], cfg_key: terms}
    overrides = dict(row["overrides"] or {})
    overrides["config"] = {**overrides.get("config", {}), cfg_key: terms}
    conn.execute(
        "UPDATE sources SET config = %s::jsonb, overrides = %s::jsonb, updated_at = now() "
        "WHERE id = %s",
        (json.dumps(config), json.dumps(overrides), row["id"]),
    )
    _log(conn, f"source:{key}:{cfg_key}", old, terms, actor, None)


def add_direct(
    conn: psycopg.Connection,
    actor: Actor,
    source_type: str,
    source_id: str,
    url: str,
    entity: str = "",
    interval_min: str = "60",
    link_pattern: str = "",
    display_name: str = "",
) -> str:
    """Add an RSS feed or web page, switched off until a test finds items."""
    if source_type not in DASHBOARD_TYPES:
        raise SourceError("only RSS feeds and web pages can be added here")
    source_id = source_id.strip().lower()
    if not _ID.match(source_id):
        raise SourceError("short name: 3-40 lowercase letters, digits or _")
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        raise SourceError("enter a full http(s) address, e.g. https://example.org/feed")
    # Public-address checks happen on every fetch (tftp.net), including the test.
    interval = parse_field("interval_min", interval_min)
    name = parse_field("name", display_name) if display_name.strip() else source_id
    config: dict[str, Any] = {}
    if source_type == "webpage":
        if not link_pattern.strip():
            raise SourceError("web pages need a link pattern (which links are articles)")
        try:
            re.compile(link_pattern)
        except re.error as exc:
            raise SourceError(f"link pattern isn't a valid pattern: {exc}") from exc
        config = {"link_pattern": link_pattern.strip(), "max_detail_fetches": 5}
    key = f"{source_type}:{source_id}"
    entity = entity.strip().lower()
    try:
        conn.execute(
            """
            INSERT INTO sources (key, source_type, name, url, group_name, entities, priority,
                                 provenance, config, enabled, interval_min, origin, note)
            VALUES (%s, %s, %s, %s, 'dashboard', %s, 60, 'secondary', %s::jsonb, false, %s,
                    'dashboard', %s)
            """,
            (
                key,
                source_type,
                name,
                url,
                [entity] if entity else [],
                json.dumps(config),
                interval,
                f"added by {actor.label}",
            ),
        )
    except psycopg.errors.UniqueViolation as exc:
        conn.rollback()
        raise SourceError(f"{key} already exists") from exc
    _log(conn, f"source:{key}:added", None, {"url": url, "type": source_type}, actor, None)
    return key


def add_x_account(conn: psycopg.Connection, actor: Actor, handle: str) -> str:
    if not actor.admin:
        raise SourceError("only admins can add X accounts")
    handle = handle.strip().removeprefix("@")
    if not _HANDLE.match(handle):
        raise SourceError("not a valid X handle")
    key = f"x:{handle.lower()}"
    try:
        conn.execute(
            """
            INSERT INTO sources (key, source_type, name, url, handle, group_name, priority,
                                 enabled, interval_min, origin, note)
            VALUES (%s, 'x_account', %s, %s, %s, 'dashboard', 50, false, 15, 'dashboard', %s)
            """,
            (key, f"@{handle}", f"https://x.com/{handle}", handle, f"added by {actor.label}"),
        )
    except psycopg.errors.UniqueViolation as exc:
        conn.rollback()
        raise SourceError(f"@{handle} is already a source") from exc
    _log(conn, f"source:{key}:added", None, {"handle": handle}, actor, None)
    return key


def lookup_x_id(conn: psycopg.Connection, settings: Settings, key: str, actor: Actor) -> str:
    """One paid X user lookup (about X_PRICE_USER_READ), within the X budget."""
    from tftp.adapters import x
    from tftp.budget import BudgetExceededError
    from tftp.dispatch import AdapterSkippedError

    if not actor.admin:
        raise SourceError("only admins can run paid X lookups")
    row = get(conn, key)
    if row["source_type"] != "x_account":
        raise SourceError("not an X account")
    if row["external_id"]:
        return row["external_id"]
    if not settings.x_api_bearer_token:
        raise SourceError("add X_API_BEARER_TOKEN to the dashboard service to look up IDs")
    try:
        found = x.resolve_user_ids(conn, settings, [row["handle"]])
    except AdapterSkippedError as exc:
        raise SourceError(f"X lookups are off: {exc}") from exc
    except BudgetExceededError as exc:
        raise SourceError(f"X budget reached: {exc}") from exc
    except Exception as exc:
        raise SourceError(f"X lookup failed: {type(exc).__name__}") from exc
    info = found.get(row["handle"].lower()) or {}
    if "id" not in info:
        raise SourceError(f"X has no account @{row['handle']}: {info.get('error', 'not found')}")
    if info.get("protected"):
        raise SourceError(f"@{row['handle']} is protected (not public); it can't be read")
    conn.execute(
        "UPDATE sources SET external_id = %s, updated_at = now() WHERE id = %s",
        (info["id"], row["id"]),
    )
    _log(conn, f"source:{key}:x_id", None, info["id"], actor, "paid X lookup")
    return info["id"]


def fetch_x_names(
    conn: psycopg.Connection, settings: Settings, actor: Actor
) -> list[tuple[str, str | None, str]]:
    """Paid batched X lookup that names every X account still shown as its @handle.

    Costs about X_PRICE_USER_READ per account found, within the X budget. A name typed
    on the dashboard is never replaced. Returns (key, name or None, message) rows.
    """
    from tftp.adapters import x

    if not actor.admin:
        raise SourceError("only admins can run paid X lookups")
    rows = conn.execute(
        "SELECT id, key, handle, name, overrides FROM sources "
        "WHERE source_type = 'x_account' AND in_registry AND NOT (overrides ? 'name') "
        "AND name = '@' || handle ORDER BY handle"
    ).fetchall()
    if not rows:
        return []
    found = x.resolve_user_ids(conn, settings, [r["handle"] for r in rows])
    out: list[tuple[str, str | None, str]] = []
    for r in rows:
        info = found.get(r["handle"].lower()) or {}
        name = (info.get("name") or "")[:80]
        if len(name) < 2:
            out.append((r["key"], None, info.get("error") or "no name returned"))
            continue
        overrides = dict(r["overrides"] or {})
        overrides["name"] = name
        conn.execute(
            "UPDATE sources SET name = %s, overrides = %s::jsonb, updated_at = now() WHERE id = %s",
            (name, json.dumps(overrides), r["id"]),
        )
        _log(conn, f"source:{r['key']}:name", r["name"], name, actor, "X display name lookup")
        out.append((r["key"], name, "ok"))
    return out


def run_test(
    conn: psycopg.Connection, settings: Settings, key: str, actor: Actor
) -> dict[str, Any]:
    """Fetch and parse the source live (no items stored) and record the outcome."""
    from tftp.adapters import COLLECTORS
    from tftp.adapters.base import AdapterError

    row = get(conn, key)
    collect = COLLECTORS.get(row["source_type"])
    if collect is None:
        raise SourceError("this source type can't be tested here (paid or not testable)")
    now = datetime.now(UTC)
    items: list[dict[str, Any]] = []
    error = None
    try:
        for item in collect(None, dict(row), {}, now, settings):
            fresh = classify_freshness(
                item.published_at,
                item.date_status,
                now,
                settings.breaking_window_hours,
                settings.standard_window_hours,
            )
            items.append(
                {
                    "title": item.title,
                    "url": item.url,
                    "published_at": item.published_at,
                    "date_status": str(item.date_status),
                    "freshness": str(fresh),
                }
            )
    except (AdapterError, UnsafeURLError, ResponseTooLargeError, httpx.HTTPError) as exc:
        error = f"{type(exc).__name__}: {exc}"[:300]
    result = {
        "at": now.isoformat(),
        "ok": error is None,
        "items": len(items),
        "error": error,
        "by": actor.label,
    }
    conn.execute(
        "UPDATE sources SET last_test = %s::jsonb WHERE id = %s", (json.dumps(result), row["id"])
    )
    return {**result, "rows": items[:50]}


# --- topic keywords -----------------------------------------------------------------


def topic_groups(conn: psycopg.Connection) -> dict[str, list[dict[str, Any]]]:
    """Every keyword group with its effective terms and where they come from."""
    from tftp.screening import apply_overrides, default_screener

    base = default_screener().config
    rows = conn.execute("SELECT * FROM topic_overrides").fetchall()
    eff = apply_overrides(base, rows)
    edited = {(r["kind"], r["name"]): r for r in rows}
    out: dict[str, list[dict[str, Any]]] = {"entity": [], "topic": []}
    for kind, yaml_groups, eff_groups in (
        ("entity", base.entities, eff.entities),
        ("topic", base.topics, eff.topics),
    ):
        for name in sorted(set(yaml_groups) | {n for k, n in edited if k == kind}):
            r = edited.get((kind, name))
            out[kind].append(
                {
                    "name": name,
                    "terms": eff_groups.get(name, []),
                    "weak": name in eff.weak_topics,
                    "edited_by": r["updated_by"] if r else None,
                    "edited_at": r["updated_at"] if r else None,
                    "in_yaml": name in yaml_groups,
                }
            )
    return out


def edit_topic(
    conn: psycopg.Connection,
    actor: Actor,
    kind: str,
    name: str,
    text: str,
    weak: bool = False,
) -> None:
    """Replace a keyword group's phrases. Empty text switches the group off."""
    if kind not in ("entity", "topic"):
        raise SourceError("unknown keyword kind")
    name = name.strip().lower()
    if not _GROUP.match(name):
        raise SourceError("group name: 2-40 lowercase letters, digits or _")
    terms = list(dict.fromkeys(t.strip().lower() for t in text.splitlines() if t.strip()))
    if len(terms) > MAX_TERMS:
        raise SourceError(f"at most {MAX_TERMS} phrases")
    for t in terms:
        if len(t) < 2 or len(t) > MAX_TERM_LEN:
            raise SourceError(f"phrases must be 2-{MAX_TERM_LEN} characters: {t[:40]}")
    before = next(
        (g for g in topic_groups(conn)[kind] if g["name"] == name),
        {"terms": [], "weak": False},
    )
    weak = weak and kind == "topic"
    if before["terms"] == terms and before["weak"] == weak:
        return
    conn.execute(
        """
        INSERT INTO topic_overrides (kind, name, terms, weak, updated_by)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (kind, name) DO UPDATE SET terms = EXCLUDED.terms,
            weak = EXCLUDED.weak, updated_by = EXCLUDED.updated_by, updated_at = now()
        """,
        (kind, name, terms, weak, actor.label),
    )
    _log(
        conn,
        f"{kind}:{name}",
        {"terms": before["terms"], "weak": before["weak"]},
        {"terms": terms, "weak": weak},
        actor,
        None,
    )

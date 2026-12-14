"""Source registry: load and validate config/sources.yaml, sync it into the database.

The YAML file seeds *what* to monitor. Staff can change a source's on/off switch,
interval, priority, note and list settings (search terms, Legistar cities) from the
dashboard; those edits live in `sources.overrides` and the sync applies them on top of
the YAML values. Sources staff add on the dashboard (origin 'dashboard') are never
retired by the sync. The database owns runtime state (cursors, resolved IDs, failure
counts, leases), and sync never overwrites that state.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import psycopg
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "sources.yaml"

_HANDLE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_KEY_ID = re.compile(r"^[a-z0-9_]+$")

PRIORITY_BY_NOTE = {
    "high": 80,
    "medium": 60,
    "review": 40,
    "review / low": 30,
}

Provenance = Literal[
    "primary", "official", "original_reporting", "secondary", "commentary", "unknown"
]


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class XAccount(_Base):
    handle: str
    name: str | None = None  # display name on the dashboard; the handle when unset
    url: str | None = None
    group: str
    note: str = ""
    user_id: str | None = None
    enabled: bool = False
    interval_min: int = Field(default=15, ge=5)
    topics: list[str] = Field(default_factory=list)
    priority: int | None = Field(default=None, ge=0, le=100)
    provenance: Provenance = "unknown"

    @field_validator("handle")
    @classmethod
    def _valid_handle(cls, v: str) -> str:
        if not _HANDLE.match(v):
            raise ValueError(f"invalid X handle: {v!r}")
        return v

    @field_validator("user_id", mode="before")
    @classmethod
    def _id_as_text(cls, v: Any) -> Any:
        # X IDs exceed float precision; insist they are written as strings.
        if isinstance(v, int | float):
            raise ValueError("user_id must be quoted as a string")
        return v

    @property
    def key(self) -> str:
        return f"x:{self.handle.lower()}"

    def resolved_priority(self) -> int:
        if self.priority is not None:
            return self.priority
        return PRIORITY_BY_NOTE.get(self.note.strip().lower(), 50)


class XSearch(_Base):
    id: str
    name: str | None = None
    query: str
    enabled: bool = False
    interval_min: int = Field(default=180, ge=5)
    max_results: int = Field(default=10, ge=10, le=100)
    daily_post_cap: int = Field(default=30, ge=0)
    topics: list[str] = Field(default_factory=list)

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not _KEY_ID.match(v):
            raise ValueError(f"invalid id: {v!r}")
        return v

    @property
    def key(self) -> str:
        return f"x_search:{self.id}"


DirectType = Literal[
    "rss",
    "webpage",
    "q4_press_api",
    "sec_edgar",
    "federal_register_api",
    "usaspending_api",
    "sam_gov_api",
    "congress_gov_api",
    "legistar_api",
    "gdelt_api",
    "muckrock_api",
    "other",
]


class DirectSource(_Base):
    model_config = ConfigDict(extra="allow")  # adapter-specific settings go to `config`

    id: str
    name: str | None = None  # plain-English display name; the id when unset
    type: DirectType
    url: str | None = None
    entity: str | None = None
    enabled: bool = False
    interval_min: int = Field(default=60, ge=5)
    topics: list[str] = Field(default_factory=list)
    priority: int = Field(default=60, ge=0, le=100)
    provenance: Provenance = "official"

    @field_validator("id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        if not _KEY_ID.match(v):
            raise ValueError(f"invalid id: {v!r}")
        return v

    @field_validator("url")
    @classmethod
    def _https(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith(("https://", "http://")):
            raise ValueError("url must be http(s)")
        return v

    @property
    def key(self) -> str:
        return f"{self.type}:{self.id}"

    def adapter_config(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class Registry(_Base):
    version: Literal[1]
    x_accounts: list[XAccount] = Field(default_factory=list)
    x_searches: list[XSearch] = Field(default_factory=list)
    direct_sources: list[DirectSource] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_keys(self) -> Registry:
        keys = [s.key for s in self.all_sources()]
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        if dupes:
            raise ValueError(f"duplicate sources: {', '.join(dupes)}")
        return self

    def all_sources(self) -> list[XAccount | XSearch | DirectSource]:
        return [*self.x_accounts, *self.x_searches, *self.direct_sources]


def load_registry(path: Path = DEFAULT_PATH) -> Registry:
    with path.open() as fh:
        data = yaml.safe_load(fh)
    return Registry.model_validate(data)


@dataclass
class SyncResult:
    inserted: int = 0
    updated: int = 0
    retired: int = 0


def source_row(src: XAccount | XSearch | DirectSource) -> dict[str, Any]:
    if isinstance(src, XAccount):
        return {
            "key": src.key,
            "source_type": "x_account",
            "name": src.name or f"@{src.handle}",
            "url": src.url or f"https://x.com/{src.handle}",
            "handle": src.handle,
            "query": None,
            "external_id": src.user_id,
            "group_name": src.group,
            "note": src.note,
            "topics": src.topics,
            "entities": [],
            "priority": src.resolved_priority(),
            "provenance": src.provenance,
            "config": {},
            "enabled": src.enabled,
            "interval_min": src.interval_min,
        }
    if isinstance(src, XSearch):
        return {
            "key": src.key,
            "source_type": "x_search",
            "name": src.name or f"X search: {src.id}",
            "url": None,
            "handle": None,
            "query": src.query,
            "external_id": None,
            "group_name": "x_search",
            "note": None,
            "topics": src.topics,
            "entities": [],
            "priority": 50,
            "provenance": "unknown",
            "config": {"max_results": src.max_results, "daily_post_cap": src.daily_post_cap},
            "enabled": src.enabled,
            "interval_min": src.interval_min,
        }
    return {
        "key": src.key,
        "source_type": src.type,
        "name": src.name or src.id,
        "url": src.url,
        "handle": None,
        "query": None,
        "external_id": None,
        "group_name": "direct",
        "note": None,
        "topics": src.topics,
        "entities": [src.entity] if src.entity else [],
        "priority": src.priority,
        "provenance": src.provenance,
        "config": src.adapter_config(),
        "enabled": src.enabled,
        "interval_min": src.interval_min,
    }


_UPSERT = """
INSERT INTO sources (key, source_type, name, url, handle, query, external_id, group_name, note,
                     topics, entities, priority, provenance, config, enabled, interval_min,
                     in_registry)
VALUES (%(key)s, %(source_type)s, %(name)s, %(url)s, %(handle)s, %(query)s, %(external_id)s,
        %(group_name)s, %(note)s, %(topics)s, %(entities)s, %(priority)s, %(provenance)s,
        %(config)s, %(enabled)s, %(interval_min)s, true)
ON CONFLICT (key) DO UPDATE SET
    source_type  = EXCLUDED.source_type,
    name         = COALESCE(sources.overrides->>'name', EXCLUDED.name),
    url          = EXCLUDED.url,
    handle       = EXCLUDED.handle,
    query        = EXCLUDED.query,
    -- never clobber a resolved ID with a null from YAML
    external_id  = COALESCE(EXCLUDED.external_id, sources.external_id),
    group_name   = EXCLUDED.group_name,
    -- dashboard edits (sources.overrides) win over the YAML value of the same field
    note         = COALESCE(sources.overrides->>'note', EXCLUDED.note),
    topics       = EXCLUDED.topics,
    entities     = EXCLUDED.entities,
    priority     = COALESCE((sources.overrides->>'priority')::smallint, EXCLUDED.priority),
    provenance   = EXCLUDED.provenance,
    config       = EXCLUDED.config || COALESCE(sources.overrides->'config', '{}'::jsonb),
    enabled      = COALESCE((sources.overrides->>'enabled')::boolean, EXCLUDED.enabled),
    interval_min = COALESCE((sources.overrides->>'interval_min')::integer,
                            EXCLUDED.interval_min),
    origin       = 'yaml',
    in_registry  = true,
    updated_at   = now()
RETURNING (xmax = 0) AS inserted
"""


def sync_registry(conn: psycopg.Connection, registry: Registry) -> SyncResult:
    """Upsert every registry source; mark sources missing from YAML as retired.

    Idempotent: running it twice changes nothing the second time except updated_at.
    """
    result = SyncResult()
    keys = []
    with conn.transaction():
        for src in registry.all_sources():
            row = source_row(src)
            row["config"] = json.dumps(row["config"])
            keys.append(row["key"])
            rec = conn.execute(_UPSERT, row).fetchone()
            if rec["inserted"]:
                result.inserted += 1
            else:
                result.updated += 1
        retired = conn.execute(
            """
            UPDATE sources SET in_registry = false, enabled = false, updated_at = now()
            WHERE in_registry AND origin = 'yaml' AND NOT (key = ANY(%s))
            """,
            (keys,),
        )
        result.retired = retired.rowcount
    return result

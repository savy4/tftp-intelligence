"""Minimal SQL migration runner.

Files in migrations/ named NNN_description.sql are applied in order, each in its
own transaction. Applied versions and checksums are recorded so an edited,
already-applied migration is detected instead of silently ignored.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "migrations"
_NAME = re.compile(r"^(\d{3,})_[a-z0-9_]+\.sql$")
_LOCK_ID = 7_301_157  # arbitrary advisory-lock key for migrations


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


class MigrationError(RuntimeError):
    pass


def load_migrations(directory: Path = DEFAULT_DIR) -> list[Migration]:
    migrations = []
    for path in sorted(directory.glob("*.sql")):
        match = _NAME.match(path.name)
        if not match:
            raise MigrationError(f"bad migration filename: {path.name}")
        migrations.append(Migration(int(match.group(1)), path.name, path.read_text()))
    versions = [m.version for m in migrations]
    if len(versions) != len(set(versions)):
        raise MigrationError("duplicate migration version numbers")
    return migrations


def _ensure_table(conn: psycopg.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    integer PRIMARY KEY,
            name       text NOT NULL,
            checksum   text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def applied(conn: psycopg.Connection) -> dict[int, dict]:
    _ensure_table(conn)
    rows = conn.execute("SELECT version, name, checksum FROM schema_migrations").fetchall()
    return {r["version"]: r for r in rows}


def migrate(conn: psycopg.Connection, directory: Path = DEFAULT_DIR) -> list[str]:
    """Apply pending migrations. Returns the names applied."""
    migrations = load_migrations(directory)
    conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
    try:
        done = applied(conn)
        conn.commit()
        for m in migrations:
            if m.version in done and done[m.version]["checksum"] != m.checksum:
                raise MigrationError(f"{m.name} was edited after being applied")
        newly: list[str] = []
        for m in migrations:
            if m.version in done:
                continue
            with conn.transaction():
                conn.execute(m.sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                    (m.version, m.name, m.checksum),
                )
            newly.append(m.name)
        return newly
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
        conn.commit()


def pending(conn: psycopg.Connection, directory: Path = DEFAULT_DIR) -> list[str]:
    done = applied(conn)
    return [m.name for m in load_migrations(directory) if m.version not in done]

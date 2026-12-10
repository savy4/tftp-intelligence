"""Database connection helpers (plain Postgres via psycopg 3)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row


@contextmanager
def connect(database_url: str) -> Iterator[psycopg.Connection]:
    """Open a connection with dict rows; commit on success, roll back on error."""
    conn = psycopg.connect(
        database_url,
        row_factory=dict_row,
        connect_timeout=10,
        application_name="tftp-intelligence",
    )
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()

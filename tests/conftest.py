"""Shared fixtures. DB tests need TEST_DATABASE_URL pointing at a disposable database.

The test database is wiped (schema public dropped) before each DB test.
Never point TEST_DATABASE_URL at a real database.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg
import pytest
from psycopg.rows import dict_row

from tftp import migrate
from tftp.config import Settings

pytest_plugins = ["tests.web_support"]

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Keep the developer's real .env and environment out of tests."""
    for key in list(os.environ):
        if key.upper() in {name.upper() for name in Settings.model_fields}:
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("FEED_PAUSED_UNTIL", "off")  # the shipped default may be a real pause
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _no_real_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must never reach the network: any real DNS lookup fails loudly."""
    from tftp import net

    def refuse(host: str) -> list[str]:
        raise AssertionError(f"test tried to resolve {host!r}; mock the HTTP layer")

    monkeypatch.setattr(net, "system_resolver", refuse)
    from tftp.adapters import base

    monkeypatch.setattr(base, "HTTP", base.Http(resolver=refuse))


def _fresh(url: str) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


@pytest.fixture
def db_url() -> str:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    _fresh(TEST_DATABASE_URL)
    return TEST_DATABASE_URL


@pytest.fixture
def conn(db_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(db_url, row_factory=dict_row) as c:
        migrate.migrate(c)
        yield c


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)

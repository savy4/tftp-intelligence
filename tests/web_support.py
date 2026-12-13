"""Shared helpers and the `web` fixture for dashboard tests (registered in conftest)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from tests.helpers import settings_with
from tftp import db
from tftp.web import auth
from tftp.web.app import create_app

WEB_ENV = {
    "database_url": "postgresql://unused",  # replaced by the test connection
    "dashboard_base_url": "https://dash.example",
    "dashboard_session_secret": "s" * 40,
    "telegram_login_client_id": "7000000001",
    "telegram_login_client_secret": "login-secret-value-123",
    "telegram_admin_chat_id": "631000001",
    "x_api_bearer_token": "xtok-secret-should-never-show",
}
MATT = {"sub": "abc", "id": 631000001, "preferred_username": "matt", "name": "Matt"}
JASON = {"sub": "def", "id": 555000002, "preferred_username": "JasonR", "name": "Jason"}
STRANGER = {"sub": "ghi", "id": 999000003, "preferred_username": "stranger", "name": "X"}


class FakeOidc:
    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.fail = False

    def authorize_url(self, pending: auth.Pending, redirect_uri: str) -> str:
        return f"https://oauth.telegram.org/auth?state={pending.state}&r={redirect_uri}"

    def exchange(self, code: str, pending: auth.Pending, redirect_uri: str) -> dict[str, Any]:
        assert redirect_uri == "https://dash.example/auth/callback"
        if self.fail:
            raise auth.AuthError("bad token")
        return self.claims


@pytest.fixture
def web(db_url, conn, monkeypatch):
    s = settings_with(monkeypatch, **WEB_ENV)
    oidc = FakeOidc()
    app = create_app(s, oidc=oidc, connect=lambda: db.connect(db_url))
    client = TestClient(app, base_url="https://dash.example")
    return SimpleNamespace(client=client, oidc=oidc, conn=conn, settings=s)


def sign_in(web, claims, state_override: str | None = None):
    web.oidc.claims = claims
    start = web.client.get("/auth/start", follow_redirects=False)
    assert start.status_code == 303
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    return web.client.get(
        "/auth/callback",
        params={"code": "c", "state": state_override or state},
        follow_redirects=False,
    )


def csrf(web) -> str:
    html = web.client.get("/").text
    return html.split('name="csrf" value="')[1].split('"')[0]

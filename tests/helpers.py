"""Test helpers: mocked HTTP routing for adapters and AI."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from tftp.adapters import base
from tftp.config import Settings

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

Route = Callable[[httpx.Request], httpx.Response]


class MockHttp:
    def __init__(self) -> None:
        self.routes: list[tuple[str, Route]] = []
        self.calls: list[httpx.Request] = []

    def add(self, prefix: str, respond: Route) -> None:
        self.routes.insert(0, (prefix, respond))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        url = str(request.url)
        for prefix, respond in self.routes:
            if url.startswith(prefix):
                return respond(request)
        return httpx.Response(404)


def install(monkeypatch: pytest.MonkeyPatch, now: datetime = NOW) -> MockHttp:
    mock = MockHttp()
    client = httpx.Client(transport=httpx.MockTransport(mock.handler), follow_redirects=False)
    monkeypatch.setattr(
        base, "HTTP", base.Http(client=client, resolver=lambda h: ["93.184.215.14"])
    )
    monkeypatch.setattr(base, "utcnow", lambda: now)
    return mock


def settings_with(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for k, v in env.items():
        monkeypatch.setenv(k.upper(), v)
    return Settings(_env_file=None)


X_ENV = {
    "x_api_enabled": "true",
    "x_api_bearer_token": "xtok-secret-123456",
    "x_price_post_read": "0.005",
    "x_price_user_read": "0.01",
}

AI_ENV = {
    "ai_analysis_enabled": "true",
    "openai_api_key": "sk-test-abcdefghijklmnop",
    "openai_screen_model": "screen-model",
    "openai_analysis_model": "analysis-model",
    "openai_screen_input_per_m": "0.05",
    "openai_screen_output_per_m": "0.25",
    "openai_analysis_input_per_m": "2",
    "openai_analysis_output_per_m": "10",
}

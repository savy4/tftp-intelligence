"""Test helpers: mocked HTTP routing for adapters and AI."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import anthropic
import httpx
import httpx2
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
    "anthropic_api_key": "sk-ant-test-abcdefghijklmnop",
    "anthropic_screen_model": "screen-model",
    "anthropic_analysis_model": "analysis-model",
    "anthropic_screen_input_per_m": "0.1",
    "anthropic_screen_output_per_m": "0.5",
    "anthropic_analysis_input_per_m": "4",
    "anthropic_analysis_output_per_m": "20",
}


class MockClaude:
    """Fake Anthropic Messages API on an httpx2 mock transport (the SDK's HTTP library)."""

    def __init__(self, respond: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]]):
        self.respond = respond
        self.requests: list[dict[str, Any]] = []
        self.headers: list[dict[str, str]] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        self.headers.append({k.lower(): v for k, v in request.headers.items()})
        status, payload = self.respond(body)
        return httpx2.Response(status, json=payload)


def install_claude(
    monkeypatch: pytest.MonkeyPatch,
    respond: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]],
) -> MockClaude:
    from tftp import ai

    mock = MockClaude(respond)

    def make(settings: Settings) -> anthropic.Anthropic:
        assert settings.anthropic_api_key
        return anthropic.Anthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            max_retries=0,
            http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(mock.handler)),
        )

    monkeypatch.setattr(ai, "make_client", make)
    return mock


def claude_message(
    payload: Any,
    *,
    stop_reason: str = "end_turn",
    tokens: tuple[int, int] = (1000, 200),
    searches: int = 0,
    model: str = "analysis-model",
) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    usage: dict[str, Any] = {"input_tokens": tokens[0], "output_tokens": tokens[1]}
    if searches:
        usage["server_tool_use"] = {"web_search_requests": searches}
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}] if stop_reason != "refusal" else [],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }

from decimal import Decimal

import pytest
from pydantic import ValidationError

from tftp.config import Settings


def test_defaults_are_safe():
    s = Settings(_env_file=None)
    assert s.dry_run is True
    assert s.notifications_enabled is False
    assert s.x_api_enabled is False
    assert s.x_keyword_search_enabled is False
    assert s.paid_search_enabled is False
    assert s.ai_analysis_enabled is False
    assert s.x_content_to_ai_enabled is False
    assert s.budget_x_monthly == Decimal("30.00")


def test_env_parsing(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("BUDGET_X_DAILY", "2.50")
    s = Settings(_env_file=None)
    assert s.dry_run is False
    assert s.budget_x_daily == Decimal("2.50")


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"X_KEYWORD_SEARCH_ENABLED": "true"}, "requires X_API_ENABLED"),
        ({"X_API_ENABLED": "true"}, "requires X_API_BEARER_TOKEN"),
        ({"X_CONTENT_TO_AI_ENABLED": "true"}, "requires AI_ANALYSIS_ENABLED"),
        ({"PAID_SEARCH_ENABLED": "true"}, "requires AI_ANALYSIS_ENABLED"),
        ({"AI_ANALYSIS_ENABLED": "true", "ANTHROPIC_API_KEY": "k"}, "ANTHROPIC_SCREEN_MODEL"),
        ({"NOTIFICATIONS_ENABLED": "true", "DRY_RUN": "false"}, "TELEGRAM_BOT_TOKEN"),
        ({"BREAKING_WINDOW_HOURS": "48"}, "cannot exceed"),
    ],
)
def test_invalid_combinations(monkeypatch, env, message):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None)


def test_secrets_hidden_in_repr(monkeypatch):
    monkeypatch.setenv("X_API_BEARER_TOKEN", "supersecrettoken123")
    s = Settings(_env_file=None)
    assert "supersecrettoken123" not in repr(s)
    assert "supersecrettoken123" in s.secret_values()


def test_dispatch_budget_fits_railway_interval(monkeypatch):
    # Railway cron minimum is 5 minutes; a run must finish well inside that.
    monkeypatch.setenv("DISPATCH_TIME_BUDGET_SEC", "400")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)

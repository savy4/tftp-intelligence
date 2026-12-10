"""Typed application settings.

Every setting comes from the environment (or a local .env file). Anything that
costs money or sends messages defaults to OFF, so a fresh checkout is safe.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: SecretStr | None = None

    # Safety switches
    dry_run: bool = True
    notifications_enabled: bool = False
    x_api_enabled: bool = False
    x_keyword_search_enabled: bool = False
    paid_search_enabled: bool = False
    ai_analysis_enabled: bool = False
    x_content_to_ai_enabled: bool = False

    # X API
    x_api_bearer_token: SecretStr | None = None
    x_timeline_bootstrap_max_posts: int = Field(default=10, ge=1, le=100)
    x_include_reposts: bool = False
    x_include_replies: bool = True
    x_include_quotes: bool = True
    x_search_max_results: int = Field(default=10, ge=10, le=100)
    x_search_daily_post_cap: int = Field(default=60, ge=0)
    x_timeline_max_pages_per_run: int = Field(default=3, ge=1, le=20)
    x_timeline_page_size: int = Field(default=20, ge=5, le=100)
    # Prices are configuration, not code: verify in the X Developer Console.
    x_price_post_read: Decimal | None = None
    x_price_user_read: Decimal | None = None

    # OpenAI (model names are configuration, never code)
    openai_api_key: SecretStr | None = None
    openai_screen_model: str | None = None
    openai_analysis_model: str | None = None
    openai_web_search_daily_call_cap: int = Field(default=10, ge=0)
    openai_max_output_tokens: int = Field(default=1200, ge=100, le=8000)
    # USD per 1M tokens and per web search call; verify on OpenAI's pricing page.
    openai_screen_input_per_m: Decimal | None = None
    openai_screen_output_per_m: Decimal | None = None
    openai_analysis_input_per_m: Decimal | None = None
    openai_analysis_output_per_m: Decimal | None = None
    openai_web_search_per_call: Decimal | None = None
    process_batch_size: int = Field(default=50, ge=1, le=500)

    # Telegram
    telegram_bot_token: SecretStr | None = None
    telegram_test_channel_id: str | None = None
    telegram_prod_channel_id: str | None = None
    telegram_admin_chat_id: str | None = None

    # Government APIs
    sam_gov_api_key: SecretStr | None = None
    congress_gov_api_key: SecretStr | None = None
    sec_edgar_user_agent: str | None = None

    # Budgets (USD)
    budget_x_daily: Decimal = Decimal("1.00")
    budget_x_monthly: Decimal = Decimal("30.00")
    budget_openai_daily: Decimal = Decimal("1.00")
    budget_openai_monthly: Decimal = Decimal("20.00")

    # Schedules (minutes)
    interval_rapid_min: int = Field(default=15, ge=5)
    interval_broad_min: int = Field(default=60, ge=5)
    interval_x_search_min: int = Field(default=180, ge=5)
    interval_deep_research_min: int = Field(default=1440, ge=60)
    dispatch_time_budget_sec: int = Field(default=240, ge=10, le=290)
    lease_seconds: int = Field(default=300, ge=30)

    # Editorial windows (hours)
    breaking_window_hours: int = Field(default=6, ge=1)
    standard_window_hours: int = Field(default=24, ge=1)

    log_level: str = "INFO"

    @model_validator(mode="after")
    def _check_consistency(self) -> Settings:
        problems = self.problems()
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def problems(self) -> list[str]:
        """Configuration combinations that are never valid."""
        out: list[str] = []
        if self.x_keyword_search_enabled and not self.x_api_enabled:
            out.append("X_KEYWORD_SEARCH_ENABLED requires X_API_ENABLED")
        if self.x_api_enabled and not self.x_api_bearer_token:
            out.append("X_API_ENABLED requires X_API_BEARER_TOKEN")
        if self.x_api_enabled and (
            self.x_price_post_read is None or self.x_price_user_read is None
        ):
            out.append("X_API_ENABLED requires X_PRICE_POST_READ and X_PRICE_USER_READ")
        if self.x_content_to_ai_enabled and not self.ai_analysis_enabled:
            out.append("X_CONTENT_TO_AI_ENABLED requires AI_ANALYSIS_ENABLED")
        if self.paid_search_enabled and not self.ai_analysis_enabled:
            out.append("PAID_SEARCH_ENABLED requires AI_ANALYSIS_ENABLED")
        if self.ai_analysis_enabled:
            if not self.openai_api_key:
                out.append("AI_ANALYSIS_ENABLED requires OPENAI_API_KEY")
            if not (self.openai_screen_model and self.openai_analysis_model):
                out.append(
                    "AI_ANALYSIS_ENABLED requires OPENAI_SCREEN_MODEL and OPENAI_ANALYSIS_MODEL"
                )
        if self.notifications_enabled and not self.dry_run:
            if not self.telegram_bot_token:
                out.append("live notifications require TELEGRAM_BOT_TOKEN")
            if not self.telegram_admin_chat_id:
                out.append("live notifications require TELEGRAM_ADMIN_CHAT_ID")
        if self.breaking_window_hours > self.standard_window_hours:
            out.append("BREAKING_WINDOW_HOURS cannot exceed STANDARD_WINDOW_HOURS")
        return out

    def warnings(self) -> list[str]:
        """Valid but noteworthy settings, shown by `tftp config validate`."""
        out: list[str] = []
        if not self.database_url:
            out.append("DATABASE_URL is not set")
        if self.notifications_enabled and not self.dry_run:
            out.append("LIVE Telegram delivery is enabled")
        if self.x_api_enabled:
            out.append("X API calls are enabled (paid)")
        if self.paid_search_enabled:
            out.append("OpenAI web search is enabled (paid)")
        return out

    def secret_values(self) -> list[str]:
        """All configured secret strings, for log redaction."""
        values = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                raw = value.get_secret_value()
                if raw:
                    values.append(raw)
        return values

    def require_database_url(self) -> str:
        if not self.database_url:
            raise RuntimeError("DATABASE_URL is not set")
        return self.database_url.get_secret_value()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

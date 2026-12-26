"""Typed application settings.

Every setting comes from the environment (or a local .env file). Anything that
costs money or sends messages defaults to OFF, so a fresh checkout is safe.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# paused_until() for a pause with no end date.
PAUSED_INDEFINITELY = datetime(9999, 1, 1, tzinfo=UTC)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: SecretStr | None = None

    # Pause the whole feed until this local time (ALERT_TIMEZONE), "indefinitely", or "off".
    # While paused, `tftp run` fetches, scores and sends nothing, so it spends nothing; it
    # still purges old X text and saves staff feedback. A dated pause ends by itself.
    # Paused indefinitely by Matt, 26 Dec 2026.
    feed_paused_until: str = "indefinitely"

    # Safety switches
    dry_run: bool = True
    notifications_enabled: bool = False
    x_api_enabled: bool = False
    x_keyword_search_enabled: bool = False
    paid_search_enabled: bool = False
    ai_analysis_enabled: bool = False
    x_content_to_ai_enabled: bool = False
    # Let Claude's cheap screen judge every X post instead of the free keyword filter
    # first (keywords missed a Citizen Lab spyware thread on 10 Dec 2026). Needs AI and
    # X_CONTENT_TO_AI_ENABLED; otherwise the keyword filter still applies.
    ai_screen_all_x: bool = True

    # X API
    x_api_bearer_token: SecretStr | None = None
    x_timeline_bootstrap_max_posts: int = Field(default=10, ge=1, le=100)
    x_include_reposts: bool = False
    x_retention_days: int = Field(default=10, ge=1, le=30)
    # Show X post text in Telegram alerts (private channels only). Off by default.
    x_post_text_in_alerts: bool = False
    # Longer posts get Telegram's link preview instead of a quote.
    x_post_text_max_chars: int = Field(default=600, ge=100, le=3000)
    x_include_replies: bool = True
    x_include_quotes: bool = True
    x_search_max_results: int = Field(default=10, ge=10, le=100)
    x_search_daily_post_cap: int = Field(default=60, ge=0)
    x_timeline_max_pages_per_run: int = Field(default=3, ge=1, le=20)
    x_timeline_page_size: int = Field(default=20, ge=5, le=100)
    # Prices are configuration, not code: verify in the X Developer Console.
    x_price_post_read: Decimal | None = None
    x_price_user_read: Decimal | None = None

    # Anthropic Claude (model names and prices are configuration, never code)
    anthropic_api_key: SecretStr | None = None
    anthropic_screen_model: str | None = None
    anthropic_analysis_model: str | None = None
    anthropic_screen_effort: Literal["low", "medium", "high"] = "low"
    anthropic_analysis_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    anthropic_max_output_tokens: int = Field(default=8000, ge=1000, le=64000)
    anthropic_refusal_fallback: bool = True
    anthropic_web_search_daily_call_cap: int = Field(default=10, ge=0)
    anthropic_web_search_max_uses: int = Field(default=3, ge=1, le=10)
    # USD per 1M tokens and per web search; verify on Anthropic's pricing page.
    anthropic_screen_input_per_m: Decimal | None = None
    anthropic_screen_output_per_m: Decimal | None = None
    anthropic_analysis_input_per_m: Decimal | None = None
    anthropic_analysis_output_per_m: Decimal | None = None
    anthropic_web_search_per_call: Decimal | None = None
    process_batch_size: int = Field(default=50, ge=1, le=500)

    # Telegram
    telegram_bot_token: SecretStr | None = None
    telegram_test_channel_id: str | None = None
    telegram_prod_channel_id: str | None = None
    telegram_admin_chat_id: str | None = None
    telegram_channel: Literal["test", "production"] = "test"
    telegram_max_per_run: int = Field(default=10, ge=1, le=30)
    # Staff feedback: buttons under each alert, and comments from the channel's linked
    # discussion group (the bot must be an admin there to read messages).
    telegram_feedback_enabled: bool = False
    telegram_discussion_group_id: str | None = None
    # Bot username (no @) for the "Suggest a fix" button; button hidden when unset.
    telegram_bot_username: str | None = None

    # Staff dashboard (`tftp web`). Sign-in is Log In with Telegram (OpenID Connect):
    # client ID = the bot's numeric ID, secret from BotFather > Login Widget.
    dashboard_base_url: str | None = None  # e.g. https://tftp-dashboard.up.railway.app
    dashboard_session_secret: SecretStr | None = None
    telegram_login_client_id: str | None = None
    telegram_login_client_secret: SecretStr | None = None
    # Telegram user IDs that are always admins (comma-separated). When empty, the
    # admin chat ID counts (a private chat's ID is the person's user ID).
    dashboard_admin_telegram_ids: str = ""
    dashboard_session_hours: int = Field(default=168, ge=1, le=720)

    # EFF Atlas of Surveillance reference data (weekly refresh). Its CSV is larger than
    # the 2 MB fetch cap, so it has its own cap; off until Matt approves that exception.
    # Boost records and contracts that tracked X accounts discussed in the past week.
    cross_feed_boost: bool = True
    # MuckRock account login. API v2 has no static key: each fetch trades these for a
    # short-lived access token at accounts.muckrock.com (the API answers 401 without one).
    muckrock_username: str | None = None
    muckrock_password: SecretStr | None = None
    atlas_enabled: bool = False
    atlas_csv_url: str = "https://atlasofsurveillance.org/download.csv"
    atlas_max_mb: int = Field(default=25, ge=1, le=100)

    # Alerts
    alert_lanes: str = "breaking,high_priority,investigative"
    alert_max_age_hours: int = Field(default=12, ge=1)
    alert_timezone: str = "America/Chicago"
    delivery_max_attempts: int = Field(default=3, ge=1, le=10)
    # Daily admin health report, sent on the first run at or after this UTC hour.
    health_report_hour_utc: int = Field(default=13, ge=0, le=23)

    # Government APIs
    sam_gov_api_key: SecretStr | None = None
    congress_gov_api_key: SecretStr | None = None
    sec_edgar_user_agent: str | None = None

    # Budgets (USD)
    budget_x_daily: Decimal = Decimal("1.00")
    budget_x_monthly: Decimal = Decimal("30.00")
    budget_anthropic_daily: Decimal = Decimal("1.00")
    budget_anthropic_monthly: Decimal = Decimal("20.00")
    # Ceilings the dashboard can never raise a cap above. Unset = the cap set here in
    # the environment, so raising a cap past its Railway value needs a Railway change.
    budget_ceiling_x_daily: Decimal | None = None
    budget_ceiling_x_monthly: Decimal | None = None
    budget_ceiling_anthropic_daily: Decimal | None = None
    budget_ceiling_anthropic_monthly: Decimal | None = None
    # Comma-separated Claude model IDs the dashboard may choose from. Empty = the
    # dashboard cannot change models.
    anthropic_model_choices: str = ""

    # Scoring thresholds (total out of 100; evidence out of 20)
    score_breaking_min: int = Field(default=85, ge=0, le=100)
    score_high_min: int = Field(default=70, ge=0, le=100)
    score_breaking_min_evidence: int = Field(default=12, ge=0, le=20)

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
            if not self.anthropic_api_key:
                out.append("AI_ANALYSIS_ENABLED requires ANTHROPIC_API_KEY")
            if not (self.anthropic_screen_model and self.anthropic_analysis_model):
                out.append(
                    "AI_ANALYSIS_ENABLED requires ANTHROPIC_SCREEN_MODEL and "
                    "ANTHROPIC_ANALYSIS_MODEL"
                )
            prices = (
                self.anthropic_screen_input_per_m,
                self.anthropic_screen_output_per_m,
                self.anthropic_analysis_input_per_m,
                self.anthropic_analysis_output_per_m,
            )
            if any(p is None for p in prices):
                out.append("AI_ANALYSIS_ENABLED requires the four ANTHROPIC_*_PER_M prices")
        if self.paid_search_enabled and self.anthropic_web_search_per_call is None:
            out.append("PAID_SEARCH_ENABLED requires ANTHROPIC_WEB_SEARCH_PER_CALL")
        if self.notifications_enabled and not self.dry_run:
            if not self.telegram_bot_token:
                out.append("live notifications require TELEGRAM_BOT_TOKEN")
            if not self.telegram_admin_chat_id:
                out.append("live notifications require TELEGRAM_ADMIN_CHAT_ID")
            if self.telegram_channel == "test" and not self.telegram_test_channel_id:
                out.append("TELEGRAM_CHANNEL=test requires TELEGRAM_TEST_CHANNEL_ID")
            if self.telegram_channel == "production" and not self.telegram_prod_channel_id:
                out.append("TELEGRAM_CHANNEL=production requires TELEGRAM_PROD_CHANNEL_ID")
        unknown = set(self.alert_lane_list()) - {
            "breaking",
            "high_priority",
            "investigative",
            "standard",
            "review",
        }
        if unknown:
            out.append(f"ALERT_LANES has unknown lanes: {', '.join(sorted(unknown))}")
        try:
            ZoneInfo(self.alert_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            out.append(f"ALERT_TIMEZONE is not a known time zone: {self.alert_timezone!r}")
        else:
            try:
                self._pause_end()
            except ValueError:
                out.append(
                    'FEED_PAUSED_UNTIL must be like "2026-12-26 06:00", "indefinitely" or "off"'
                )
        if self.database_url and ":6543/" in self.database_url.get_secret_value():
            out.append(
                "DATABASE_URL points at Supabase's transaction pooler (port 6543); use the "
                "session pooler (port 5432), which keeps session locks and prepared statements"
            )
        if self.score_high_min > self.score_breaking_min:
            out.append("SCORE_HIGH_MIN cannot exceed SCORE_BREAKING_MIN")
        if self.breaking_window_hours > self.standard_window_hours:
            out.append("BREAKING_WINDOW_HOURS cannot exceed STANDARD_WINDOW_HOURS")
        return out

    def _pause_end(self) -> datetime | None:
        text = self.feed_paused_until.strip()
        if text.lower() == "off":
            return None
        if text.lower() == "indefinitely":
            return PAUSED_INDEFINITELY
        local = datetime.strptime(text, "%Y-%m-%d %H:%M")
        return local.replace(tzinfo=ZoneInfo(self.alert_timezone)).astimezone(UTC)

    def paused_until(self, now: datetime) -> datetime | None:
        """When the current pause ends (UTC), or None if the feed is not paused."""
        end = self._pause_end()
        return end if end and now < end else None

    def alert_lane_list(self) -> list[str]:
        return [x.strip() for x in self.alert_lanes.split(",") if x.strip()]

    def dashboard_admin_ids(self) -> set[str]:
        ids = {x.strip() for x in self.dashboard_admin_telegram_ids.split(",") if x.strip()}
        if not ids and self.telegram_admin_chat_id and self.telegram_admin_chat_id.isdigit():
            ids = {self.telegram_admin_chat_id}
        return ids

    def web_problems(self) -> list[str]:
        """Settings the dashboard needs before it can start."""
        out = []
        if not self.database_url:
            out.append("DATABASE_URL is not set")
        if not self.dashboard_base_url:
            out.append("DASHBOARD_BASE_URL is not set")
        elif not self.dashboard_base_url.startswith(("https://", "http://localhost")):
            out.append("DASHBOARD_BASE_URL must be https:// (http only for localhost)")
        secret = self.dashboard_session_secret
        if not secret or len(secret.get_secret_value()) < 32:
            out.append("DASHBOARD_SESSION_SECRET must be at least 32 characters")
        if not self.telegram_login_client_id or not self.telegram_login_client_id.isdigit():
            out.append("TELEGRAM_LOGIN_CLIENT_ID must be the bot's numeric ID")
        if not self.telegram_login_client_secret:
            out.append("TELEGRAM_LOGIN_CLIENT_SECRET is not set")
        if not self.dashboard_admin_ids():
            out.append("DASHBOARD_ADMIN_TELEGRAM_IDS (or TELEGRAM_ADMIN_CHAT_ID) is not set")
        return out

    def model_choice_list(self) -> list[str]:
        return [x.strip() for x in self.anthropic_model_choices.split(",") if x.strip()]

    def delivery_chat_id(self) -> str | None:
        if self.telegram_channel == "production":
            return self.telegram_prod_channel_id
        return self.telegram_test_channel_id

    def warnings(self) -> list[str]:
        """Valid but noteworthy settings, shown by `tftp config validate`."""
        out: list[str] = []
        if not self.database_url:
            out.append("DATABASE_URL is not set")
        if self.notifications_enabled and not self.dry_run:
            out.append(f"LIVE Telegram delivery is enabled ({self.telegram_channel} channel)")
        if self.x_api_enabled:
            out.append("X API calls are enabled (paid)")
        if self.paid_search_enabled:
            out.append("Claude web search is enabled (paid)")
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

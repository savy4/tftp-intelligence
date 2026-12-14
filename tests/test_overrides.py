"""Dashboard settings: validation, ceilings, history/undo, and the cron applying them."""

from __future__ import annotations

from decimal import Decimal

import pytest

from tests.helpers import NOW, settings_with
from tests.test_alerts import LIVE, FakeSender
from tftp import outbox, overrides
from tftp.config import Settings
from tftp.dates import Freshness
from tftp.scoring import Thresholds, clamp_scores, lane

AI_ENV = {
    "anthropic_api_key": "sk-ant-test-secret-0001",
    "anthropic_screen_model": "claude-haiku-5-5",
    "anthropic_analysis_model": "claude-sonnet-5-5",
    "anthropic_screen_input_per_m": "1",
    "anthropic_screen_output_per_m": "5",
    "anthropic_analysis_input_per_m": "2",
    "anthropic_analysis_output_per_m": "10",
}


# --- pure validation (no database) -------------------------------------------------


def test_secrets_and_connection_settings_are_never_tunable():
    for name in (
        "anthropic_api_key",
        "database_url",
        "telegram_bot_token",
        "muckrock_password",
        "telegram_test_channel_id",
        "budget_ceiling_x_daily",
    ):
        assert name not in overrides.TUNABLE
        with pytest.raises(overrides.SettingError, match="cannot be changed"):
            overrides.parse(name, "x")


def test_parse_uses_field_types_and_ranges():
    assert overrides.parse("dry_run", "false") is False
    assert overrides.parse("budget_x_daily", "1.50") == Decimal("1.50")
    assert overrides.parse("score_breaking_min", "80") == 80
    with pytest.raises(overrides.SettingError):
        overrides.parse("score_breaking_min", "101")
    with pytest.raises(overrides.SettingError):
        overrides.parse("telegram_channel", "public")
    with pytest.raises(overrides.SettingError):
        overrides.parse("x_retention_days", "90")  # le=30


def test_values_override_environment(settings):
    eff = overrides.resolve(settings, {"score_breaking_min": 80, "alert_lanes": "breaking"})
    assert eff.settings.score_breaking_min == 80
    assert eff.settings.alert_lane_list() == ["breaking"]
    assert eff.rejected == {}
    assert settings.score_breaking_min == 85  # base untouched


def test_caps_cannot_exceed_the_railway_ceiling(monkeypatch):
    s = settings_with(monkeypatch, budget_x_daily="2.00")
    eff = overrides.resolve(s, {"budget_x_daily": "1.00", "budget_x_monthly": "999"})
    assert eff.settings.budget_x_daily == Decimal("1.00")  # lowering is fine
    assert "budget_x_monthly" in eff.rejected  # above the env value = default ceiling
    s = settings_with(monkeypatch, budget_ceiling_x_daily="5")
    assert overrides.resolve(s, {"budget_x_daily": "4"}).settings.budget_x_daily == 4
    assert "budget_x_daily" in overrides.resolve(s, {"budget_x_daily": "6"}).rejected


def test_models_only_from_the_allowed_list(monkeypatch):
    s = settings_with(monkeypatch, **AI_ENV, ai_analysis_enabled="true")
    eff = overrides.resolve(s, {"anthropic_analysis_model": "claude-opus-5-5"})
    assert "anthropic_analysis_model" in eff.rejected
    s = settings_with(monkeypatch, anthropic_model_choices="claude-opus-5-5, claude-sonnet-5-5")
    eff = overrides.resolve(s, {"anthropic_analysis_model": "claude-opus-5-5"})
    assert eff.settings.anthropic_analysis_model == "claude-opus-5-5"


def test_invalid_combination_keeps_the_valid_values(settings):
    # Claude on without a key or models breaks a rule; the other value still applies.
    eff = overrides.resolve(settings, {"ai_analysis_enabled": True, "score_high_min": 65})
    assert eff.settings.ai_analysis_enabled is False
    assert eff.settings.score_high_min == 65
    assert "ANTHROPIC_API_KEY" in eff.rejected["ai_analysis_enabled"]


def test_high_threshold_cannot_exceed_breaking(settings):
    eff = overrides.resolve(settings, {"score_high_min": 90})
    assert "score_high_min" in eff.rejected


def test_thresholds_change_the_lane():
    strong = {"relevance": 20, "novelty": 16, "evidence": 14, "impact": 8, "opportunity": 4}
    scores = clamp_scores(strong, Freshness.BREAKING_ELIGIBLE)  # total 82
    assert lane(scores, Freshness.BREAKING_ELIGIBLE) == "high_priority"
    t = Thresholds(breaking_min=80, high_min=70, breaking_min_evidence=12)
    assert lane(scores, Freshness.BREAKING_ELIGIBLE, thresholds=t) == "breaking"


def test_secrets_survive_resolution(monkeypatch):
    s = settings_with(monkeypatch, **AI_ENV)
    eff = overrides.resolve(s, {"score_high_min": 60})
    assert eff.settings.anthropic_api_key.get_secret_value() == AI_ENV["anthropic_api_key"]


# --- database ------------------------------------------------------------------------


def test_set_writes_history_and_undo_restores(conn, settings):
    overrides.set_value(conn, settings, "score_breaking_min", "80", "matt", "testing")
    overrides.set_value(conn, settings, "score_breaking_min", "90", "jason")
    assert overrides.load(conn) == {"score_breaking_min": 90}
    hist = overrides.history(conn)
    assert [(h["changed_by"], h["old_value"], h["new_value"]) for h in hist] == [
        ("jason", 80, 90),
        ("matt", None, 80),
    ]
    overrides.undo(conn, settings, hist[0]["id"], "matt")
    assert overrides.load(conn) == {"score_breaking_min": 80}
    overrides.undo(conn, settings, hist[1]["id"], "matt")  # back to env/default
    assert overrides.load(conn) == {}
    assert len(overrides.history(conn)) == 4


def test_set_rejects_bad_values_without_saving(conn, settings):
    with pytest.raises(overrides.SettingError):
        overrides.set_value(conn, settings, "ai_analysis_enabled", "true", "matt")
    with pytest.raises(overrides.SettingError):
        overrides.set_value(conn, settings, "budget_anthropic_daily", "50", "matt")
    with pytest.raises(overrides.SettingError):
        overrides.set_value(conn, settings, "score_high_min", "60", " ")
    assert overrides.load(conn) == {}
    assert overrides.history(conn) == []


def test_decimal_round_trip(conn, settings):
    overrides.set_value(conn, settings, "budget_x_daily", "0.75", "matt")
    assert overrides.load(conn) == {"budget_x_daily": "0.75"}
    eff = overrides.apply(conn, settings)
    assert eff.settings.budget_x_daily == Decimal("0.75")


def test_unset_refuses_to_break_a_dependency(conn, monkeypatch):
    env = {k: v for k, v in AI_ENV.items() if k != "anthropic_screen_model"}
    s = settings_with(monkeypatch, **env, anthropic_model_choices="claude-haiku-5-5")
    overrides.set_value(conn, s, "anthropic_screen_model", "claude-haiku-5-5", "matt")
    overrides.set_value(conn, s, "ai_analysis_enabled", "true", "matt")
    with pytest.raises(overrides.SettingError, match="AI_ANALYSIS_ENABLED requires"):
        overrides.unset(conn, s, "anthropic_screen_model", "matt")
    assert overrides.unset(conn, s, "ai_analysis_enabled", "matt")
    assert overrides.unset(conn, s, "anthropic_screen_model", "matt")
    assert overrides.unset(conn, s, "anthropic_screen_model", "matt") is False


def test_cron_ignores_a_value_that_went_bad_and_tells_matt(conn, monkeypatch):
    s = settings_with(monkeypatch, **LIVE, budget_x_daily="2.00")
    overrides.set_value(conn, s, "budget_x_daily", "1.50", "matt")
    # Later Railway lowers the cap to 1.00: the stored 1.50 is now above the ceiling.
    s = settings_with(monkeypatch, budget_x_daily="1.00")
    eff = overrides.apply(conn, s)
    assert eff.settings.budget_x_daily == Decimal("1.00")
    assert "budget_x_daily" in eff.rejected
    sender = FakeSender()
    items = outbox.admin_notices(conn, s, NOW, sender)
    assert any("budget_x_daily ignored" in i for i in items)
    assert outbox.admin_notices(conn, s, NOW, sender) == []  # once per value and reason
    # Fixed: the rejection record is cleared on the next run.
    overrides.unset(conn, s, "budget_x_daily", "matt")
    overrides.apply(conn, s)
    left = conn.execute(
        "SELECT count(*) AS n FROM app_settings WHERE key LIKE 'settings_rejected:%%'"
    ).fetchone()
    assert left["n"] == 0


def test_describe_lists_every_tunable(settings):
    eff = overrides.resolve(settings, {"cross_feed_boost": False})
    rows = {r["key"]: r for r in overrides.describe(settings, eff)}
    assert set(rows) == set(overrides.TUNABLE)
    assert rows["cross_feed_boost"]["overridden"] and rows["cross_feed_boost"]["value"] is False
    assert rows["cross_feed_boost"]["env_value"] is True
    assert all("secret" not in str(r["value"]) for r in rows.values())


def test_settings_default_thresholds_match_scoring():
    s = Settings(_env_file=None)
    assert Thresholds.from_settings(s) == Thresholds()


# --- the cron's environment snapshot for the dashboard -------------------------------


def test_snapshot_carries_values_and_secret_presence_only(conn, monkeypatch):
    cron = settings_with(
        monkeypatch,
        **AI_ENV,
        ai_analysis_enabled="true",
        budget_x_daily="2.00",
        anthropic_model_choices="claude-haiku-5-5,claude-sonnet-5-5",
    )
    overrides.apply(conn, cron, save_env=True)
    raw = conn.execute(
        "SELECT value::text AS v FROM app_settings WHERE key = 'cron_env'"
    ).fetchone()["v"]
    assert AI_ENV["anthropic_api_key"] not in raw
    assert "anthropic_api_key" in raw  # presence only
    # The dashboard service has none of those variables.
    for k in [*AI_ENV, "ai_analysis_enabled", "budget_x_daily", "anthropic_model_choices"]:
        monkeypatch.delenv(k.upper(), raising=False)
    own = Settings(_env_file=None)
    base = overrides.cron_base(conn, own)
    assert base.ai_analysis_enabled and base.budget_x_daily == Decimal("2.00")
    assert overrides.is_placeholder(base.anthropic_api_key)
    assert base.model_choice_list() == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    # Validation now matches the cron: raising past the cron's cap is refused.
    with pytest.raises(overrides.SettingError, match="ceiling"):
        overrides.set_value(conn, base, "budget_x_daily", "3", "matt")
    overrides.set_value(conn, base, "anthropic_analysis_model", "claude-haiku-5-5", "matt")
    # Live calls never see the placeholder.
    assert overrides.without_placeholders(base).anthropic_api_key is None


def test_cli_runs_do_not_replace_the_snapshot(conn, settings):
    overrides.apply(conn, settings)
    row = conn.execute("SELECT 1 FROM app_settings WHERE key = 'cron_env'").fetchone()
    assert row is None
    assert overrides.cron_base(conn, settings) is settings

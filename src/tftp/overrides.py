"""Dashboard settings: values staff change at run time, applied on top of the environment.

The environment (Railway variables, or .env locally) is the base. Rows in
`settings_overrides` replace individual values for each run, so a change takes effect
on the next 5-minute run without a redeploy. Only names listed in `TUNABLE` can be
overridden; secrets, the database URL and chat IDs never can.

Every change is written to `settings_history` in the same transaction, so the change
log is complete and any change can be undone.

The cron re-validates everything it loads. A value that is no longer valid (or a
combination that breaks a rule in `Settings.problems`) is skipped, the environment
value is used instead, and Matt gets one admin notice about it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Any, Literal

import psycopg
from pydantic import TypeAdapter, ValidationError

from tftp.config import Settings

log = logging.getLogger(__name__)

Role = Literal["admin", "editor"]


@dataclass(frozen=True)
class Tunable:
    group: str
    role: Role  # who may change it: "editor" (any staff) or "admin" (Matt)
    label: str


def _t(group: str, role: Role, label: str) -> Tunable:
    return Tunable(group, role, label)


TUNABLE: dict[str, Tunable] = {
    # Spend (admin)
    "budget_anthropic_daily": _t("spend", "admin", "Claude daily cap (USD)"),
    "budget_anthropic_monthly": _t("spend", "admin", "Claude monthly cap (USD)"),
    "budget_x_daily": _t("spend", "admin", "X daily cap (USD)"),
    "budget_x_monthly": _t("spend", "admin", "X monthly cap (USD)"),
    "paid_search_enabled": _t("spend", "admin", "Claude web search on"),
    "anthropic_web_search_daily_call_cap": _t("spend", "admin", "Web searches per day"),
    "anthropic_web_search_max_uses": _t("spend", "admin", "Web searches per item"),
    "x_search_daily_post_cap": _t("spend", "admin", "X keyword search posts per day"),
    # AI (admin)
    "ai_analysis_enabled": _t("ai", "admin", "Claude scoring on"),
    "anthropic_screen_model": _t("ai", "admin", "Screening model"),
    "anthropic_analysis_model": _t("ai", "admin", "Write-up model"),
    "anthropic_screen_effort": _t("ai", "admin", "Screening effort"),
    "anthropic_analysis_effort": _t("ai", "admin", "Write-up effort"),
    "anthropic_screen_input_per_m": _t("ai", "admin", "Screening input price per 1M tokens"),
    "anthropic_screen_output_per_m": _t("ai", "admin", "Screening output price per 1M tokens"),
    "anthropic_analysis_input_per_m": _t("ai", "admin", "Write-up input price per 1M tokens"),
    "anthropic_analysis_output_per_m": _t("ai", "admin", "Write-up output price per 1M tokens"),
    "anthropic_web_search_per_call": _t("ai", "admin", "Web search price per call"),
    "anthropic_max_output_tokens": _t("ai", "admin", "Max output tokens"),
    "ai_screen_all_x": _t("ai", "admin", "Claude screens every X post"),
    "x_content_to_ai_enabled": _t("ai", "admin", "Send X post text to Claude"),
    "process_batch_size": _t("ai", "admin", "Items processed per run"),
    # X (admin: every X switch costs money)
    "x_api_enabled": _t("x", "admin", "X API on"),
    "x_keyword_search_enabled": _t("x", "admin", "X keyword searches on"),
    "x_include_reposts": _t("x", "admin", "Include reposts"),
    "x_include_replies": _t("x", "admin", "Include replies"),
    "x_include_quotes": _t("x", "admin", "Include quote posts"),
    "x_timeline_max_pages_per_run": _t("x", "admin", "Timeline pages per run"),
    "x_timeline_page_size": _t("x", "admin", "Timeline page size"),
    "x_search_max_results": _t("x", "admin", "Search results per request"),
    "x_price_post_read": _t("x", "admin", "Price per post read"),
    "x_price_user_read": _t("x", "admin", "Price per user read"),
    "x_retention_days": _t("x", "admin", "Days to keep X post text"),
    # Delivery (admin: these decide whether and where alerts go)
    "feed_paused_until": _t(
        "delivery",
        "admin",
        'Feed paused until (like 2026-12-26 06:00, alert time zone; "indefinitely"; or "off")',
    ),
    "dry_run": _t("delivery", "admin", "Dry run (send nothing)"),
    "notifications_enabled": _t("delivery", "admin", "Notifications on"),
    "telegram_channel": _t("delivery", "admin", "Alert channel (test or production)"),
    "telegram_max_per_run": _t("delivery", "admin", "Alerts per run"),
    "telegram_feedback_enabled": _t("delivery", "admin", "Feedback buttons"),
    "x_post_text_in_alerts": _t("delivery", "admin", "Quote X post text in alerts"),
    "x_post_text_max_chars": _t("delivery", "editor", "Longest X post quoted"),
    "alert_timezone": _t("delivery", "editor", "Time zone shown in alerts"),
    "health_report_hour_utc": _t("delivery", "editor", "Daily report hour (UTC)"),
    "delivery_max_attempts": _t("delivery", "admin", "Delivery attempts"),
    # Priority and scoring (editors)
    "score_breaking_min": _t("scoring", "editor", "Breaking: minimum score"),
    "score_high_min": _t("scoring", "editor", "High priority: minimum score"),
    "score_breaking_min_evidence": _t("scoring", "editor", "Breaking: minimum evidence"),
    "alert_lanes": _t("scoring", "editor", "Lanes that get alerts"),
    "alert_max_age_hours": _t("scoring", "editor", "Oldest alert sent (hours)"),
    "breaking_window_hours": _t("scoring", "editor", "Breaking window (hours)"),
    "standard_window_hours": _t("scoring", "editor", "Standard window (hours)"),
    "cross_feed_boost": _t("scoring", "editor", "Boost records X accounts discuss"),
    # Sources (schedules)
    "interval_rapid_min": _t("sources", "editor", "Rapid check interval (min)"),
    "interval_broad_min": _t("sources", "editor", "Broad check interval (min)"),
    "interval_x_search_min": _t("sources", "admin", "X search interval (min)"),
    "atlas_enabled": _t("sources", "admin", "Atlas of Surveillance refresh"),
}

_CEILINGS = {
    "budget_x_daily": "budget_ceiling_x_daily",
    "budget_x_monthly": "budget_ceiling_x_monthly",
    "budget_anthropic_daily": "budget_ceiling_anthropic_daily",
    "budget_anthropic_monthly": "budget_ceiling_anthropic_monthly",
}
_MODELS = ("anthropic_screen_model", "anthropic_analysis_model")


class SettingError(ValueError):
    """A dashboard value that cannot be saved or applied."""


def _check_tunable_table() -> None:
    fields = Settings.model_fields
    for name in TUNABLE:
        if name not in fields:
            raise RuntimeError(f"TUNABLE lists unknown setting {name!r}")
        if "SecretStr" in str(fields[name].annotation):
            raise RuntimeError(f"secret setting {name!r} must never be tunable")


_check_tunable_table()


def _adapter(name: str) -> TypeAdapter[Any]:
    info = Settings.model_fields[name]
    if info.metadata:  # Field(ge=..., le=...) limits
        return TypeAdapter(Annotated.__class_getitem__((info.annotation, *info.metadata)))  # type: ignore[attr-defined]
    return TypeAdapter(info.annotation)


def parse(name: str, raw: Any) -> Any:
    """Validate one value against its setting's type and range; return the Python value."""
    if name not in TUNABLE:
        raise SettingError(f"{name} cannot be changed from the dashboard")
    if isinstance(raw, str) and raw.strip().lower() in {"", "none", "null"}:
        raw = None
    try:
        value = _adapter(name).validate_python(raw)
    except ValidationError as exc:
        msg = "; ".join(e["msg"] for e in exc.errors())
        raise SettingError(f"{name}: {msg}") from exc
    return value


def to_json(name: str, value: Any) -> Any:
    return _adapter(name).dump_python(value, mode="json")


def _check_limits(name: str, value: Any, base: Settings) -> None:
    if name in _CEILINGS and value is not None:
        ceiling_name = _CEILINGS[name]
        ceiling = getattr(base, ceiling_name)
        if ceiling is None:
            ceiling, ceiling_name = getattr(base, name), name
        if Decimal(str(value)) > ceiling:
            raise SettingError(
                f"{name}: {value} is above the ceiling of {ceiling} "
                f"({ceiling_name.upper()} in Railway)"
            )
    if name in _MODELS and value is not None:
        choices = base.model_choice_list()
        if value != getattr(base, name) and value not in choices:
            raise SettingError(
                f"{name}: {value!r} is not one of the allowed models "
                f"({', '.join(choices) or 'none configured in ANTHROPIC_MODEL_CHOICES'})"
            )


def _build(base: Settings, values: dict[str, Any]) -> Settings:
    data = {name: getattr(base, name) for name in Settings.model_fields}
    data.update(values)
    return Settings(_env_file=None, **data)  # type: ignore[call-arg]


def _problems_text(exc: ValidationError) -> str:
    return "; ".join(str(e["msg"]).removeprefix("Value error, ") for e in exc.errors())


@dataclass
class Effective:
    settings: Settings
    applied: dict[str, Any] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)  # key -> reason


def load(conn: psycopg.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM settings_overrides ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


def resolve(base: Settings, stored: dict[str, Any]) -> Effective:
    """Apply stored dashboard values to the environment settings, skipping bad ones."""
    parsed: dict[str, Any] = {}
    rejected: dict[str, str] = {}
    for name, raw in stored.items():
        try:
            value = parse(name, raw)
            _check_limits(name, value, base)
            parsed[name] = value
        except SettingError as exc:
            rejected[name] = str(exc)
    try:
        return Effective(_build(base, parsed), parsed, rejected)
    except ValidationError:
        pass
    # Some combination is invalid: add values one at a time and keep what still works.
    accepted: dict[str, Any] = {}
    for name in sorted(parsed):
        try:
            _build(base, {**accepted, name: parsed[name]})
            accepted[name] = parsed[name]
        except ValidationError as exc:
            rejected[name] = _problems_text(exc)
    return Effective(_build(base, accepted), accepted, rejected)


# --- the cron's environment, shared with the dashboard --------------------------------
#
# The dashboard runs as its own service with only a few variables of its own. Each run
# the cron saves its environment's adjustable values (never secrets; for secrets only
# whether they are set), and the dashboard validates and displays against that.

SNAPSHOT_KEY = "cron_env"
_SNAPSHOT_EXTRA = (
    "budget_ceiling_x_daily",
    "budget_ceiling_x_monthly",
    "budget_ceiling_anthropic_daily",
    "budget_ceiling_anthropic_monthly",
    "anthropic_model_choices",
)
# Present-or-not only: secrets, plus IDs and logins the validation rules ask for.
_PRESENCE = (
    "telegram_test_channel_id",
    "telegram_prod_channel_id",
    "telegram_admin_chat_id",
    "telegram_discussion_group_id",
    "muckrock_username",
    "sec_edgar_user_agent",
)
PLACEHOLDER = "set-in-railway"


def _is_secret_field(name: str) -> bool:
    return "SecretStr" in str(Settings.model_fields[name].annotation)


def snapshot(base: Settings) -> dict[str, Any]:
    values = {n: to_json(n, getattr(base, n)) for n in (*TUNABLE, *_SNAPSHOT_EXTRA)}
    present = sorted(
        n
        for n in Settings.model_fields
        if (_is_secret_field(n) or n in _PRESENCE) and getattr(base, n)
    )
    return {"values": values, "present": present}


def save_snapshot(conn: psycopg.Connection, base: Settings) -> None:
    conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (%s, %s::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        WHERE app_settings.value IS DISTINCT FROM EXCLUDED.value
        """,
        (SNAPSHOT_KEY, json.dumps(snapshot(base))),
    )


def from_snapshot(own: Settings, snap: dict[str, Any] | None) -> Settings:
    """The dashboard's view of the cron's environment (its own secrets stay real).

    A secret the cron has but the dashboard doesn't becomes a placeholder, so the
    validation rules see it as set; the dashboard never uses it for a call.
    """
    if not snap:
        return own
    data = {name: getattr(own, name) for name in Settings.model_fields}
    for name, raw in (snap.get("values") or {}).items():
        if name in Settings.model_fields:
            try:
                data[name] = _adapter(name).validate_python(raw)
            except ValidationError:
                continue
    for name in snap.get("present") or []:
        if name in Settings.model_fields and not data.get(name):
            data[name] = PLACEHOLDER
    try:
        return Settings(_env_file=None, **data)  # type: ignore[call-arg]
    except ValidationError:
        log.warning("settings.snapshot_invalid")
        return own


def cron_base(conn: psycopg.Connection, own: Settings) -> Settings:
    row = conn.execute("SELECT value FROM app_settings WHERE key = %s", (SNAPSHOT_KEY,)).fetchone()
    return from_snapshot(own, row["value"] if row else None)


def is_placeholder(value: Any) -> bool:
    raw = value.get_secret_value() if hasattr(value, "get_secret_value") else value
    return raw == PLACEHOLDER


def without_placeholders(settings: Settings) -> Settings:
    """For live calls from the dashboard: unknown secrets become unset, not fake."""
    blank = {n: None for n in Settings.model_fields if is_placeholder(getattr(settings, n))}
    return settings.model_copy(update=blank) if blank else settings


def apply(conn: psycopg.Connection, base: Settings, save_env: bool = False) -> Effective:
    """For the cron: load, resolve, and record any rejected values for an admin notice.

    Only the scheduled job passes save_env (a laptop's CLI must not replace the snapshot).
    """
    if save_env:
        save_snapshot(conn, base)
    eff = resolve(base, load(conn))
    conn.execute("DELETE FROM app_settings WHERE key LIKE 'settings_rejected:%%'")
    for name, reason in eff.rejected.items():
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, %s::jsonb)",
            (f"settings_rejected:{name}", json.dumps(reason)),
        )
        log.warning("settings.rejected", extra={"setting": name, "reason": reason})
    conn.commit()
    if eff.applied:
        log.info("settings.applied", extra={"settings": sorted(eff.applied)})
    return eff


def rejected_notice_key(name: str, reason: str) -> str:
    digest = hashlib.sha256(f"{name}:{reason}".encode()).hexdigest()[:12]
    return f"settings:{name}:{digest}"


def set_value(
    conn: psycopg.Connection,
    base: Settings,
    name: str,
    raw: Any,
    changed_by: str,
    note: str | None = None,
) -> Any:
    """Validate and save one dashboard value (with history). Raises SettingError."""
    if not changed_by.strip():
        raise SettingError("changed_by is required")
    value = parse(name, raw)
    _check_limits(name, value, base)
    current = load(conn)
    candidate = {**current, name: to_json(name, value)}
    eff = resolve(base, candidate)
    if name in eff.rejected:
        raise SettingError(eff.rejected[name])
    _write(conn, name, current.get(name), to_json(name, value), changed_by, note)
    return value


def unset(
    conn: psycopg.Connection,
    base: Settings,
    name: str,
    changed_by: str,
    note: str | None = None,
) -> bool:
    """Remove a dashboard value so the Railway/default value applies again."""
    if name not in TUNABLE:
        raise SettingError(f"{name} cannot be changed from the dashboard")
    current = load(conn)
    if name not in current:
        return False
    rest = {k: v for k, v in current.items() if k != name}
    eff = resolve(base, rest)
    newly_bad = set(eff.rejected) - set(resolve(base, current).rejected)
    if newly_bad:
        raise SettingError(
            f"removing {name} would invalidate: "
            + "; ".join(eff.rejected[k] for k in sorted(newly_bad))
        )
    _write(conn, name, current[name], None, changed_by, note)
    return True


def _write(
    conn: psycopg.Connection,
    name: str,
    old: Any,
    new: Any,
    changed_by: str,
    note: str | None,
) -> None:
    with conn.transaction():
        if new is None:
            conn.execute("DELETE FROM settings_overrides WHERE key = %s", (name,))
        else:
            conn.execute(
                """
                INSERT INTO settings_overrides (key, value, updated_by, updated_at)
                VALUES (%s, %s::jsonb, %s, now())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,
                    updated_by = EXCLUDED.updated_by, updated_at = now()
                """,
                (name, json.dumps(new), changed_by),
            )
        conn.execute(
            "INSERT INTO settings_history (key, old_value, new_value, changed_by, note) "
            "VALUES (%s, %s::jsonb, %s::jsonb, %s, %s)",
            (
                name,
                None if old is None else json.dumps(old),
                None if new is None else json.dumps(new),
                changed_by,
                note,
            ),
        )


def history(conn: psycopg.Connection, limit: int = 50) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT id, key, old_value, new_value, changed_by, changed_at, note "
        "FROM settings_history ORDER BY id DESC LIMIT %s",
        (limit,),
    ).fetchall()


def undo(conn: psycopg.Connection, base: Settings, change_id: int, changed_by: str) -> None:
    """Put a setting back to what it was before change `change_id`."""
    row = conn.execute(
        "SELECT key, old_value FROM settings_history WHERE id = %s", (change_id,)
    ).fetchone()
    if row is None:
        raise SettingError(f"no change {change_id}")
    note = f"undo of change {change_id}"
    if row["old_value"] is None:
        unset(conn, base, row["key"], changed_by, note)
    else:
        set_value(conn, base, row["key"], row["old_value"], changed_by, note)


def describe(base: Settings, eff: Effective) -> list[dict[str, Any]]:
    """Every tunable setting with its environment value, effective value and source."""
    out = []
    for name, t in TUNABLE.items():
        value = getattr(eff.settings, name)
        out.append(
            {
                "key": name,
                "group": t.group,
                "role": t.role,
                "label": t.label,
                "value": to_json(name, value),
                "env_value": to_json(name, getattr(base, name)),
                "overridden": name in eff.applied,
                "rejected": eff.rejected.get(name),
            }
        )
    return out

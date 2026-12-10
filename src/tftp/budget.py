"""Spend control for paid providers.

Every paid call reserves its worst-case cost first. If the reservation would push
today's or this month's spend (final + still-reserved) over the cap, the call is
refused. After the call the reservation is finalized with the actual cost, or
released if nothing was charged. A per-provider advisory lock makes concurrent
reservations safe.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import psycopg

from tftp.config import Settings

log = logging.getLogger(__name__)

_LOCK_BASE = 7_302_000


class BudgetExceededError(RuntimeError):
    def __init__(self, provider: str, period: str, cap: Decimal, spent: Decimal) -> None:
        super().__init__(
            f"{provider} {period} budget reached: spent/reserved ${spent:.4f} of ${cap:.2f}"
        )
        self.provider = provider
        self.period = period


@dataclass(frozen=True)
class Caps:
    daily: Decimal
    monthly: Decimal


def caps_for(provider: str, settings: Settings) -> Caps:
    if provider == "x":
        return Caps(settings.budget_x_daily, settings.budget_x_monthly)
    if provider == "anthropic":
        return Caps(settings.budget_anthropic_daily, settings.budget_anthropic_monthly)
    raise ValueError(f"unknown provider {provider!r}")


def _lock_id(provider: str) -> int:
    return _LOCK_BASE + sum(provider.encode())


def spent(conn: psycopg.Connection, provider: str) -> tuple[Decimal, Decimal]:
    """(today, this month) spend in USD, including open reservations. UTC periods."""
    row = conn.execute(
        """
        SELECT
          COALESCE(sum(estimated_cost_usd) FILTER (
              WHERE created_at >= date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
          ), 0) AS today,
          COALESCE(sum(estimated_cost_usd) FILTER (
              WHERE created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
          ), 0) AS month
        FROM provider_usage
        WHERE provider = %s AND status IN ('reserved', 'final')
        """,
        (provider,),
    ).fetchone()
    return Decimal(row["today"]), Decimal(row["month"])


def reserve(
    conn: psycopg.Connection,
    settings: Settings,
    provider: str,
    endpoint: str,
    estimated_cost: Decimal,
    source_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> int:
    """Reserve spend before a paid call. Raises BudgetExceededError. Commits."""
    caps = caps_for(provider, settings)
    exceeded: BudgetExceededError | None = None
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_lock_id(provider),))
        today, month = spent(conn, provider)
        row = None
        if today + estimated_cost > caps.daily:
            exceeded = BudgetExceededError(provider, "daily", caps.daily, today)
        elif month + estimated_cost > caps.monthly:
            exceeded = BudgetExceededError(provider, "monthly", caps.monthly, month)
        else:
            row = conn.execute(
                """
                INSERT INTO provider_usage (provider, endpoint, source_id, requests, resources,
                                            estimated_cost_usd, status, detail)
                VALUES (%s, %s, %s, 1, 0, %s, 'reserved', %s) RETURNING id
                """,
                (provider, endpoint, source_id, estimated_cost, json.dumps(detail or {})),
            ).fetchone()
    if exceeded is not None:
        # Recorded outside the reservation transaction so the raise cannot roll it back.
        with conn.transaction():
            _note_exhausted(conn, provider, exceeded.period)
        raise exceeded
    assert row is not None
    return row["id"]


def finalize(
    conn: psycopg.Connection,
    usage_id: int,
    actual_cost: Decimal,
    resources: int,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        UPDATE provider_usage SET status = 'final', estimated_cost_usd = %s, resources = %s,
            detail = detail || %s::jsonb
        WHERE id = %s
        """,
        (actual_cost, resources, json.dumps(detail or {}), usage_id),
    )
    conn.commit()


def release(conn: psycopg.Connection, usage_id: int, reason: str) -> None:
    """Cancel a reservation for a call that was not charged (e.g. refused, network error)."""
    conn.execute(
        """
        UPDATE provider_usage SET status = 'released', estimated_cost_usd = 0,
            detail = detail || jsonb_build_object('released', %s::text)
        WHERE id = %s AND status = 'reserved'
        """,
        (reason, usage_id),
    )
    conn.commit()


def _note_exhausted(conn: psycopg.Connection, provider: str, period: str) -> None:
    """Record the cap hit once per provider/period/day so the admin is alerted once (M4)."""
    key = f"budget_exhausted:{provider}:{period}"
    cur = conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(current_date::text))
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        WHERE app_settings.value IS DISTINCT FROM EXCLUDED.value
        """,
        (key,),
    )
    if cur.rowcount:
        log.warning("budget.exhausted", extra={"provider": provider, "period": period})

from decimal import Decimal

import pytest

from tests.helpers import settings_with
from tftp import budget

pytestmark = pytest.mark.db


def test_reserve_finalize_and_caps(conn, monkeypatch):
    s = settings_with(monkeypatch, budget_x_daily="0.10", budget_x_monthly="0.15")
    u1 = budget.reserve(conn, s, "x", "users_tweets", Decimal("0.08"))
    budget.finalize(conn, u1, Decimal("0.03"), 6)  # fewer posts than reserved
    assert budget.spent(conn, "x")[0] == Decimal("0.03")
    with pytest.raises(budget.BudgetExceededError, match="daily"):
        budget.reserve(conn, s, "x", "users_tweets", Decimal("0.08"))
    u2 = budget.reserve(conn, s, "x", "users_tweets", Decimal("0.05"))
    budget.release(conn, u2, "network error")
    assert budget.spent(conn, "x")[0] == Decimal("0.03")


def test_open_reservations_count_toward_cap(conn, monkeypatch):
    s = settings_with(monkeypatch, budget_anthropic_daily="0.10")
    budget.reserve(conn, s, "anthropic", "messages", Decimal("0.06"))  # not yet finalized
    with pytest.raises(budget.BudgetExceededError):
        budget.reserve(conn, s, "anthropic", "messages", Decimal("0.06"))


def test_exhaustion_recorded_once(conn, monkeypatch):
    s = settings_with(monkeypatch, budget_x_daily="0.01")
    for _ in range(3):
        with pytest.raises(budget.BudgetExceededError):
            budget.reserve(conn, s, "x", "users_tweets", Decimal("1"))
    rows = conn.execute(
        "SELECT key FROM app_settings WHERE key LIKE 'budget_exhausted:%'"
    ).fetchall()
    assert [r["key"] for r in rows] == ["budget_exhausted:x:daily"]

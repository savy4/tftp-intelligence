import random
from datetime import timedelta

import pytest

from tftp import leases
from tftp.dispatch import AdapterResult, dispatch
from tftp.registry import Registry, sync_registry


def _seed(conn, n=3, enabled=True):
    reg = Registry.model_validate(
        {
            "version": 1,
            "x_accounts": [
                {
                    "handle": f"acct{i}",
                    "group": "g",
                    "enabled": enabled,
                    "note": "High" if i == 0 else "",
                }
                for i in range(n)
            ],
        }
    )
    sync_registry(conn, reg)


def test_backoff_grows_and_caps():
    rng = random.Random(0)
    d1 = leases.backoff_delay(1, 15, rng)
    d3 = leases.backoff_delay(3, 15, rng)
    d20 = leases.backoff_delay(20, 15, rng)
    assert timedelta(minutes=12) <= d1 <= timedelta(minutes=18)
    assert timedelta(minutes=48) <= d3 <= timedelta(minutes=72)
    assert d20 <= leases.MAX_BACKOFF * 1.2


def test_backoff_stays_capped_after_very_many_failures():
    for failures in (31, 2000):
        delay = leases.backoff_delay(failures, 1440)
        assert leases.MAX_BACKOFF * 0.8 <= delay <= leases.MAX_BACKOFF * 1.2


@pytest.mark.db
def test_leases_are_exclusive(conn):
    _seed(conn, n=3)
    a = leases.lease_due_sources(conn, "A", 300)
    b = leases.lease_due_sources(conn, "B", 300)
    assert len(a) == 3
    assert b == []


@pytest.mark.db
def test_expired_lease_is_taken_over(conn):
    _seed(conn, n=1)
    leases.lease_due_sources(conn, "crashed", 300)
    conn.execute("UPDATE sources SET lease_expires_at = now() - interval '1 second'")
    conn.commit()
    taken = leases.lease_due_sources(conn, "B", 300)
    assert [r["lease_owner"] for r in taken] == ["B"]


@pytest.mark.db
def test_disabled_sources_never_leased(conn):
    _seed(conn, n=2, enabled=False)
    assert leases.lease_due_sources(conn, "A", 300) == []


@pytest.mark.db
def test_only_owner_can_release(conn):
    _seed(conn, n=1)
    (src,) = leases.lease_due_sources(conn, "A", 300)
    assert leases.release_success(conn, src["id"], "B") is False
    assert leases.release_success(conn, src["id"], "A") is True


@pytest.mark.db
def test_dispatch_without_adapters_skips_and_reschedules(conn, settings):
    _seed(conn, n=2)
    summary = dispatch(conn, settings, adapters={})
    assert (summary.leased, summary.skipped) == (2, 2)
    rows = conn.execute("SELECT * FROM sources").fetchall()
    assert all(r["lease_owner"] is None for r in rows)
    assert all(r["next_due_at"] > r["last_attempt_at"] for r in rows)
    runs = conn.execute("SELECT status FROM source_runs").fetchall()
    assert [r["status"] for r in runs] == ["skipped", "skipped"]
    # Not due again yet
    assert dispatch(conn, settings, adapters={}).leased == 0


@pytest.mark.db
def test_failure_is_isolated_and_backed_off(conn, settings):
    _seed(conn, n=2)

    def adapter(conn_, source, settings_):
        if source["handle"] == "acct0":
            raise RuntimeError("boom")
        return AdapterResult(items_seen=2, items_new=1, cursor={"since_id": "42"})

    summary = dispatch(conn, settings, adapters={"x_account": adapter})
    assert (summary.succeeded, summary.failed) == (1, 1)
    bad = conn.execute("SELECT * FROM sources WHERE handle='acct0'").fetchone()
    good = conn.execute("SELECT * FROM sources WHERE handle='acct1'").fetchone()
    assert bad["failure_count"] == 1
    assert "boom" in bad["last_error"]
    assert bad["lease_owner"] is None
    assert good["cursor"] == {"since_id": "42"}
    assert good["last_success_at"] is not None


@pytest.mark.db
def test_partial_run_keeps_continuation_and_is_due_again(conn, settings):
    _seed(conn, n=1)

    def adapter(conn_, source, settings_):
        return AdapterResult(partial=True, cursor={"since_id": "1", "pending": {"next_token": "t"}})

    summary = dispatch(conn, settings, adapters={"x_account": adapter})
    assert summary.partial == 1
    src = conn.execute("SELECT * FROM sources").fetchone()
    assert src["cursor"]["pending"] == {"next_token": "t"}
    assert src["failure_count"] == 0
    assert dispatch(conn, settings, adapters={}).leased == 1  # due immediately


@pytest.mark.db
def test_time_budget_releases_unstarted_leases(conn, settings):
    _seed(conn, n=3)
    ticks = iter([0.0, 0.0, 10_000.0, 10_000.0, 10_000.0])
    summary = dispatch(conn, settings, adapters={}, clock=lambda: next(ticks))
    assert summary.stopped_for_time
    assert summary.skipped == 1
    leased = conn.execute("SELECT count(*) AS n FROM sources WHERE lease_owner IS NOT NULL")
    assert leased.fetchone()["n"] == 0


@pytest.mark.db
def test_budget_cap_is_a_skip_not_a_failure(conn, settings):
    from decimal import Decimal

    from tftp import budget

    _seed(conn, n=1)

    def adapter(conn_, source, settings_):
        raise budget.BudgetExceededError("x", "daily", Decimal("2"), Decimal("2"))

    summary = dispatch(conn, settings, adapters={"x_account": adapter})
    assert (summary.skipped, summary.failed) == (1, 0)
    row = conn.execute("SELECT failure_count FROM sources").fetchone()
    assert row["failure_count"] == 0

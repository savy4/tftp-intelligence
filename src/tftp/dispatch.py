"""The scheduled dispatcher: lease due sources, run their adapters within a time budget, exit.

Milestone 1 ships the skeleton only. No adapters are registered yet, so leased
sources are recorded as 'skipped' and rescheduled. Adapters arrive in
Milestones 2 (direct sources) and 3 (X).
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import psycopg

from tftp import budget, leases
from tftp.config import Settings

log = logging.getLogger(__name__)


@dataclass
class AdapterResult:
    items_seen: int = 0
    items_new: int = 0
    items_duplicate: int = 0
    items_rejected: int = 0
    estimated_cost_usd: float = 0.0
    cursor: dict[str, Any] | None = None  # new cursor to persist (None = unchanged)
    partial: bool = False  # True if stopped early; cursor holds continuation state


class AdapterSkippedError(Exception):
    """Raised by an adapter that is switched off by a safety setting (not a failure)."""


class Adapter(Protocol):
    def __call__(
        self, conn: psycopg.Connection, source: dict[str, Any], settings: Settings
    ) -> AdapterResult: ...


# source_type -> adapter. Populated by later milestones.
ADAPTERS: dict[str, Adapter] = {}


@dataclass
class DispatchSummary:
    owner: str
    leased: int = 0
    succeeded: int = 0
    partial: int = 0
    failed: int = 0
    skipped: int = 0
    stopped_for_time: bool = False
    errors: list[str] = field(default_factory=list)


def make_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _start_run(conn: psycopg.Connection, source_id: int, owner: str) -> int:
    row = conn.execute(
        "INSERT INTO source_runs (source_id, run_owner) VALUES (%s, %s) RETURNING id",
        (source_id, owner),
    ).fetchone()
    conn.commit()
    return row["id"]


def _finish_run(
    conn: psycopg.Connection,
    run_id: int,
    status: str,
    result: AdapterResult | None = None,
    error: str | None = None,
) -> None:
    r = result or AdapterResult()
    conn.execute(
        """
        UPDATE source_runs SET finished_at = now(), status = %s, items_seen = %s,
            items_new = %s, items_duplicate = %s, items_rejected = %s,
            estimated_cost_usd = %s, error = left(%s, 2000)
        WHERE id = %s
        """,
        (
            status,
            r.items_seen,
            r.items_new,
            r.items_duplicate,
            r.items_rejected,
            r.estimated_cost_usd,
            error,
            run_id,
        ),
    )
    conn.commit()


def dispatch(
    conn: psycopg.Connection,
    settings: Settings,
    adapters: dict[str, Adapter] | None = None,
    owner: str | None = None,
    source_types: list[str] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> DispatchSummary:
    """Run one dispatcher cycle. Safe to run concurrently with itself."""
    adapters = ADAPTERS if adapters is None else adapters
    owner = owner or make_owner()
    summary = DispatchSummary(owner=owner)
    deadline = clock() + settings.dispatch_time_budget_sec

    claimed = leases.lease_due_sources(
        conn, owner, settings.lease_seconds, source_types=source_types
    )
    summary.leased = len(claimed)
    log.info("dispatch.start", extra={"owner": owner, "leased": len(claimed)})

    for idx, source in enumerate(claimed):
        if clock() >= deadline:
            # Out of time: hand back unstarted leases so the next run picks them up.
            summary.stopped_for_time = True
            _release_unstarted(conn, [s["id"] for s in claimed[idx:]], owner)
            break

        adapter = adapters.get(source["source_type"])
        run_id = _start_run(conn, source["id"], owner)

        if adapter is None:
            _finish_run(conn, run_id, "skipped", error="no adapter for source type yet")
            leases.release_success(conn, source["id"], owner)
            summary.skipped += 1
            continue

        try:
            result = adapter(conn, source, settings)
        except (AdapterSkippedError, budget.BudgetExceededError) as exc:
            # A spending cap is not a source failure: no backoff, no failure count.
            conn.rollback()
            _finish_run(conn, run_id, "skipped", error=str(exc))
            leases.release_success(conn, source["id"], owner)
            summary.skipped += 1
            continue
        except Exception as exc:  # isolate each source's failure
            conn.rollback()
            msg = f"{type(exc).__name__}: {exc}"
            log.warning(
                f"source.failed {source['key']}", extra={"source": source["key"], "error": msg}
            )
            _finish_run(conn, run_id, "failed", error=msg)
            leases.release_failure(conn, source["id"], owner, msg)
            summary.failed += 1
            summary.errors.append(f"{source['key']}: {msg}")
            continue

        if result.partial:
            _finish_run(conn, run_id, "partial", result)
            # Keep continuation state and retry soon, without counting a failure.
            conn.execute(
                """
                UPDATE sources SET lease_owner = NULL, lease_expires_at = NULL,
                    cursor = COALESCE(%s::jsonb, cursor), next_due_at = now(), updated_at = now()
                WHERE id = %s AND lease_owner = %s
                """,
                (leases.json_or_none(result.cursor), source["id"], owner),
            )
            conn.commit()
            summary.partial += 1
        else:
            _finish_run(conn, run_id, "success", result)
            leases.release_success(conn, source["id"], owner, result.cursor)
            summary.succeeded += 1

    log.info("dispatch.end", extra={**summary.__dict__})
    return summary


def _release_unstarted(conn: psycopg.Connection, ids: list[int], owner: str) -> None:
    if not ids:
        return
    conn.execute(
        """
        UPDATE sources SET lease_owner = NULL, lease_expires_at = NULL
        WHERE id = ANY(%s) AND lease_owner = %s
        """,
        (ids, owner),
    )
    conn.commit()

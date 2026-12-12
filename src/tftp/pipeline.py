"""Process stored items into assessed events.

new item -> topic screen (free) -> freshness -> [AI screen -> AI assessment] or
deterministic assessment -> event clustering -> evidence + assessment rows.

AI is used only when enabled, within budget, and (for X posts) only when sending
X content to the AI provider has been approved. Otherwise a deterministic
assessment is recorded, which can reach review or high-priority lanes but never
'breaking'. Building and sending alerts is Milestone 4.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

from tftp import ai, budget, events, scoring
from tftp.adapters.base import utcnow
from tftp.config import Settings
from tftp.dates import Freshness, classify_freshness, council_freshness
from tftp.screening import Screen, Screener, default_screener

# Sources whose items are leads, never breaking news (a finished records request is
# a story to dig into, not a story happening now).
NEVER_BREAKING = frozenset({"muckrock_api"})

log = logging.getLogger(__name__)

DETERMINISTIC_VERSION = "deterministic-v1"
_EVIDENCE_BY_PROVENANCE = {
    "primary": 12,
    "official": 12,
    "original_reporting": 10,
    "secondary": 6,
    "commentary": 4,
    "unknown": 5,
}


@dataclass
class ProcessSummary:
    processed: int = 0
    screened_out: int = 0
    assessed_ai: int = 0
    assessed_deterministic: int = 0
    ai_errors: int = 0
    budget_stopped: bool = False
    lanes: dict[str, int] = field(default_factory=dict)
    new_events: int = 0
    material_changes: int = 0


STALE_CLAIM_MINUTES = 30


def _recover_stale_claims(conn: psycopg.Connection) -> int:
    """Items left 'processing' by a crashed run go back to 'new'."""
    cur = conn.execute(
        "UPDATE source_items SET status = 'new', claimed_at = NULL "
        "WHERE status = 'processing' AND claimed_at < now() - make_interval(mins => %s)",
        (STALE_CLAIM_MINUTES,),
    )
    conn.commit()
    return cur.rowcount


def _claim_one(conn: psycopg.Connection) -> dict[str, Any] | None:
    """Atomically move one 'new' item to 'processing' and return it with its source."""
    row = conn.execute(
        """
        WITH next AS (
            SELECT id FROM source_items WHERE status = 'new'
            ORDER BY discovered_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
        )
        UPDATE source_items si SET status = 'processing', claimed_at = now()
        FROM next WHERE si.id = next.id
        RETURNING si.id
        """
    ).fetchone()
    conn.commit()
    if row is None:
        return None
    return conn.execute(
        """
        SELECT si.*, s.key AS source_key, s.name AS source_name, s.provenance, s.priority
        FROM source_items si JOIN sources s ON s.id = si.source_id WHERE si.id = %s
        """,
        (row["id"],),
    ).fetchone()


def _set_status(conn: psycopg.Connection, item_id: int, status: str, reason: str | None) -> None:
    conn.execute(
        "UPDATE source_items SET status = %s, reject_reason = %s, claimed_at = NULL WHERE id = %s",
        (status, reason, item_id),
    )


def deterministic_scores(row: dict[str, Any], scr: Screen) -> dict[str, int]:
    return {
        "relevance": min(
            25, 6 + 5 * len(scr.entities) + 3 * len(scr.strong_topics) + min(scr.hits, 4)
        ),
        "novelty": 10,
        "evidence": _EVIDENCE_BY_PROVENANCE.get(row.get("provenance") or "unknown", 5),
        "impact": 5,
        "opportunity": 3,
    }


def _evidence_input(row: dict[str, Any]) -> ai.EvidenceInput:
    pub = row["published_at"].isoformat() if row.get("published_at") else None
    text = "\n".join(t for t in (row.get("title"), row.get("excerpt")) if t)
    return ai.EvidenceInput(
        "E1",
        row.get("publisher") or row["source_name"],
        row.get("canonical_url"),
        pub,
        row["date_status"],
        text,
    )


def process(
    conn: psycopg.Connection,
    settings: Settings,
    limit: int | None = None,
    screener: Screener | None = None,
    now: datetime | None = None,
) -> ProcessSummary:
    screener = screener or default_screener()
    now = now or utcnow()
    summary = ProcessSummary()
    ai_available = settings.ai_analysis_enabled
    _recover_stale_claims(conn)
    for _ in range(limit or settings.process_batch_size):
        row = _claim_one(conn)
        if row is None:
            break
        summary.processed += 1
        scr = screener.screen(row.get("title"), row.get("excerpt"))
        is_x = str(row["source_type"]).startswith("x_")
        ai_judges_x = (
            is_x and ai_available and settings.x_content_to_ai_enabled and settings.ai_screen_all_x
        )
        if not scr.passes and not ai_judges_x:
            _set_status(conn, row["id"], "screened_out", "no topic or entity match")
            summary.screened_out += 1
            conn.commit()
            continue
        if row.get("source_type") == "legistar_api":
            fresh = council_freshness(
                row.get("published_at"),
                row.get("event_at"),
                row.get("updated_at_source"),
                now,
                settings.standard_window_hours,
            )
        else:
            fresh = classify_freshness(
                row.get("published_at"),
                row["date_status"],
                now,
                settings.breaking_window_hours,
                settings.standard_window_hours,
            )
            if fresh == Freshness.BREAKING_ELIGIBLE and row.get("source_type") in NEVER_BREAKING:
                fresh = Freshness.STANDARD
        worth_ai = fresh in (Freshness.BREAKING_ELIGIBLE, Freshness.STANDARD) or row.get(
            "provenance"
        ) in ("primary", "official")
        use_ai = ai_available and worth_ai and (not is_x or settings.x_content_to_ai_enabled)
        if not scr.passes and not use_ai:
            # Only Claude may pass an item the keyword filter rejected.
            _set_status(conn, row["id"], "screened_out", "no topic or entity match")
            summary.screened_out += 1
            conn.commit()
            continue

        output: dict[str, Any]
        model = None
        prompt_version = DETERMINISTIC_VERSION
        title = row.get("title") or "(untitled)"
        status = "other"
        jurisdiction = None
        entities = list(scr.entities)
        claim_type = "unknown"
        investigative = False
        raw_scores = deterministic_scores(row, scr)
        output = {
            "deterministic": True,
            "topics": scr.topics,
            "entities": scr.entities,
            "freshness": str(fresh),
        }
        if use_ai:
            evidence = [_evidence_input(row)]
            try:
                verdict = ai.screen(conn, settings, evidence)
                if not verdict.relevant:
                    _set_status(conn, row["id"], "screened_out", f"ai: {verdict.reason[:200]}")
                    summary.screened_out += 1
                    conn.commit()
                    continue
                va = ai.assess(
                    conn,
                    settings,
                    evidence,
                    context=f"Source: {row['source_name']}. Freshness: {fresh}.",
                    allow_web_search=fresh is Freshness.BREAKING_ELIGIBLE,
                )
                a = va.assessment
                if a.recommendation == "reject":
                    _set_status(conn, row["id"], "screened_out", "ai: recommended reject")
                    summary.screened_out += 1
                    conn.commit()
                    continue
                raw_scores = a.scores.model_dump()
                output = {
                    **a.model_dump(),
                    "dropped_references": va.dropped,
                    "freshness": str(fresh),
                }
                model, prompt_version = va.model, ai.PROMPT_VERSION
                title, status, jurisdiction = a.headline, a.development_status, a.jurisdiction
                entities = sorted(
                    set(entities)
                    | {e.lower() for e in a.entities if e.lower() in screener.config.entities}
                )
                claim_type = a.claim_type
                investigative = a.recommendation == "investigate" or a.new_disclosure_of_older_event
                summary.assessed_ai += 1
            except budget.BudgetExceededError as exc:
                log.warning("process.budget_stop", extra={"error": str(exc)})
                ai_available = False  # keep going without paid calls
                summary.budget_stopped = True
            except Exception as exc:  # AIError, network errors: fall back, don't stall
                log.warning("process.ai_error", extra={"item": row["id"], "error": str(exc)})
                summary.ai_errors += 1
                output["ai_error"] = str(exc)[:300]
        if model is None:
            summary.assessed_deterministic += 1

        if settings.cross_feed_boost and not str(row.get("source_type")).startswith("x_"):
            chatter = scoring.x_chatter(conn, entities, now)
            if chatter:
                # Matt's idea (10 Dec 2026): a contract or record gets more weight when
                # tracked X accounts are already talking about the same company.
                raw_scores = scoring.cross_feed_boost(raw_scores)
                output["cross_feed_x"] = chatter
        scores = scoring.clamp_scores(raw_scores, fresh)
        chosen = scoring.lane(
            scores,
            fresh,
            investigative=investigative,
            thresholds=scoring.Thresholds.from_settings(settings),
        )
        match = events.match_or_create(
            conn,
            row,
            title=title,
            entities=entities,
            status=status,
            jurisdiction=jurisdiction,
            now=now,
        )
        summary.new_events += int(match.created)
        summary.material_changes += int(match.material_change)
        conn.execute(
            "INSERT INTO event_items (event_id, item_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (match.event_id, row["id"]),
        )
        quote = next((q["quote"] for q in output.get("supporting_quotes", [])), None)
        conn.execute(
            """
            INSERT INTO evidence (event_id, item_id, title, publisher, url, published_at,
                                  excerpt, verification, claim_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'unverified', %s)
            """,
            (
                match.event_id,
                row["id"],
                row.get("title"),
                row.get("publisher"),
                row.get("canonical_url") or f"item:{row['id']}",
                row.get("published_at"),
                quote or row.get("excerpt"),
                claim_type,
            ),
        )
        conn.execute(
            """
            INSERT INTO assessments (event_id, event_version, model, prompt_version, output,
                score_relevance, score_freshness, score_novelty, score_evidence, score_impact,
                score_opportunity, score_total, lane)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                match.event_id,
                match.version,
                model,
                prompt_version,
                json.dumps(output, default=str),
                scores.relevance,
                scores.freshness,
                scores.novelty,
                scores.evidence,
                scores.impact,
                scores.opportunity,
                scores.total,
                chosen,
            ),
        )
        _set_status(conn, row["id"], "assessed", None)
        summary.lanes[chosen] = summary.lanes.get(chosen, 0) + 1
        conn.commit()
    conn.commit()
    return summary

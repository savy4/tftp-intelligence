"""Editorial scoring. Totals and lanes are computed here in code, never by a model.

Score (100): relevance 25, freshness 20, novelty 20, evidence 20, public impact 10,
reporting opportunity 5. Freshness is always computed from verified dates, so a
model cannot make a stale or undated item look fresh. The score is editorial
priority, not probability of truth.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tftp.dates import Freshness

MAX = {
    "relevance": 25,
    "freshness": 20,
    "novelty": 20,
    "evidence": 20,
    "impact": 10,
    "opportunity": 5,
}

FRESHNESS_POINTS = {
    Freshness.BREAKING_ELIGIBLE: 20,
    Freshness.STANDARD: 14,
    Freshness.STALE: 4,
    Freshness.UNDATED: 0,
}

BREAKING_MIN = 85
HIGH_MIN = 70
REVIEW_MIN = 50
BREAKING_MIN_EVIDENCE = 12


@dataclass(frozen=True)
class Scores:
    relevance: int
    freshness: int
    novelty: int
    evidence: int
    impact: int
    opportunity: int

    @property
    def total(self) -> int:
        return (
            self.relevance
            + self.freshness
            + self.novelty
            + self.evidence
            + self.impact
            + self.opportunity
        )


CROSS_FEED_WINDOW_DAYS = 7


def x_chatter(conn: Any, entities: list[str], now: Any, limit: int = 5) -> list[str]:
    """X accounts that posted about any of these entities in the last week."""
    if not entities:
        return []
    rows = conn.execute(
        """
        SELECT si.author, max(si.discovered_at) AS last
        FROM events e
        JOIN event_items ei ON ei.event_id = e.id
        JOIN source_items si ON si.id = ei.item_id
        WHERE e.entities && %s AND si.source_type LIKE 'x\\_%%'
          AND si.discovered_at > %s - make_interval(days => %s) AND si.author IS NOT NULL
        GROUP BY si.author ORDER BY last DESC LIMIT %s
        """,
        (entities, now, CROSS_FEED_WINDOW_DAYS, limit),
    ).fetchall()
    return [r["author"] for r in rows]


def cross_feed_boost(raw: dict[str, int]) -> dict[str, int]:
    """Full reporting-opportunity points and +2 impact (still clamped to the maximums)."""
    out = dict(raw)
    out["opportunity"] = MAX["opportunity"]
    out["impact"] = int(out.get("impact", 0) or 0) + 2
    return out


def clamp_scores(raw: dict[str, int], freshness: Freshness) -> Scores:
    """Clamp model-proposed sub-scores to their ranges; freshness comes from code."""

    def c(name: str) -> int:
        value = int(raw.get(name, 0) or 0)
        return max(0, min(MAX[name], value))

    return Scores(
        relevance=c("relevance"),
        freshness=FRESHNESS_POINTS[freshness],
        novelty=c("novelty"),
        evidence=c("evidence"),
        impact=c("impact"),
        opportunity=c("opportunity"),
    )


@dataclass(frozen=True)
class Thresholds:
    """Lane cut-offs; adjustable in settings (SCORE_* / the dashboard)."""

    breaking_min: int = BREAKING_MIN
    high_min: int = HIGH_MIN
    breaking_min_evidence: int = BREAKING_MIN_EVIDENCE

    @classmethod
    def from_settings(cls, settings: Any) -> Thresholds:
        return cls(
            breaking_min=settings.score_breaking_min,
            high_min=settings.score_high_min,
            breaking_min_evidence=settings.score_breaking_min_evidence,
        )


def lane(
    scores: Scores,
    freshness: Freshness,
    investigative: bool = False,
    thresholds: Thresholds | None = None,
) -> str:
    """Choose the alert lane. Only breaking-eligible freshness can ever be 'breaking'."""
    t = thresholds or Thresholds()
    total = scores.total
    if (
        freshness is Freshness.BREAKING_ELIGIBLE
        and total >= t.breaking_min
        and scores.evidence >= t.breaking_min_evidence
    ):
        return "breaking"
    fresh_enough = freshness in (Freshness.BREAKING_ELIGIBLE, Freshness.STANDARD)
    if fresh_enough and total >= t.high_min:
        return "high_priority"
    if investigative and scores.evidence >= 12 and scores.novelty >= 12:
        # Older evidence can still be a genuinely new disclosure worth digging into.
        return "investigative"
    if total >= REVIEW_MIN and freshness is not Freshness.UNDATED:
        return "review" if not fresh_enough else "standard"
    if total >= REVIEW_MIN:
        return "review"
    return "rejected"

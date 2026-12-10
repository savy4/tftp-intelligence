"""Editorial scoring. Totals and lanes are computed here in code, never by a model.

Score (100): relevance 25, freshness 20, novelty 20, evidence 20, public impact 10,
reporting opportunity 5. Freshness is always computed from verified dates, so a
model cannot make a stale or undated item look fresh. The score is editorial
priority, not probability of truth.
"""

from __future__ import annotations

from dataclasses import dataclass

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


def lane(scores: Scores, freshness: Freshness, investigative: bool = False) -> str:
    """Choose the alert lane. Only breaking-eligible freshness can ever be 'breaking'."""
    total = scores.total
    if (
        freshness is Freshness.BREAKING_ELIGIBLE
        and total >= BREAKING_MIN
        and scores.evidence >= BREAKING_MIN_EVIDENCE
    ):
        return "breaking"
    fresh_enough = freshness in (Freshness.BREAKING_ELIGIBLE, Freshness.STANDARD)
    if fresh_enough and total >= HIGH_MIN:
        return "high_priority"
    if investigative and scores.evidence >= 12 and scores.novelty >= 12:
        # Older evidence can still be a genuinely new disclosure worth digging into.
        return "investigative"
    if total >= REVIEW_MIN and freshness is not Freshness.UNDATED:
        return "review" if not fresh_enough else "standard"
    if total >= REVIEW_MIN:
        return "review"
    return "rejected"

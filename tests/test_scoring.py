from tftp.dates import Freshness
from tftp.scoring import clamp_scores, lane

STRONG = {"relevance": 25, "novelty": 20, "evidence": 20, "impact": 10, "opportunity": 5}


def test_freshness_comes_from_code_and_values_clamped():
    s = clamp_scores({**STRONG, "freshness": 20, "relevance": 99}, Freshness.STALE)
    assert s.freshness == 4
    assert s.relevance == 25


def test_only_fresh_verified_items_can_break():
    assert lane(clamp_scores(STRONG, Freshness.BREAKING_ELIGIBLE), Freshness.BREAKING_ELIGIBLE) == (
        "breaking"
    )
    for fresh in (Freshness.STANDARD, Freshness.STALE, Freshness.UNDATED):
        assert lane(clamp_scores(STRONG, fresh), fresh) != "breaking"


def test_breaking_needs_evidence():
    weak = {**STRONG, "evidence": 8}
    assert lane(clamp_scores(weak, Freshness.BREAKING_ELIGIBLE), Freshness.BREAKING_ELIGIBLE) == (
        "high_priority"
    )


def test_stale_strong_item_goes_investigative_or_review():
    s = clamp_scores(STRONG, Freshness.STALE)
    assert lane(s, Freshness.STALE, investigative=True) == "investigative"
    assert lane(s, Freshness.STALE) == "review"


def test_low_scores_rejected():
    low = {"relevance": 5, "novelty": 2, "evidence": 2, "impact": 1, "opportunity": 0}
    assert lane(clamp_scores(low, Freshness.STANDARD), Freshness.STANDARD) == "rejected"

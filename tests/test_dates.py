from datetime import UTC, datetime, timedelta

import pytest

from tftp.dates import DateStatus, Freshness, classify_freshness, parse_date, resolve_published

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "expected", "precise"),
    [
        ("2026-12-10T08:30:00Z", datetime(2026, 12, 10, 8, 30, tzinfo=UTC), True),
        ("2026-12-10T03:30:00-05:00", datetime(2026, 12, 10, 8, 30, tzinfo=UTC), True),
        ("Wed, 09 Dec 2026 20:00:00 -0500", datetime(2026, 12, 10, 1, 0, tzinfo=UTC), True),
        ("Wed, 09 Dec 2026 20:00:00 GMT", datetime(2026, 12, 9, 20, 0, tzinfo=UTC), True),
        ("2026-12-10", datetime(2026, 12, 10, tzinfo=UTC), False),
        ("12/09/2026", datetime(2026, 12, 9, tzinfo=UTC), False),
        ("12/01/2026 10:08:00", datetime(2026, 12, 1, 10, 8, tzinfo=UTC), False),
        ("December 9, 2026", datetime(2026, 12, 9, tzinfo=UTC), False),
        ("Feb 2, 2026", datetime(2026, 2, 2, tzinfo=UTC), False),
        ("2026-12-10T08:30:00", datetime(2026, 12, 10, 8, 30, tzinfo=UTC), False),  # no tz
    ],
)
def test_parse_formats(raw, expected, precise):
    parsed = parse_date(raw)
    assert parsed is not None
    assert parsed.value == expected
    assert parsed.precise is precise


@pytest.mark.parametrize("raw", [None, "", "yesterday", "13/45/2026", "not a date"])
def test_unparseable(raw):
    assert parse_date(raw) is None


def test_verified_and_approximate():
    assert resolve_published(["2026-12-10T08:00:00Z"], NOW) == (
        datetime(2026, 12, 10, 8, tzinfo=UTC),
        DateStatus.VERIFIED,
    )
    assert resolve_published(["2026-12-10"], NOW)[1] is DateStatus.APPROXIMATE
    assert resolve_published([], NOW) == (None, DateStatus.UNKNOWN)
    assert resolve_published(["garbage"], NOW) == (None, DateStatus.UNKNOWN)


def test_conflicting_candidates():
    value, status = resolve_published(["2026-12-10T08:00:00Z", "2026-11-01T08:00:00Z"], NOW)
    assert status is DateStatus.CONFLICTING
    assert value == datetime(2026, 11, 1, 8, tzinfo=UTC)  # earliest, never the fresher one


def test_future_dates_rejected():
    assert resolve_published(["2027-01-01T00:00:00Z"], NOW) == (None, DateStatus.CONFLICTING)
    _, status = resolve_published(["2026-12-10T08:00:00Z", "2027-01-01T00:00:00Z"], NOW)
    assert status is DateStatus.CONFLICTING
    # Small clock skew is tolerated
    assert resolve_published(["2026-12-10T12:05:00Z"], NOW)[1] is DateStatus.VERIFIED


def test_freshness_lanes():
    def lane(hours_ago, status=DateStatus.VERIFIED):
        return classify_freshness(NOW - timedelta(hours=hours_ago), status, NOW)

    assert lane(1) is Freshness.BREAKING_ELIGIBLE
    assert lane(7) is Freshness.STANDARD
    assert lane(30) is Freshness.STALE
    # date-only values never break, but get a day of slack for "standard"
    assert lane(1, DateStatus.APPROXIMATE) is Freshness.STANDARD
    assert lane(40, DateStatus.APPROXIMATE) is Freshness.STANDARD
    assert lane(50, DateStatus.APPROXIMATE) is Freshness.STALE
    # unknown or conflicting dates can never break, however recent
    assert lane(1, DateStatus.CONFLICTING) is Freshness.UNDATED
    assert classify_freshness(None, DateStatus.UNKNOWN, NOW) is Freshness.UNDATED


def test_old_article_discovered_now_is_stale():
    # Delayed indexing: we only just found it, but it was published last month.
    published, status = resolve_published(["2026-11-05T09:00:00Z"], NOW)
    assert classify_freshness(published, status, NOW) is Freshness.STALE


def test_future_published_is_undated():
    assert (
        classify_freshness(NOW + timedelta(hours=3), DateStatus.VERIFIED, NOW) is Freshness.UNDATED
    )

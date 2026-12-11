"""Date parsing and freshness rules.

Principles (from the plan):
- Everything is stored in UTC.
- Crawl/index/retrieval time is never used as a publication date.
- A date-only value is 'approximate'; a timezone-less timestamp is 'approximate'.
- Disagreeing candidate dates are 'conflicting'; dates in the future are rejected.
- Unknown or conflicting dates can never make an item breaking-eligible.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum

FUTURE_TOLERANCE = timedelta(minutes=10)
CONFLICT_THRESHOLD = timedelta(hours=24)

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_US_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_US_DATETIME = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?$")
_MONTH_NAME = re.compile(r"^(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2}),?\s+(?P<year>\d{4})$")


class DateStatus(StrEnum):
    VERIFIED = "verified"
    APPROXIMATE = "approximate"
    CONFLICTING = "conflicting"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ParsedDate:
    value: datetime  # always timezone-aware UTC
    precise: bool  # False for date-only or timezone-less input


def parse_date(raw: object) -> ParsedDate | None:
    """Parse common feed/API/page date formats into UTC. Returns None if unparseable."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return ParsedDate(raw.replace(tzinfo=UTC), precise=False)
        return ParsedDate(raw.astimezone(UTC), precise=True)
    if isinstance(raw, date):
        return ParsedDate(datetime(raw.year, raw.month, raw.day, tzinfo=UTC), precise=False)
    text = str(raw).strip()
    if not text:
        return None
    if _DATE_ONLY.match(text):
        d = date.fromisoformat(text)
        return ParsedDate(datetime(d.year, d.month, d.day, tzinfo=UTC), precise=False)
    m = _US_DATE.match(text)
    if m:
        month, day, year = (int(x) for x in m.groups())
        try:
            return ParsedDate(datetime(year, month, day, tzinfo=UTC), precise=False)
        except ValueError:
            return None
    m = _US_DATETIME.match(text)
    if m:
        month, day, year, hour, minute = (int(x) for x in m.groups()[:5])
        second = int(m.group(6) or 0)
        try:
            # No timezone given: keep the clock time but mark it imprecise.
            return ParsedDate(
                datetime(year, month, day, hour, minute, second, tzinfo=UTC), precise=False
            )
        except ValueError:
            return None
    m = _MONTH_NAME.match(text)
    if m:
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                d = datetime.strptime(f"{m['mon']} {m['day']} {m['year']}", fmt)
            except ValueError:
                continue
            return ParsedDate(d.replace(tzinfo=UTC), precise=False)
        return None
    iso = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        return parse_date(datetime.fromisoformat(iso))
    except ValueError:
        pass
    try:
        return parse_date(parsedate_to_datetime(text))
    except (TypeError, ValueError, IndexError):
        return None


def resolve_published(
    candidates: list[object], now: datetime
) -> tuple[datetime | None, DateStatus]:
    """Pick a publication date from candidate values and classify confidence.

    Candidates come from the source itself (feed fields, page metadata, API fields),
    never from when we fetched it.
    """
    parsed = [p for p in (parse_date(c) for c in candidates) if p is not None]
    # Future dates are not trusted at all.
    valid = [p for p in parsed if p.value <= now + FUTURE_TOLERANCE]
    if not valid:
        return None, (DateStatus.CONFLICTING if parsed else DateStatus.UNKNOWN)
    values = [p.value for p in valid]
    if max(values) - min(values) > CONFLICT_THRESHOLD:
        return min(values), DateStatus.CONFLICTING
    best = next((p for p in valid if p.precise), valid[0])
    if len(valid) < len(parsed):  # some candidate was in the future
        return best.value, DateStatus.CONFLICTING
    return best.value, DateStatus.VERIFIED if best.precise else DateStatus.APPROXIMATE


class Freshness(StrEnum):
    BREAKING_ELIGIBLE = "breaking_eligible"
    STANDARD = "standard"
    STALE = "stale"
    UNDATED = "undated"


def classify_freshness(
    published_at: datetime | None,
    status: DateStatus | str,
    now: datetime,
    breaking_hours: int = 6,
    standard_hours: int = 24,
) -> Freshness:
    """Freshness lane for an item. Only verified, recent dates can be breaking."""
    status = DateStatus(status)
    if published_at is None or status in (DateStatus.UNKNOWN, DateStatus.CONFLICTING):
        return Freshness.UNDATED
    age = now - published_at
    if age < -FUTURE_TOLERANCE:
        return Freshness.UNDATED
    if status is DateStatus.VERIFIED and age <= timedelta(hours=breaking_hours):
        return Freshness.BREAKING_ELIGIBLE
    # Approximate (date-only) values get a day of slack: "today" could be up to 24h old.
    slack = timedelta(hours=24) if status is DateStatus.APPROXIMATE else timedelta(0)
    if age <= timedelta(hours=standard_hours) + slack:
        return Freshness.STANDARD
    return Freshness.STALE


def council_freshness(
    introduced: datetime | None,
    agenda: datetime | None,
    modified: datetime | None,
    now: datetime,
    standard_hours: int = 24,
    max_age_days: int = 180,
) -> Freshness:
    """Freshness for council records, which are introduced weeks before a vote.

    Recent activity counts, not the introduction date: an agenda date from yesterday
    to 30 days ahead, or a change by the council in the last day (plus a day of slack,
    since the change time is the council system's own). Records introduced more than
    `max_age_days` ago stay stale even after a small edit, so old contracts that
    resurface do not look new. Never breaking: these are early-warning leads.
    """
    if introduced is not None and now - introduced > timedelta(days=max_age_days):
        return Freshness.STALE
    if agenda is not None and -timedelta(days=1) <= agenda - now <= timedelta(days=30):
        return Freshness.STANDARD
    if modified is not None and now - modified <= timedelta(hours=standard_hours + 24):
        return Freshness.STANDARD
    return Freshness.STALE if introduced or agenda or modified else Freshness.UNDATED

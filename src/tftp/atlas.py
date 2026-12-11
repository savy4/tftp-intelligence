"""EFF Atlas of Surveillance as reference data.

The Atlas lists which US agencies use which surveillance technologies. We keep a
local copy (refreshed weekly by `tftp run` when ATLAS_ENABLED=true) and add one line
to alerts about a place and a technology:

- "📚 Atlas: Denver Police Department already listed for license plate readers (Flock)"
- "📚 Atlas: no Denver, CO listing for license plate readers yet, possible new adoption"

It is a hint for reporters, never a score input: the Atlas is incomplete and lags.

The CSV is larger than the usual 2 MB fetch cap, so it has its own cap
(ATLAS_MAX_MB). Column names are matched case-insensitively and tolerate small
changes; the header could not be checked from the build environment, so run
`tftp atlas refresh` once and look at the counts before relying on it.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import psycopg

from tftp.adapters import base
from tftp.adapters.base import check_status
from tftp.config import Settings

log = logging.getLogger(__name__)

REFRESH_KEY = "atlas_refreshed_at"
REFRESH_EVERY = timedelta(days=7)

# Technology words in alert text -> words that identify the Atlas technology column.
TECH_TERMS: dict[str, tuple[tuple[str, ...], str]] = {
    "alpr": (("license plate", "alpr", "lpr", "flock"), "license plate readers"),
    "face": (("facial recognition", "face recognition", "clearview"), "face recognition"),
    "gunshot": (("shotspotter", "gunshot detection", "soundthinking"), "gunshot detection"),
    "drone": (("drone",), "drones"),
    "rtcc": (("real-time crime center", "real time crime center"), "real-time crime center"),
    "cell_site": (
        ("cell-site simulator", "stingray", "cell site simulator"),
        "cell-site simulator",
    ),
    "bodycam": (("body camera", "body-worn camera", "bodycam"), "body-worn cameras"),
    "predictive": (("predictive policing",), "software-directed (predictive) policing"),
}
ATLAS_TECH_MATCH = {
    "alpr": "license plate",
    "face": "face recognition",
    "gunshot": "gunshot",
    "drone": "drone",
    "rtcc": "real-time crime",
    "cell_site": "cell-site",
    "bodycam": "body-worn",
    "predictive": "software-directed",
}

STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA",
    "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI",
    "wyoming": "WY", "district of columbia": "DC", "puerto rico": "PR",
}  # fmt: skip
_ABBREVS = set(STATES.values())

_COLUMNS = {
    "agency": ("agency",),
    "city": ("city",),
    "county": ("county",),
    "state": ("state",),
    "technology": ("technology", "type of technology"),
    "vendor": ("vendor",),
}


@dataclass
class RefreshResult:
    rows: int
    skipped: bool = False
    error: str | None = None


def _norm_state(value: str | None) -> str | None:
    v = (value or "").strip()
    if v.upper() in _ABBREVS:
        return v.upper()
    return STATES.get(v.lower())


def parse_csv(text: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower(): h for h in reader.fieldnames or []}
    cols: dict[str, str] = {}
    for name, options in _COLUMNS.items():
        for opt in options:
            if opt in headers:
                cols[name] = headers[opt]
                break
    missing = {"agency", "state", "technology"} - cols.keys()
    if missing:
        raise ValueError(f"Atlas CSV is missing columns: {sorted(missing)}")
    out = []
    for row in reader:
        rec = {k: (row.get(src) or "").strip() for k, src in cols.items()}
        rec["state"] = _norm_state(rec.get("state")) or rec.get("state", "")
        if rec["agency"] and rec["technology"]:
            out.append(rec)
    return out


def refresh(conn: psycopg.Connection, settings: Settings, now: datetime, force: bool = False):
    if not settings.atlas_enabled:
        return RefreshResult(0, skipped=True)
    row = conn.execute(
        "SELECT value #>> '{}' AS v FROM app_settings WHERE key = %s", (REFRESH_KEY,)
    ).fetchone()
    if row and row["v"] and not force:
        last = datetime.fromisoformat(row["v"])
        if now - last < REFRESH_EVERY:
            return RefreshResult(0, skipped=True)
    try:
        res = base.HTTP.get(settings.atlas_csv_url, max_bytes=settings.atlas_max_mb * 1024 * 1024)
        check_status(res, settings.atlas_csv_url)
        rows = parse_csv(res.content.decode("utf-8-sig", errors="replace"))
    except Exception as exc:  # never fail the run over reference data
        log.warning("atlas.refresh_failed", extra={"error": str(exc)[:200]})
        return RefreshResult(0, error=type(exc).__name__)
    if len(rows) < 100:  # a broken download must not wipe the copy we have
        log.warning("atlas.refresh_too_small", extra={"rows": len(rows)})
        return RefreshResult(len(rows), error="too few rows")
    with conn.transaction():
        conn.execute("DELETE FROM atlas_entries")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO atlas_entries (agency, city, county, state, technology, vendor) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                [
                    (
                        r["agency"][:300],
                        r.get("city", "")[:120],
                        r.get("county", "")[:120],
                        r.get("state", "")[:40],
                        r["technology"][:200],
                        r.get("vendor", "")[:200],
                    )
                    for r in rows
                ],
            )
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (%s, to_jsonb(%s::text)) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (REFRESH_KEY, now.isoformat()),
        )
    return RefreshResult(len(rows))


def detect_tech(text: str) -> str | None:
    low = (text or "").lower()
    for key, (words, _label) in TECH_TERMS.items():
        if any(re.search(rf"\b{re.escape(w)}", low) for w in words):
            return key
    return None


def parse_place(jurisdiction: str | None) -> tuple[str, str] | None:
    """'Denver, Colorado' / 'Denver, CO' / 'City of Denver, CO' -> ('denver', 'CO')."""
    if not jurisdiction or "," not in jurisdiction:
        return None
    place, _, rest = jurisdiction.rpartition(",")
    state = _norm_state(rest.strip().split(" (")[0])
    if not state:
        return None
    place = re.sub(r"^(city|town|village|county) of\s+", "", place.strip(), flags=re.I)
    place = place.split(",")[-1].strip()
    return (place.lower(), state) if place else None


def note(conn: psycopg.Connection, jurisdiction: str | None, text: str) -> str | None:
    """One line about what the Atlas already records for this place and technology."""
    place = parse_place(jurisdiction)
    tech = detect_tech(text)
    if not place or not tech:
        return None
    if conn.execute("SELECT 1 FROM atlas_entries LIMIT 1").fetchone() is None:
        return None  # no reference data loaded
    city, state = place
    label = TECH_TERMS[tech][1]
    pattern = f"%{ATLAS_TECH_MATCH[tech]}%"
    hits = conn.execute(
        """
        SELECT agency, vendor FROM atlas_entries
        WHERE state = %s AND technology ILIKE %s
          AND (lower(city) = %s OR lower(county) = %s OR lower(county) = %s
               OR lower(agency) LIKE %s)
        ORDER BY agency LIMIT 3
        """,
        (state, pattern, city, city, f"{city} county", f"%{city}%"),
    ).fetchall()
    if hits:
        first: dict[str, Any] = hits[0]
        vendor = f" ({first['vendor']})" if first["vendor"] else ""
        more = f" and {len(hits) - 1} more" if len(hits) > 1 else ""
        return f"📚 Atlas: {first['agency']}{vendor}{more} already listed for {label}"
    return f"📚 Atlas: no {city.title()}, {state} listing for {label} yet, possible new adoption"

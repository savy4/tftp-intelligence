"""Free official government APIs: Federal Register, SEC EDGAR, USAspending, SAM.gov.

Response shapes follow each API's public documentation. They could not be
exercised live from the build environment, so each adapter must be checked with
`tftp sources test <key>` before its source is enabled.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, check_status, run_collector
from tftp.config import Settings
from tftp.dates import parse_date, resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem

# --------------------------------------------------------------------------- Federal Register

FEDERAL_REGISTER_URL = "https://www.federalregister.gov/api/v1/documents.json"
FR_FIELDS = [
    "document_number",
    "title",
    "abstract",
    "html_url",
    "publication_date",
    "type",
    "agencies",
    "signing_date",
]


def federal_register_url(term: str, since: datetime) -> str:
    params: list[tuple[str, str]] = [
        ("conditions[term]", term),
        ("conditions[publication_date][gte]", since.date().isoformat()),
        ("order", "newest"),
        ("per_page", "20"),
    ]
    params += [("fields[]", f) for f in FR_FIELDS]
    return f"{FEDERAL_REGISTER_URL}?{urlencode(params)}"


def parse_federal_register(data: dict[str, Any], now: datetime) -> list[NormalizedItem]:
    items = []
    for doc in data.get("results") or []:
        number = doc.get("document_number")
        if not number:
            continue
        published, status = resolve_published([doc.get("publication_date")], now)
        signed = parse_date(doc.get("signing_date"))
        agencies = [a.get("name") for a in doc.get("agencies") or [] if a.get("name")]
        items.append(
            NormalizedItem(
                external_id=str(number),
                title=doc.get("title"),
                url=doc.get("html_url"),
                publisher="Federal Register",
                author=", ".join(agencies) or None,
                summary=doc.get("abstract"),
                published_at=published,
                event_at=signed.value if signed else None,
                date_status=status,
                raw={"type": doc.get("type"), "agencies": agencies},
            )
        )
    return items


def _collect_federal_register(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    terms = (source.get("config") or {}).get("terms") or []
    if not terms:
        raise AdapterError("federal_register_api source needs config.terms")
    since = now - timedelta(days=int((source.get("config") or {}).get("lookback_days", 7)))
    items: list[NormalizedItem] = []
    for term in terms:
        url = federal_register_url(term, since)
        res = base.HTTP.get(url, headers={"Accept": "application/json"})
        check_status(res, FEDERAL_REGISTER_URL)
        items += parse_federal_register(_json(res.content), now)
    return items


def federal_register_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect_federal_register)


# --------------------------------------------------------------------------- SEC EDGAR

EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
DEFAULT_FORMS = ["8-K", "10-K", "10-Q", "S-1", "S-3", "DEF 14A", "SC 13D", "SC 13G"]


def parse_edgar_submissions(
    data: dict[str, Any], now: datetime, forms: list[str], limit: int = 40
) -> list[NormalizedItem]:
    recent = (data.get("filings") or {}).get("recent") or {}
    cols = [
        "accessionNumber",
        "form",
        "filingDate",
        "acceptanceDateTime",
        "primaryDocument",
        "primaryDocDescription",
        "reportDate",
    ]
    rows = zip(*(recent.get(c) or [] for c in cols), strict=False)
    cik = str(data.get("cik", "")).lstrip("0")
    name = data.get("name")
    wanted = {f.upper() for f in forms}
    items = []
    for accession, form, filed, accepted, doc, desc, report in rows:
        if str(form).upper() not in wanted:
            continue
        published, status = resolve_published([accepted or filed], now)
        folder = str(accession).replace("-", "")
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{folder}/{doc}" if doc else None
        report_date = parse_date(report) if report else None
        items.append(
            NormalizedItem(
                external_id=str(accession),
                title=f"{name}: {form}" + (f" ({desc})" if desc else ""),
                url=url,
                publisher="SEC EDGAR",
                author=name,
                summary=desc,
                published_at=published,
                event_at=report_date.value if report_date else None,
                date_status=status,
                raw={"form": form, "filing_date": filed},
            )
        )
        if len(items) >= limit:
            break
    return items


def _collect_edgar(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    cik = str(config.get("cik") or "").strip()
    if not cik.isdigit():
        raise AdapterError("sec_edgar source needs a numeric config.cik")
    if not settings.sec_edgar_user_agent:
        raise AdapterError("SEC requires SEC_EDGAR_USER_AGENT (name and contact email)")
    url = EDGAR_SUBMISSIONS.format(cik=cik.zfill(10))
    res = base.HTTP.get(
        url, headers={"User-Agent": settings.sec_edgar_user_agent, "Accept": "application/json"}
    )
    check_status(res, url)
    return parse_edgar_submissions(_json(res.content), now, config.get("forms") or DEFAULT_FORMS)


def sec_edgar_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect_edgar)


# --------------------------------------------------------------------------- USAspending

USASPENDING_URL = "https://api.usaspending.gov/api/v2/search/spending_by_award/"
USASPENDING_FIELDS = [
    "Award ID",
    "Recipient Name",
    "Award Amount",
    "Awarding Agency",
    "Description",
    "Start Date",
    "Last Modified Date",
    "generated_internal_id",
]
CONTRACT_TYPES = ["A", "B", "C", "D"]


def usaspending_body(recipients: list[str], since: datetime, until: datetime) -> dict[str, Any]:
    return {
        "filters": {
            "recipient_search_text": recipients,
            "award_type_codes": CONTRACT_TYPES,
            "time_period": [
                {
                    "start_date": since.date().isoformat(),
                    "end_date": until.date().isoformat(),
                    "date_type": "last_modified_date",
                }
            ],
        },
        "fields": USASPENDING_FIELDS,
        "sort": "Last Modified Date",
        "order": "desc",
        "limit": 50,
        "page": 1,
    }


def parse_usaspending(data: dict[str, Any], now: datetime) -> list[NormalizedItem]:
    items = []
    for award in data.get("results") or []:
        internal = award.get("generated_internal_id")
        if not internal:
            continue
        modified, status = resolve_published([award.get("Last Modified Date")], now)
        start = parse_date(award.get("Start Date"))
        amount = award.get("Award Amount")
        title = (
            f"{award.get('Awarding Agency') or 'Federal agency'} contract with "
            f"{award.get('Recipient Name') or 'unknown recipient'}"
            + (f" (${amount:,.0f})" if isinstance(amount, int | float) else "")
        )
        items.append(
            NormalizedItem(
                external_id=str(internal),
                title=title,
                url=f"https://www.usaspending.gov/award/{internal}",
                publisher="USAspending.gov",
                author=award.get("Awarding Agency"),
                summary=award.get("Description"),
                # USAspending has no publication date; the record's last-modified date
                # is the closest honest equivalent, and a later value means a modification.
                published_at=modified,
                updated_at_source=modified,
                event_at=start.value if start else None,
                date_status=status,
                raw={
                    "award_id": award.get("Award ID"),
                    "amount": amount,
                    "recipient": award.get("Recipient Name"),
                },
            )
        )
    return items


def _collect_usaspending(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    recipients = config.get("recipients") or []
    if not recipients:
        raise AdapterError("usaspending_api source needs config.recipients")
    since = now - timedelta(days=int(config.get("lookback_days", 30)))
    res = base.HTTP.request("POST", USASPENDING_URL, json=usaspending_body(recipients, since, now))
    check_status(res, USASPENDING_URL)
    return parse_usaspending(_json(res.content), now)


def usaspending_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect_usaspending)


# --------------------------------------------------------------------------- SAM.gov

SAM_URL = "https://api.sam.gov/opportunities/v2/search"
# SAM.gov often takes 15-30 s to answer; the first cloud run timed out at the default 15 s.
SAM_TIMEOUT_SEC = 45.0


def sam_url(api_key: str, term: str, since: datetime, until: datetime) -> str:
    params = {
        "api_key": api_key,
        "title": term,
        "postedFrom": since.strftime("%m/%d/%Y"),
        "postedTo": until.strftime("%m/%d/%Y"),
        "limit": "50",
        "offset": "0",
    }
    return f"{SAM_URL}?{urlencode(params)}"


def parse_sam(data: dict[str, Any], now: datetime) -> list[NormalizedItem]:
    items = []
    for opp in data.get("opportunitiesData") or []:
        notice = opp.get("noticeId")
        if not notice:
            continue
        published, status = resolve_published([opp.get("postedDate")], now)
        items.append(
            NormalizedItem(
                external_id=str(notice),
                title=opp.get("title"),
                url=opp.get("uiLink") or f"https://sam.gov/opp/{notice}/view",
                publisher="SAM.gov",
                author=opp.get("fullParentPathName"),
                summary=f"{opp.get('type') or 'Notice'}; solicitation "
                f"{opp.get('solicitationNumber') or 'n/a'}",
                published_at=published,
                date_status=status,
                raw={
                    "type": opp.get("type"),
                    "solicitation": opp.get("solicitationNumber"),
                    "response_deadline": opp.get("responseDeadLine"),
                },
            )
        )
    return items


def _collect_sam(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    terms = config.get("terms") or []
    if not terms:
        raise AdapterError("sam_gov_api source needs config.terms")
    if not settings.sam_gov_api_key:
        raise AdapterError("SAM_GOV_API_KEY is not set")
    key = settings.sam_gov_api_key.get_secret_value()
    since = now - timedelta(days=int(config.get("lookback_days", 7)))
    items: list[NormalizedItem] = []
    for term in terms:
        res = base.HTTP.get(
            sam_url(key, term, since, now),
            headers={"Accept": "application/json"},
            timeout=SAM_TIMEOUT_SEC,
        )
        check_status(res, SAM_URL)  # never echo the URL: it carries the API key
        items += parse_sam(_json(res.content), now)
    return items


def sam_gov_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect_sam)


def _json(content: bytes) -> dict[str, Any]:
    try:
        data = json.loads(content)
    except ValueError as exc:
        raise AdapterError(f"invalid JSON response: {exc}") from exc
    if not isinstance(data, dict):
        raise AdapterError("unexpected JSON shape")
    return data


__all__ = [
    "federal_register_adapter",
    "sam_gov_adapter",
    "sec_edgar_adapter",
    "usaspending_adapter",
]

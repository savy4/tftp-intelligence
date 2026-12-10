"""Normalized items and the helpers that make deduplication work."""

from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from tftp.dates import DateStatus

# Query parameters that never identify content.
_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "igshid",
    "ref",
    "ref_src",
    "cmpid",
    "cmp",
    "s_kwcid",
    "_hsenc",
    "_hsmi",
    "mkt_tok",
    "yclid",
    "twclid",
    "src",
}
_TRACKING_PREFIXES = ("utm_", "pk_", "hsa_", "oly_")

EXCERPT_MAX = 500  # short excerpts only: no full articles


def canonicalize_url(url: str) -> str:
    """Normalize a URL for deduplication while keeping identifying parameters.

    Lowercases scheme/host, drops default ports, fragments, tracking params and
    trailing slashes, and sorts remaining query parameters.
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    netloc = (
        host
        if port is None or (scheme, port) in (("http", 80), ("https", 443))
        else (f"{host}:{port}")
    )
    path = re.sub(r"/{2,}", "/", parts.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    query = sorted(
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith(_TRACKING_PREFIXES)
    )
    # http and https versions of the same page are the same document
    return urlunsplit(
        ("https" if scheme in ("http", "https") else scheme, netloc, path, urlencode(query), "")
    )


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def clean_text(raw: str | None) -> str | None:
    """Strip tags, decode entities and collapse whitespace."""
    if raw is None:
        return None
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def normalize_title(title: str | None) -> str | None:
    """Lowercase, accent-free, punctuation-free title for fuzzy duplicate detection."""
    if not title:
        return None
    text = unicodedata.normalize("NFKD", title)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def excerpt(text: str | None, limit: int = EXCERPT_MAX) -> str | None:
    text = clean_text(text)
    if text is None or len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut + "…"


@dataclass
class NormalizedItem:
    external_id: str
    title: str | None
    url: str | None = None
    author: str | None = None
    publisher: str | None = None
    summary: str | None = None
    published_at: datetime | None = None
    updated_at_source: datetime | None = None
    event_at: datetime | None = None
    date_status: DateStatus = DateStatus.UNKNOWN
    language: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def canonical_url(self) -> str | None:
        return canonicalize_url(self.url) if self.url else None

    @property
    def url_hash(self) -> str | None:
        c = self.canonical_url
        return sha256(c) if c else None

    @property
    def normalized_title(self) -> str | None:
        return normalize_title(self.title)

    @property
    def content_hash(self) -> str:
        return sha256(f"{self.normalized_title or ''}\n{clean_text(self.summary) or ''}")

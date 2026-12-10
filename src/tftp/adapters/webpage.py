"""Public webpage monitoring (newsroom listings without feeds).

A listing page is fetched and links matching the source's `link_pattern` are
treated as items. For links we have not stored yet, the linked page is fetched
(up to `max_detail_fetches` per run) to read its title and publication date from
standard metadata. Links over the cap are picked up on the next run.

Source config keys:
  link_pattern        regex matched against absolute link URLs (required)
  exclude_pattern     regex of links to ignore (optional)
  max_detail_fetches  default 5
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
import psycopg

from tftp.adapters import base
from tftp.adapters.base import AdapterError, check_status, conditional_get, run_collector
from tftp.config import Settings
from tftp.dates import resolve_published
from tftp.dispatch import AdapterResult
from tftp.items import NormalizedItem, canonicalize_url, clean_text
from tftp.net import ResponseTooLargeError, UnsafeURLError

log = logging.getLogger(__name__)

GENERIC_LINK_TEXT = {
    "read article",
    "read more",
    "learn more",
    "more",
    "continue reading",
    "view",
    "here",
    "click here",
    "read the release",
    "read",
    "details",
}
MAX_LINKS = 60


@dataclass
class _Link:
    href: str
    text: str


@dataclass
class PageMeta:
    title: str | None = None
    description: str | None = None
    published: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    author: str | None = None
    site_name: str | None = None
    canonical: str | None = None
    title_from_tag: bool = False  # True if only the <title> element supplied the title


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[_Link] = []
        self.meta = PageMeta()
        self._a: _Link | None = None
        self._in_title = False
        self._title_parts: list[str] = []
        self._in_jsonld = False
        self._jsonld_parts: list[str] = []
        self.jsonld: list[str] = []
        self._time_attr: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a" and a.get("href"):
            self._a = _Link(a["href"], "")
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            content = a.get("content", "")
            if not content:
                return
            if key in ("og:title", "twitter:title") and not self.meta.title:
                self.meta.title = content
            elif key in ("og:description", "description") and not self.meta.description:
                self.meta.description = content
            elif key in (
                "article:published_time",
                "datepublished",
                "date",
                "dc.date",
                "publish-date",
                "pubdate",
                "parsely-pub-date",
            ):
                self.meta.published.append(content)
            elif key in ("article:modified_time", "datemodified", "og:updated_time"):
                self.meta.modified.append(content)
            elif key in ("author", "article:author") and not self.meta.author:
                self.meta.author = content
            elif key == "og:site_name":
                self.meta.site_name = content
        elif tag == "link" and a.get("rel", "").lower() == "canonical" and a.get("href"):
            self.meta.canonical = a["href"]
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in_jsonld = True
            self._jsonld_parts = []
        elif tag == "time" and a.get("datetime"):
            self._time_attr = a["datetime"]

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._a is not None:
            self._a.text = re.sub(r"\s+", " ", self._a.text).strip()
            self.links.append(self._a)
            self._a = None
        elif tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_jsonld:
            self._in_jsonld = False
            self.jsonld.append("".join(self._jsonld_parts))

    def handle_data(self, data: str) -> None:
        if self._a is not None:
            self._a.text += data
        if self._in_title:
            self._title_parts.append(data)
        if self._in_jsonld:
            self._jsonld_parts.append(data)

    def close(self) -> None:
        super().close()
        for blob in self.jsonld:
            _apply_jsonld(self.meta, blob)
        if not self.meta.title and self._title_parts:
            self.meta.title = clean_text("".join(self._title_parts))
            self.meta.title_from_tag = True
        # A lone <time datetime> is a weak signal; only use it when nothing better exists.
        if not self.meta.published and self._time_attr:
            self.meta.published.append(self._time_attr)


def _apply_jsonld(meta: PageMeta, blob: str) -> None:
    try:
        data = json.loads(blob)
    except ValueError:
        return
    nodes = data if isinstance(data, list) else data.get("@graph", [data])
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if node.get("datePublished"):
            meta.published.append(str(node["datePublished"]))
        if node.get("dateModified"):
            meta.modified.append(str(node["dateModified"]))
        if not meta.title and node.get("headline"):
            meta.title = str(node["headline"])


def parse_html(content: str) -> _Parser:
    parser = _Parser()
    parser.feed(content)
    parser.close()
    return parser


def extract_links(
    content: str, page_url: str, link_pattern: str, exclude_pattern: str | None = None
) -> list[_Link]:
    include = re.compile(link_pattern)
    exclude = re.compile(exclude_pattern) if exclude_pattern else None
    seen: set[str] = set()
    out = []
    for link in parse_html(content).links:
        absolute = urljoin(page_url, link.href)
        if not absolute.startswith(("http://", "https://")):
            continue
        if not include.search(absolute) or (exclude and exclude.search(absolute)):
            continue
        key = canonicalize_url(absolute)
        if key in seen:
            continue
        seen.add(key)
        out.append(_Link(absolute, link.text))
        if len(out) >= MAX_LINKS:
            break
    return out


def item_from_page(link: _Link, content: str | None, now: datetime) -> NormalizedItem:
    meta = parse_html(content).meta if content else PageMeta()
    published, status = resolve_published(meta.published, now)
    modified, _ = resolve_published(meta.modified, now)
    text = link.text if link.text and link.text.lower() not in GENERIC_LINK_TEXT else None
    title = strip_site_suffix(meta.title, meta.site_name, link.href)
    if title and not _matches_slug(title, link.href):
        # A title that shares little with the article's own URL slug is usually the
        # site template's default ("Company Blog: News & Tips"), even when it sits in
        # og:title. The slug is the more honest headline then.
        title = None
    return NormalizedItem(
        external_id=canonicalize_url(link.href),
        title=title or text or title_from_slug(link.href),
        url=link.href,
        author=meta.author,
        publisher=meta.site_name,
        summary=meta.description,
        published_at=published,
        updated_at_source=modified if modified and published and modified > published else None,
        date_status=status,
        raw={"link_text": link.text[:300]},
    )


_SUFFIX_SEPARATORS = (" | ", " - ", " \u2013 ", " \u2014 ", " :: ")


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def strip_site_suffix(
    title: str | None, site_name: str | None, url: str | None = None
) -> str | None:
    """'An Important Update | Flock Safety' -> 'An Important Update'.

    The suffix is recognized from og:site_name, or failing that from the page's
    domain ("Flock Safety" ~ flocksafety.com).
    """
    if not title:
        return title
    host = (urlsplit(url).hostname or "") if url else ""
    labels = [
        label
        for label in host.split(".")
        if label not in ("www", "com", "org", "net", "gov", "co", "io", "us")
    ]
    for sep in _SUFFIX_SEPARATORS:
        head, found, tail = title.rpartition(sep)
        if not found or not head.strip():
            continue
        squashed = _squash(tail)
        if site_name and squashed == _squash(site_name):
            return head.strip()
        if squashed and any(squashed == label or squashed in label for label in labels):
            return head.strip()
    return title


def title_from_slug(url: str) -> str | None:
    """Last resort: '/blog/flock-launches-new-drone' -> 'Flock launches new drone'."""
    path = urlsplit(url).path.rstrip("/")
    slug = path.rsplit("/", 1)[-1]
    slug = re.sub(r"\.(aspx?|html?|php)$", "", slug)
    words = re.sub(r"[-_]+", " ", slug).strip()
    if len(words) < 8 or not re.search(r"[a-zA-Z]", words):
        return None
    return words[:1].upper() + words[1:]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 3}


def _matches_slug(title: str, url: str) -> bool:
    slug = title_from_slug(url)
    if not slug:
        return True  # nothing to compare against; keep the title
    slug_words = _words(slug)
    if not slug_words:
        return True
    return len(slug_words & _words(title)) / len(slug_words) >= 0.5


def fix_generic_titles(
    items: list[NormalizedItem], links: dict[str, _Link], listing_title: str | None
) -> None:
    """Replace site-wide titles (a page template's default <title>) with better ones.

    A title is treated as generic if it equals the listing page's own title or is
    shared by two or more different articles in the same run.
    """
    counts: dict[str, int] = {}
    for item in items:
        if item.title:
            counts[item.title] = counts.get(item.title, 0) + 1
    generic = {t for t, n in counts.items() if n > 1}
    if listing_title:
        generic.add(listing_title)
    for item in items:
        if item.title and item.title not in generic:
            continue
        link = links.get(item.external_id)
        text = link.text if link and link.text.lower() not in GENERIC_LINK_TEXT else None
        item.title = text or (title_from_slug(item.url) if item.url else None)
        item.raw["title_fallback"] = True


def _known(conn: psycopg.Connection | None, ids: list[str]) -> set[str]:
    if not ids or conn is None:
        return set()
    rows = conn.execute(
        "SELECT external_id FROM source_items WHERE source_type = 'webpage' "
        "AND external_id = ANY(%s)",
        (ids,),
    ).fetchall()
    return {r["external_id"] for r in rows}


def _collect(
    conn: psycopg.Connection,
    source: dict[str, Any],
    cursor: dict[str, Any],
    now: datetime,
    settings: Settings,
) -> list[NormalizedItem]:
    config = source.get("config") or {}
    if not source.get("url") or not config.get("link_pattern"):
        raise AdapterError("webpage source needs url and config.link_pattern")
    res = conditional_get(source["url"], cursor)
    if res is None:
        return []
    links = extract_links(res.text, res.url, config["link_pattern"], config.get("exclude_pattern"))
    known = _known(conn, [canonicalize_url(link.href) for link in links])
    fresh = [link for link in links if canonicalize_url(link.href) not in known]
    cap = int(config.get("max_detail_fetches", 5))
    if len(fresh) > cap:
        # More new links than we fetch per run: drop validators so the next run
        # re-reads the listing even if it has not changed.
        cursor["http"] = {}
    items = []
    for link in fresh[:cap]:
        try:
            page = base.HTTP.get(link.href)
            check_status(page, link.href)
        except (AdapterError, UnsafeURLError, ResponseTooLargeError, httpx.HTTPError) as exc:
            # One bad article page must not block the rest; it is retried next run.
            log.info("webpage.detail_failed", extra={"url": link.href, "error": str(exc)})
            continue
        items.append(item_from_page(link, page.text, now))
    listing_title = parse_html(res.text).meta.title
    fix_generic_titles(items, {canonicalize_url(link.href): link for link in fresh}, listing_title)
    return items


def webpage_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    return run_collector(conn, source, settings, _collect)

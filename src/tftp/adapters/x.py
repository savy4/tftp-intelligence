"""Official X API v2: account timelines and narrow recent-search queries.

Cost and safety rules (see CLAUDE.md):
- No `expansions` (billable since 22 Nov 2026); only the post fields we need.
- Every request reserves budget first and is finalized with the posts returned.
- IDs are strings. Each page is persisted, and the cursor saved, before the next
  page is requested, so a crash resumes without skipping or re-buying posts.
- First run of a timeline fetches one small page (bootstrap), never a history dump.
- Links use x.com/i/web/status/<id>, which survives username changes.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import psycopg

from tftp import budget
from tftp.adapters import base
from tftp.adapters.base import AdapterError
from tftp.config import Settings
from tftp.dates import resolve_published
from tftp.dispatch import AdapterResult, AdapterSkippedError
from tftp.items import NormalizedItem
from tftp.store import persist_items

log = logging.getLogger(__name__)

API = "https://api.x.com/2"
TWEET_FIELDS = "created_at,author_id,conversation_id,referenced_tweets,lang,note_tweet"


class XRateLimitedError(AdapterError):
    pass


def _headers(settings: Settings) -> dict[str, str]:
    if not settings.x_api_bearer_token:
        raise AdapterError("X_API_BEARER_TOKEN is not set")
    return {"Authorization": f"Bearer {settings.x_api_bearer_token.get_secret_value()}"}


def _get(url: str, settings: Settings) -> dict[str, Any]:
    res = base.HTTP.get(url, headers=_headers(settings))
    if res.status_code == 429:
        reset = res.headers.get("x-rate-limit-reset")
        raise XRateLimitedError(f"X rate limit hit; resets at epoch {reset}")
    if res.status_code in (401, 403):
        raise AdapterError(f"X API refused the request (HTTP {res.status_code})")
    base.check_status(res, url.split("?", 1)[0])
    try:
        data = json.loads(res.content)
    except ValueError as exc:
        raise AdapterError(f"invalid JSON from X: {exc}") from exc
    if "data" not in data and data.get("errors") and not data.get("meta"):
        raise AdapterError(f"X API error: {data['errors'][0].get('detail', 'unknown')}")
    return data


def post_to_item(post: dict[str, Any], now: datetime, handle: str | None) -> NormalizedItem:
    published, status = resolve_published([post.get("created_at")], now)
    # Long posts carry their full text in note_tweet; `text` is cut at ~280 chars.
    text = (post.get("note_tweet") or {}).get("text") or post.get("text") or ""
    refs = [r.get("type") for r in post.get("referenced_tweets") or []]
    return NormalizedItem(
        external_id=str(post["id"]),
        title=(text[:140] + "…") if len(text) > 140 else text,
        url=f"https://x.com/i/web/status/{post['id']}",
        author=f"@{handle}" if handle else str(post.get("author_id") or ""),
        publisher="X",
        summary=text,
        published_at=published,
        date_status=status,
        language=post.get("lang"),
        raw={
            "author_id": post.get("author_id"),
            "conversation_id": post.get("conversation_id"),
            "referenced": refs,
        },
    )


def _keep(post: dict[str, Any], settings: Settings) -> bool:
    refs = {r.get("type") for r in post.get("referenced_tweets") or []}
    if "retweeted" in refs and not settings.x_include_reposts:
        return False
    if "quoted" in refs and not settings.x_include_quotes:
        return False
    return not ("replied_to" in refs and not settings.x_include_replies)


def _save_cursor(conn: psycopg.Connection, source_id: int, cursor: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE sources SET cursor = %s::jsonb, updated_at = now() WHERE id = %s",
        (json.dumps(cursor), source_id),
    )
    conn.commit()


def _paged_fetch(
    conn: psycopg.Connection,
    source: dict[str, Any],
    settings: Settings,
    endpoint: str,
    build_url: Any,
    page_size: int,
    max_pages: int,
    post_budget_left: int | None = None,
) -> AdapterResult:
    """Shared since_id + pagination loop for timelines and searches."""
    now = base.utcnow()
    price = settings.x_price_post_read
    if price is None:
        raise AdapterError("X_PRICE_POST_READ is not set")
    cursor = dict(source.get("cursor") or {})
    pending = cursor.get("pending") or {}
    bootstrap = not cursor.get("since_id") and not pending
    result = AdapterResult(cursor=cursor)
    handle = source.get("handle")
    token = pending.get("next_token")
    newest = pending.get("newest_id")
    pages = 1 if bootstrap else max_pages
    for _ in range(pages):
        size = page_size
        if bootstrap:
            size = settings.x_timeline_bootstrap_max_posts
        if post_budget_left is not None:
            size = min(size, post_budget_left)
            if size < (10 if endpoint == "search_recent" else 5):
                break
        url = build_url(cursor.get("since_id"), token, max(size, 5))
        usage = budget.reserve(conn, settings, "x", endpoint, price * size, source["id"])
        try:
            data = _get(url, settings)
        except Exception:
            budget.release(conn, usage, "request failed")
            raise
        posts = data.get("data") or []
        budget.finalize(conn, usage, price * len(posts), len(posts))
        result.estimated_cost_usd += float(price * len(posts))
        meta = data.get("meta") or {}
        newest = newest or meta.get("newest_id")
        items = [post_to_item(p, now, handle) for p in posts if _keep(p, settings)]
        stored = persist_items(
            conn,
            source,
            items,
            now,
            bootstrap=bootstrap,
            backlog_cutoff=now - timedelta(hours=settings.standard_window_hours),
        )
        conn.commit()
        result.items_seen += len(posts)
        result.items_new += stored.new
        result.items_duplicate += stored.duplicate
        result.items_rejected += stored.backlog + (len(posts) - len(items))
        if post_budget_left is not None:
            post_budget_left -= len(posts)
        token = meta.get("next_token")
        if token and not bootstrap:
            cursor["pending"] = {"newest_id": newest, "next_token": token}
            _save_cursor(conn, source["id"], cursor)
            continue
        break
    if token and not bootstrap:
        result.partial = True  # more pages; continue from cursor["pending"] next run
    else:
        cursor.pop("pending", None)
        if newest:
            cursor["since_id"] = str(newest)
    result.cursor = cursor
    return result


def timeline_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    if not settings.x_api_enabled:
        raise AdapterSkippedError("X_API_ENABLED is false")
    user_id = source.get("external_id")
    if not user_id:
        raise AdapterError(f"{source['key']} has no stable user ID; run `tftp x resolve-ids`")
    exclude = [
        e
        for e, keep in (
            ("retweets", settings.x_include_reposts),
            ("replies", settings.x_include_replies),
        )
        if not keep
    ]

    def build(since_id: str | None, token: str | None, size: int) -> str:
        params: dict[str, str] = {
            "max_results": str(min(max(size, 5), 100)),
            "tweet.fields": TWEET_FIELDS,
        }
        if exclude:
            params["exclude"] = ",".join(exclude)
        if since_id:
            params["since_id"] = since_id
        if token:
            params["pagination_token"] = token
        return f"{API}/users/{user_id}/tweets?{urlencode(params)}"

    return _paged_fetch(
        conn,
        source,
        settings,
        "users_tweets",
        build,
        settings.x_timeline_page_size,
        settings.x_timeline_max_pages_per_run,
    )


def search_adapter(
    conn: psycopg.Connection, source: dict[str, Any], settings: Settings
) -> AdapterResult:
    if not (settings.x_api_enabled and settings.x_keyword_search_enabled):
        raise AdapterSkippedError("X keyword search is disabled")
    query = source.get("query")
    if not query or len(query) > 512:
        raise AdapterError("X search query missing or longer than 512 characters")
    config = source.get("config") or {}
    cap = min(int(config.get("daily_post_cap", 30)), settings.x_search_daily_post_cap)
    cursor = dict(source.get("cursor") or {})
    today = base.utcnow().date().isoformat()
    daily = cursor.get("daily") or {}
    used = daily.get("posts", 0) if daily.get("date") == today else 0
    if cap - used < 10:  # recent search returns at least 10 posts per request
        raise AdapterSkippedError(f"daily post cap {cap} reached for {source['key']}")

    def build(since_id: str | None, token: str | None, size: int) -> str:
        params = {
            "query": query,
            "max_results": str(min(max(size, 10), 100)),
            "tweet.fields": TWEET_FIELDS,
        }
        if since_id:
            params["since_id"] = since_id
        if token:
            params["next_token"] = token
        return f"{API}/tweets/search/recent?{urlencode(params)}"

    source = {**source, "cursor": cursor}
    result = _paged_fetch(
        conn,
        source,
        settings,
        "search_recent",
        build,
        int(config.get("max_results", settings.x_search_max_results)),
        max_pages=2,
        post_budget_left=cap - used,
    )
    assert result.cursor is not None
    result.cursor["daily"] = {"date": today, "posts": used + result.items_seen}
    return result


def resolve_user_ids(
    conn: psycopg.Connection, settings: Settings, handles: list[str]
) -> dict[str, dict[str, Any]]:
    """One batched lookup (up to 100 handles per request). Returns handle -> result."""
    if not settings.x_api_enabled:
        raise AdapterSkippedError("X_API_ENABLED is false")
    price = settings.x_price_user_read or Decimal("0")
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(handles), 100):
        batch = handles[i : i + 100]
        params = {"usernames": ",".join(batch), "user.fields": "protected"}
        url = f"{API}/users/by?{urlencode(params)}"
        usage = budget.reserve(conn, settings, "x", "users_by", price * len(batch))
        try:
            data = _get(url, settings)
        except Exception:
            budget.release(conn, usage, "request failed")
            raise
        found = data.get("data") or []
        budget.finalize(conn, usage, price * len(found), len(found))
        for user in found:
            out[user["username"].lower()] = {
                "id": str(user["id"]),
                "username": user["username"],
                "name": str(user.get("name") or "").strip(),  # default field, no extra cost
                "protected": bool(user.get("protected")),
            }
        for err in data.get("errors") or []:
            value = str(err.get("value") or "").lower()
            if value:
                out.setdefault(value, {"error": err.get("detail") or err.get("title")})
    return out

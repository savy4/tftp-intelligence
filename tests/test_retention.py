import json
from datetime import timedelta

from tests.helpers import NOW
from tests.test_alerts import make_event
from tftp.retention import purge_x_content

QUOTES = {"headline": "h", "supporting_quotes": [{"evidence_id": "E1", "quote": "post text"}]}


def _x_event(conn, title="Flock cameras going up on Main St", days_old=11):
    eid = make_event(
        conn,
        source_type="x_account",
        title=title,
        excerpt=title,
        author="@watchdog",
        url=f"https://x.com/i/web/status/{days_old}",
        output=QUOTES,
    )
    conn.execute(
        "UPDATE source_items SET discovered_at = %s, raw = %s WHERE source_type = 'x_account' "
        "AND canonical_url = %s",
        (
            NOW - timedelta(days=days_old),
            json.dumps({"author_id": "1"}),
            f"https://x.com/i/web/status/{days_old}",
        ),
    )
    conn.commit()
    return eid


def test_purges_old_x_text_everywhere(conn):
    old = _x_event(conn, days_old=11)
    assert purge_x_content(conn, NOW, 10) == 1
    item = conn.execute(
        "SELECT title, excerpt, normalized_title, raw, canonical_url, author FROM source_items"
    ).fetchone()
    assert item["title"] is None and item["excerpt"] is None and item["raw"] == {}
    assert item["canonical_url"].startswith("https://x.com/") and item["author"] == "@watchdog"
    ev = conn.execute("SELECT title, excerpt, url FROM evidence").fetchone()
    assert ev["title"] is None and ev["excerpt"] is None and ev["url"]
    event = conn.execute("SELECT title FROM events WHERE id = %s", (old,)).fetchone()
    assert event["title"] == "X post by @watchdog (text purged)"
    out = conn.execute("SELECT output FROM assessments").fetchone()["output"]
    assert "supporting_quotes" not in out and out["headline"] == "h"
    assert purge_x_content(conn, NOW, 10) == 0  # idempotent


def test_keeps_recent_x_and_other_sources(conn):
    _x_event(conn, days_old=3)
    make_event(conn, source_type="rss", url="https://example.gov/old")
    conn.execute(
        "UPDATE source_items SET discovered_at = %s WHERE source_type = 'rss'",
        (NOW - timedelta(days=60),),
    )
    conn.commit()
    assert purge_x_content(conn, NOW, 10) == 0
    titles = [r["title"] for r in conn.execute("SELECT title FROM source_items ORDER BY id")]
    assert all(titles)


def test_purge_strips_quoted_post_from_stored_alerts(conn):
    eid = _x_event(conn, days_old=11)
    conn.execute(
        "INSERT INTO alerts (event_id, event_version, classification, rendered_text, status) "
        "VALUES (%s, 1, 'standard', %s, 'sent')",
        (eid, "<b>STANDARD</b>\n<blockquote>post words</blockquote>\nSource: link"),
    )
    conn.commit()
    purge_x_content(conn, NOW, 10)
    text = conn.execute("SELECT rendered_text FROM alerts").fetchone()["rendered_text"]
    assert "post words" not in text and "Source: link" in text

"""Purge stored X post text after X_RETENTION_DAYS (default 10).

X's developer terms ask that stored X content be kept current and removed on request.
Rather than track edits and deletions, we keep post text only briefly. After the
retention window the post's text is removed everywhere we copied it; the post ID,
link, author handle, dates, scores and sent alerts stay.

What is cleared for X items older than the window:
- source_items: title, normalized_title, excerpt, raw
- evidence rows citing them: title, excerpt
- events whose title was taken from the post: replaced with "X post by <author>"
- assessments of events with X evidence: supporting_quotes removed from the output
- stored alert text for those events: quoted post text (<blockquote>) removed
"""

from __future__ import annotations

from datetime import datetime, timedelta

import psycopg

X_SOURCE_TYPES = ["x_account", "x_search"]
PURGED_EVENT_TITLE = "X post by {author} (text purged)"


def purge_x_content(conn: psycopg.Connection, now: datetime, days: int) -> int:
    """Clear X post text discovered more than `days` ago. Returns items purged."""
    cutoff = now - timedelta(days=days)
    items = conn.execute(
        """
        SELECT id, title, author FROM source_items
        WHERE source_type = ANY(%s) AND discovered_at < %s
          AND (title IS NOT NULL OR excerpt IS NOT NULL OR normalized_title IS NOT NULL
               OR raw <> '{}'::jsonb)
        """,
        (X_SOURCE_TYPES, cutoff),
    ).fetchall()
    if not items:
        return 0
    ids = [r["id"] for r in items]
    for r in items:
        if r["title"]:
            conn.execute(
                """
                UPDATE events SET title = %s
                WHERE title = left(%s, 300)
                  AND id IN (SELECT event_id FROM event_items WHERE item_id = %s
                             UNION SELECT event_id FROM evidence WHERE item_id = %s)
                """,
                (
                    PURGED_EVENT_TITLE.format(author=r["author"] or "unknown"),
                    r["title"],
                    r["id"],
                    r["id"],
                ),
            )
    conn.execute(
        """
        UPDATE assessments SET output = output - 'supporting_quotes'
        WHERE output ? 'supporting_quotes'
          AND event_id IN (SELECT event_id FROM evidence WHERE item_id = ANY(%s))
        """,
        (ids,),
    )
    conn.execute(
        r"""
        UPDATE alerts
        SET rendered_text =
            regexp_replace(rendered_text, '<blockquote>.*?</blockquote>\n?', '', 'g')
        WHERE rendered_text LIKE '%%<blockquote>%%'
          AND event_id IN (SELECT event_id FROM evidence WHERE item_id = ANY(%s))
        """,
        (ids,),
    )
    conn.execute("UPDATE evidence SET title = NULL, excerpt = NULL WHERE item_id = ANY(%s)", (ids,))
    conn.execute(
        """
        UPDATE source_items
        SET title = NULL, normalized_title = NULL, excerpt = NULL, raw = '{}'::jsonb
        WHERE id = ANY(%s)
        """,
        (ids,),
    )
    conn.commit()
    return len(ids)

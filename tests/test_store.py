from datetime import UTC, datetime, timedelta

import pytest

from tftp.dates import DateStatus
from tftp.items import NormalizedItem
from tftp.store import persist_items

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
pytestmark = pytest.mark.db


def _source(conn, key="rss:a", source_type="rss"):
    return conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min) VALUES (%s, %s, %s, 15) "
        "RETURNING *",
        (key, source_type, key),
    ).fetchone()


def _item(
    ext="1",
    title="Palantir wins new ICE data contract worth millions",
    url="https://news.example/a",
    hours_ago=1,
    **kw,
):
    return NormalizedItem(
        external_id=ext,
        title=title,
        url=url,
        published_at=NOW - timedelta(hours=hours_ago),
        date_status=DateStatus.VERIFIED,
        **kw,
    )


def _count(conn, where="true"):
    return conn.execute(f"SELECT count(*) AS n FROM source_items WHERE {where}").fetchone()["n"]


def test_repeated_runs_create_no_duplicates(conn):
    src = _source(conn)
    items = [
        _item("1"),
        _item(
            "2", title="Another distinct headline about Flock cameras", url="https://news.example/b"
        ),
    ]
    first = persist_items(conn, src, items, NOW)
    second = persist_items(conn, src, items, NOW)
    assert (first.new, first.duplicate) == (2, 0)
    assert (second.new, second.duplicate) == (0, 2)
    assert _count(conn) == 2


def test_same_url_from_another_source_is_duplicate(conn):
    a = _source(conn, "rss:a")
    b = _source(conn, "webpage:b", "webpage")
    persist_items(
        conn, a, [_item("feed-guid-1", url="https://news.example/story?utm_source=rss")], NOW
    )
    res = persist_items(
        conn, b, [_item("https://news.example/story", url="https://www.news.example/story/")], NOW
    )
    assert res.duplicate == 1
    assert _count(conn) == 1


def test_syndicated_copy_marked_duplicate(conn):
    a = _source(conn, "rss:a")
    persist_items(conn, a, [_item("1", url="https://wire.example/x")], NOW)
    persist_items(conn, a, [_item("2", url="https://mirror.example/y", hours_ago=2)], NOW)
    assert _count(conn) == 2
    assert _count(conn, "status = 'duplicate'") == 1


def test_short_titles_not_matched(conn):
    a = _source(conn)
    persist_items(
        conn,
        a,
        [
            _item("1", title="Press release", url="https://a.example/1"),
            _item("2", title="Press release", url="https://a.example/2"),
        ],
        NOW,
    )
    assert _count(conn, "status = 'duplicate'") == 0


def test_bootstrap_screens_out_backlog_and_undated(conn):
    src = _source(conn)
    items = [
        _item("new", url="https://n.example/1", hours_ago=2),
        _item(
            "old",
            title="An old story from three weeks ago about ALPR",
            url="https://n.example/2",
            hours_ago=500,
        ),
        NormalizedItem(
            external_id="undated",
            title="Undated item with a long enough title",
            url="https://n.example/3",
        ),
    ]
    res = persist_items(
        conn, src, items, NOW, bootstrap=True, backlog_cutoff=NOW - timedelta(hours=24)
    )
    assert res.backlog == 2
    rows = conn.execute("SELECT external_id, status FROM source_items").fetchall()
    statuses = {r["external_id"]: r["status"] for r in rows}
    assert statuses == {"new": "new", "old": "screened_out", "undated": "screened_out"}


def test_material_update_recorded_once(conn):
    src = _source(conn)
    persist_items(conn, src, [_item("1", summary="Proposed contract")], NOW)
    updated = _item(
        "1", summary="Contract approved by council", updated_at_source=NOW - timedelta(minutes=5)
    )
    res = persist_items(conn, src, [updated], NOW)
    assert res.updated == 1
    assert persist_items(conn, src, [updated], NOW).updated == 0
    row = conn.execute("SELECT excerpt FROM source_items").fetchone()
    assert row["excerpt"] == "Contract approved by council"


def test_excerpt_is_truncated(conn):
    src = _source(conn)
    persist_items(conn, src, [_item("1", summary="x " * 2000)], NOW)
    assert len(conn.execute("SELECT excerpt FROM source_items").fetchone()["excerpt"]) <= 501

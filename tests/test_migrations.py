import psycopg
import pytest
from psycopg.rows import dict_row

from tftp import migrate

EXPECTED_TABLES = {
    "sources",
    "source_runs",
    "source_items",
    "events",
    "event_items",
    "evidence",
    "assessments",
    "alerts",
    "alert_feedback",
    "feedback_sessions",
    "atlas_entries",
    "deliveries",
    "provider_usage",
    "app_settings",
    "topic_overrides",
    "dashboard_users",
    "dashboard_audit",
    "settings_overrides",
    "settings_history",
    "schema_migrations",
}


@pytest.mark.db
def test_migrate_creates_schema_and_is_idempotent(db_url):
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        first = migrate.migrate(conn)
        assert first == [m.name for m in migrate.load_migrations()]
        assert first[0] == "001_initial.sql"
        assert migrate.migrate(conn) == []
        assert migrate.pending(conn) == []
        tables = {
            r["table_name"]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchall()
        }
    assert tables == EXPECTED_TABLES


@pytest.mark.db
def test_edited_migration_is_detected(db_url, tmp_path):
    (tmp_path / "001_a.sql").write_text("CREATE TABLE a (id int);")
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        migrate.migrate(conn, tmp_path)
        (tmp_path / "001_a.sql").write_text("CREATE TABLE a (id bigint);")
        with pytest.raises(migrate.MigrationError, match="edited"):
            migrate.migrate(conn, tmp_path)


@pytest.mark.db
def test_failed_migration_rolls_back(db_url, tmp_path):
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE ok (id int);")
    (tmp_path / "002_bad.sql").write_text("CREATE TABLE half (id int); SELECT nope_fn();")
    with psycopg.connect(db_url, row_factory=dict_row) as conn:
        with pytest.raises(psycopg.Error):
            migrate.migrate(conn, tmp_path)
        conn.rollback()
        assert migrate.pending(conn, tmp_path) == ["002_bad.sql"]
        exists = conn.execute("SELECT to_regclass('public.half') AS t").fetchone()["t"]
        assert exists is None


def test_bad_filename_rejected(tmp_path):
    (tmp_path / "init.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="filename"):
        migrate.load_migrations(tmp_path)


@pytest.mark.db
def test_ids_stored_as_text_and_items_deduplicated(conn):
    conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min) "
        "VALUES ('x:a', 'x_account', 'a', 15)"
    )
    big_id = "1866012345678901234"  # > 2^53, would lose precision as a float
    sql = (
        "INSERT INTO source_items (source_id, source_type, external_id) "
        "SELECT id, 'x_account', %s FROM sources WHERE key='x:a' "
        "ON CONFLICT (source_type, external_id) DO NOTHING"
    )
    conn.execute(sql, (big_id,))
    conn.execute(sql, (big_id,))
    rows = conn.execute("SELECT external_id FROM source_items").fetchall()
    assert [r["external_id"] for r in rows] == [big_id]


@pytest.mark.db
def test_one_alert_per_event_version(conn):
    conn.execute("INSERT INTO events (public_id, title) VALUES ('E1', 't')")
    ins = (
        "INSERT INTO alerts (event_id, event_version, classification, rendered_text) "
        "SELECT id, %s, 'standard', 'x' FROM events WHERE public_id='E1'"
    )
    conn.execute(ins, (1,))
    conn.execute(ins, (2,))  # material follow-up allowed
    with pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute(ins, (1,))


@pytest.mark.db
def test_every_public_table_has_row_level_security(conn):
    """Supabase serves schema public over its Data API; RLS with no policies shuts it."""
    rows = conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity"
    ).fetchall()
    assert [r["relname"] for r in rows] == []


@pytest.mark.db
def test_lockdown_revokes_supabase_api_roles(conn):
    for role in ("anon", "authenticated"):
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
        if not exists:
            try:
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
            except psycopg.errors.InsufficientPrivilege:
                pytest.skip("test database user cannot create the Supabase API roles")
        conn.execute(f"GRANT SELECT, INSERT ON sources, dashboard_users TO {role}")
    sql = next(m.sql for m in migrate.load_migrations() if m.version == 13)
    conn.execute(sql)
    grants = conn.execute(
        "SELECT grantee, table_name FROM information_schema.role_table_grants "
        "WHERE table_schema = 'public' AND grantee IN ('anon', 'authenticated')"
    ).fetchall()
    assert grants == []
    # The owner (our app's login) still reads and writes normally.
    conn.execute(
        "INSERT INTO sources (key, source_type, name, interval_min) "
        "VALUES ('rss:t', 'rss', 't', 15)"
    )
    assert conn.execute("SELECT count(*) AS n FROM sources").fetchone()["n"] == 1

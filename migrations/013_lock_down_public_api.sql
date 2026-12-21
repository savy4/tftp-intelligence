-- 013: close the Supabase Data API (PostgREST) route into our tables.
-- Supabase exposes every table in schema public over HTTPS to its built-in `anon` and
-- `authenticated` roles, using the project's public anon key. We never use that API: the
-- cron and the dashboard connect as the table owner over Postgres, and owners bypass RLS.
-- So: switch Row-Level Security on for every table (no policies = API callers see nothing)
-- and revoke the API roles' grants. Plain Postgres has no such roles; that part is skipped.
-- Any table added later must also `ENABLE ROW LEVEL SECURITY` (tests/test_migrations.py checks).
DO $$
DECLARE
    t record;
    api_role text;
BEGIN
    FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.tablename);
    END LOOP;

    FOREACH api_role IN ARRAY ARRAY['anon', 'authenticated'] LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = api_role) THEN
            EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', api_role);
            EXECUTE format('REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM %I', api_role);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I', api_role);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I',
                api_role);
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM %I',
                api_role);
        END IF;
    END LOOP;
END
$$;

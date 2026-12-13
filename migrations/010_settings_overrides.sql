-- 010: settings that staff change from the dashboard. The cron loads its environment
-- (Railway variables) first, then applies these on top. Secrets never live here.
CREATE TABLE settings_overrides (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_by  text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Every change, for the change log and undo. new_value NULL = override removed
-- (back to the Railway/default value); old_value NULL = there was no override.
CREATE TABLE settings_history (
    id          bigserial PRIMARY KEY,
    key         text NOT NULL,
    old_value   jsonb,
    new_value   jsonb,
    changed_by  text NOT NULL,
    changed_at  timestamptz NOT NULL DEFAULT now(),
    note        text
);
CREATE INDEX settings_history_changed_idx ON settings_history (changed_at DESC);

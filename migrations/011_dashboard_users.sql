-- 011: staff dashboard sign-in (Log In with Telegram). Matt adds people by Telegram
-- username; their numeric Telegram user ID is bound on first sign-in and used after that.
CREATE TABLE dashboard_users (
    id                  bigserial PRIMARY KEY,
    telegram_user_id    text UNIQUE,
    telegram_username   text,                -- without @, as typed when added
    display_name        text,
    role                text NOT NULL CHECK (role IN ('admin', 'editor')),
    active              boolean NOT NULL DEFAULT true,
    added_by            text NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    last_login_at       timestamptz,
    CHECK (telegram_user_id IS NOT NULL OR telegram_username IS NOT NULL)
);
CREATE UNIQUE INDEX dashboard_users_pending_username_uq
    ON dashboard_users (lower(telegram_username)) WHERE telegram_user_id IS NULL;

-- Sign-ins, refused sign-ins and changes to people (settings changes are in settings_history).
CREATE TABLE dashboard_audit (
    id          bigserial PRIMARY KEY,
    actor       text NOT NULL,
    action      text NOT NULL,
    detail      jsonb NOT NULL DEFAULT '{}',
    at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX dashboard_audit_at_idx ON dashboard_audit (at DESC);

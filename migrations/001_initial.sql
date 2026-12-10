-- 001_initial: core schema for the pilot.
-- All timestamps are timestamptz (stored in UTC). External IDs are text.

CREATE TABLE sources (
    id              bigserial PRIMARY KEY,
    key             text NOT NULL UNIQUE,            -- stable registry key, e.g. "x:EFF", "rss:flock_newsroom"
    source_type     text NOT NULL CHECK (source_type IN (
                        'x_account', 'x_search', 'rss', 'webpage', 'sec_edgar',
                        'federal_register_api', 'usaspending_api', 'sam_gov_api',
                        'congress_gov_api', 'legistar_api', 'other')),
    name            text NOT NULL,
    url             text,
    handle          text,
    query           text,
    external_id     text,                            -- e.g. X user ID, resolved once
    group_name      text,
    note            text,
    topics          text[] NOT NULL DEFAULT '{}',
    entities        text[] NOT NULL DEFAULT '{}',
    priority        smallint NOT NULL DEFAULT 50 CHECK (priority BETWEEN 0 AND 100),
    provenance      text NOT NULL DEFAULT 'unknown' CHECK (provenance IN (
                        'primary', 'official', 'original_reporting', 'secondary',
                        'commentary', 'unknown')),
    config          jsonb NOT NULL DEFAULT '{}',     -- adapter-specific settings
    enabled         boolean NOT NULL DEFAULT false,
    in_registry     boolean NOT NULL DEFAULT true,   -- false once removed from YAML (kept for history)
    interval_min    integer NOT NULL CHECK (interval_min >= 5),
    cursor          jsonb NOT NULL DEFAULT '{}',     -- e.g. {"since_id": "...", "pending": {...}}
    last_attempt_at timestamptz,
    last_success_at timestamptz,
    next_due_at     timestamptz NOT NULL DEFAULT now(),
    failure_count   integer NOT NULL DEFAULT 0,
    last_error      text,
    lease_owner     text,
    lease_expires_at timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX sources_due_idx ON sources (next_due_at) WHERE enabled AND in_registry;

CREATE TABLE source_runs (
    id              bigserial PRIMARY KEY,
    source_id       bigint NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    run_owner       text NOT NULL,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz,
    status          text NOT NULL DEFAULT 'running' CHECK (status IN (
                        'running', 'success', 'partial', 'failed', 'skipped')),
    items_seen      integer NOT NULL DEFAULT 0,
    items_new       integer NOT NULL DEFAULT 0,
    items_duplicate integer NOT NULL DEFAULT 0,
    items_rejected  integer NOT NULL DEFAULT 0,
    estimated_cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
    error           text
);
CREATE INDEX source_runs_source_idx ON source_runs (source_id, started_at DESC);

CREATE TABLE source_items (
    id                  bigserial PRIMARY KEY,
    source_id           bigint NOT NULL REFERENCES sources(id),
    source_type         text NOT NULL,
    external_id         text NOT NULL,               -- X post ID, feed GUID, document number...
    canonical_url       text,
    url_hash            text,                        -- sha256 of canonical_url
    content_hash        text,
    title               text,
    normalized_title    text,
    author              text,
    publisher           text,
    excerpt             text,                        -- short excerpt only; no full articles
    language            text,
    published_at        timestamptz,                 -- original publication
    updated_at_source   timestamptz,                 -- material update
    event_at            timestamptz,                 -- when the underlying event happened
    discovered_at       timestamptz NOT NULL DEFAULT now(),
    retrieved_at        timestamptz NOT NULL DEFAULT now(),
    date_status         text NOT NULL DEFAULT 'unknown' CHECK (date_status IN (
                            'verified', 'approximate', 'conflicting', 'unknown')),
    status              text NOT NULL DEFAULT 'new' CHECK (status IN (
                            'new', 'screened_out', 'candidate', 'assessed', 'duplicate', 'error')),
    reject_reason       text,
    is_deleted_at_source boolean NOT NULL DEFAULT false,
    raw                 jsonb NOT NULL DEFAULT '{}',
    UNIQUE (source_type, external_id)
);
CREATE UNIQUE INDEX source_items_url_hash_uq ON source_items (url_hash) WHERE url_hash IS NOT NULL;
CREATE INDEX source_items_status_idx ON source_items (status, discovered_at);
CREATE INDEX source_items_published_idx ON source_items (published_at DESC);

CREATE TABLE events (
    id              bigserial PRIMARY KEY,
    public_id       text NOT NULL UNIQUE,            -- short ID shown in alerts
    title           text NOT NULL,
    entities        text[] NOT NULL DEFAULT '{}',
    jurisdiction    text,
    action          text,
    status          text NOT NULL DEFAULT 'other' CHECK (status IN (
                        'proposed', 'solicited', 'awarded', 'modified', 'spent',
                        'announced', 'filed', 'ruled', 'other')),
    dedupe_keys     text[] NOT NULL DEFAULT '{}',    -- contract numbers, canonical URLs...
    event_at        timestamptz,
    first_seen_at   timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz NOT NULL DEFAULT now(),
    version         integer NOT NULL DEFAULT 1       -- bumped on material change
);
CREATE INDEX events_dedupe_keys_idx ON events USING gin (dedupe_keys);
CREATE INDEX events_last_seen_idx ON events (last_seen_at DESC);

CREATE TABLE event_items (
    event_id        bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    item_id         bigint NOT NULL REFERENCES source_items(id) ON DELETE CASCADE,
    relation        text NOT NULL DEFAULT 'supports',
    added_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (event_id, item_id)
);
CREATE INDEX event_items_item_idx ON event_items (item_id);

CREATE TABLE evidence (
    id              bigserial PRIMARY KEY,
    event_id        bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    item_id         bigint REFERENCES source_items(id),
    title           text,
    publisher       text,
    url             text NOT NULL,
    published_at    timestamptz,
    retrieved_at    timestamptz NOT NULL DEFAULT now(),
    excerpt         text,
    locator         text,                            -- page/section reference
    verification    text NOT NULL DEFAULT 'unverified' CHECK (verification IN (
                        'unverified', 'link_ok', 'supports', 'does_not_support',
                        'broken', 'contradicts')),
    claim_type      text NOT NULL DEFAULT 'unknown' CHECK (claim_type IN (
                        'verified_fact', 'official_statement', 'allegation',
                        'opinion', 'unknown'))
);
CREATE INDEX evidence_event_idx ON evidence (event_id);

CREATE TABLE assessments (
    id              bigserial PRIMARY KEY,
    event_id        bigint NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    event_version   integer NOT NULL,
    model           text,
    prompt_version  text NOT NULL,
    output          jsonb NOT NULL,                  -- validated structured output
    score_relevance     smallint NOT NULL CHECK (score_relevance BETWEEN 0 AND 25),
    score_freshness     smallint NOT NULL CHECK (score_freshness BETWEEN 0 AND 20),
    score_novelty       smallint NOT NULL CHECK (score_novelty BETWEEN 0 AND 20),
    score_evidence      smallint NOT NULL CHECK (score_evidence BETWEEN 0 AND 20),
    score_impact        smallint NOT NULL CHECK (score_impact BETWEEN 0 AND 10),
    score_opportunity   smallint NOT NULL CHECK (score_opportunity BETWEEN 0 AND 5),
    score_total     smallint NOT NULL CHECK (score_total BETWEEN 0 AND 100),  -- computed in code
    lane            text NOT NULL CHECK (lane IN (
                        'breaking', 'high_priority', 'standard', 'investigative',
                        'review', 'rejected')),
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX assessments_event_idx ON assessments (event_id, created_at DESC);

CREATE TABLE alerts (
    id              bigserial PRIMARY KEY,
    event_id        bigint NOT NULL REFERENCES events(id),
    event_version   integer NOT NULL,
    assessment_id   bigint REFERENCES assessments(id),
    classification  text NOT NULL,
    rendered_text   text NOT NULL,
    status          text NOT NULL DEFAULT 'pending' CHECK (status IN (
                        'pending', 'previewed', 'sending', 'sent', 'ambiguous',
                        'failed', 'cancelled')),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, event_version)                 -- one alert per event version
);
CREATE INDEX alerts_status_idx ON alerts (status, created_at);

CREATE TABLE deliveries (
    id              bigserial PRIMARY KEY,
    alert_id        bigint NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    channel         text NOT NULL CHECK (channel IN ('test', 'production', 'admin')),
    chat_id         text NOT NULL,
    attempt         integer NOT NULL DEFAULT 1,
    status          text NOT NULL CHECK (status IN ('sending', 'sent', 'failed', 'ambiguous')),
    telegram_message_id text,
    error           text,
    attempted_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (alert_id, channel, attempt)
);

CREATE TABLE provider_usage (
    id              bigserial PRIMARY KEY,
    provider        text NOT NULL,                   -- x, openai, ...
    endpoint        text NOT NULL,
    source_id       bigint REFERENCES sources(id),
    requests        integer NOT NULL DEFAULT 1,
    resources       integer NOT NULL DEFAULT 0,      -- posts/users/tokens returned
    estimated_cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
    status          text NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved', 'final', 'released')),
    detail          jsonb NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX provider_usage_provider_time_idx ON provider_usage (provider, created_at);

CREATE TABLE app_settings (
    key             text PRIMARY KEY,
    value           jsonb NOT NULL,
    updated_at      timestamptz NOT NULL DEFAULT now()
);
INSERT INTO app_settings (key, value) VALUES
    ('notifications_paused', 'false'),
    ('paid_search_paused', 'false');

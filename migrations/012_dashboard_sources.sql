-- 012: sources and topic keywords managed from the staff dashboard.
-- origin: 'yaml' rows come from config/sources.yaml; 'dashboard' rows were added by staff
-- and are never retired by the YAML sync.
-- overrides: fields staff changed ({"enabled": true, "config": {"terms": [...]}}). The
-- sync writes YAML values first and these on top, so a dashboard edit survives redeploys
-- while YAML changes to other fields still apply.
ALTER TABLE sources ADD COLUMN origin text NOT NULL DEFAULT 'yaml'
    CHECK (origin IN ('yaml', 'dashboard'));
ALTER TABLE sources ADD COLUMN overrides jsonb NOT NULL DEFAULT '{}';
-- Last live test from the dashboard: {"at", "ok", "items", "error", "by"}.
ALTER TABLE sources ADD COLUMN last_test jsonb;

-- Topic and company keyword groups edited on the dashboard, applied over topics.yaml.
-- An empty terms list switches a YAML group off.
CREATE TABLE topic_overrides (
    kind        text NOT NULL CHECK (kind IN ('entity', 'topic')),
    name        text NOT NULL,
    terms       text[] NOT NULL,
    weak        boolean NOT NULL DEFAULT false,
    updated_by  text NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, name)
);

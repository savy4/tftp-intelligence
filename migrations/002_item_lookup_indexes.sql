-- 002: lookups used by document deduplication.
CREATE INDEX source_items_normalized_title_idx ON source_items (normalized_title)
    WHERE normalized_title IS NOT NULL;
CREATE INDEX source_items_source_idx ON source_items (source_id, discovered_at DESC);

-- 004: let the processor claim one item at a time so paid AI calls can commit safely.
ALTER TABLE source_items DROP CONSTRAINT source_items_status_check;
ALTER TABLE source_items ADD CONSTRAINT source_items_status_check CHECK (status IN (
    'new', 'processing', 'screened_out', 'candidate', 'assessed', 'duplicate', 'error'));
ALTER TABLE source_items ADD COLUMN claimed_at timestamptz;
CREATE INDEX source_items_processing_idx ON source_items (claimed_at) WHERE status = 'processing';

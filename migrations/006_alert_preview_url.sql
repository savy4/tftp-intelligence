-- 006: optional link preview for an alert (long X posts are previewed, not quoted).
ALTER TABLE alerts ADD COLUMN preview_url text;

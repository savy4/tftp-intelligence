-- 005: alert outbox state for Telegram delivery (Milestone 4).
ALTER TABLE alerts ADD COLUMN lane text;
ALTER TABLE alerts ADD COLUMN score smallint;
ALTER TABLE alerts ADD COLUMN attempts integer NOT NULL DEFAULT 0;
ALTER TABLE alerts ADD COLUMN claimed_at timestamptz;
ALTER TABLE alerts ADD COLUMN sent_at timestamptz;
ALTER TABLE alerts ADD COLUMN last_error text;
ALTER TABLE alerts ADD COLUMN channel text;
ALTER TABLE alerts ADD COLUMN telegram_message_id text;
CREATE INDEX alerts_sending_idx ON alerts (claimed_at) WHERE status = 'sending';

-- 008: "Suggest a fix" button. Staff tap it, the bot's private chat opens, and what they
-- type there is stored as a suggestion on that alert.
ALTER TABLE alert_feedback DROP CONSTRAINT IF EXISTS alert_feedback_kind_check;
ALTER TABLE alert_feedback DROP CONSTRAINT IF EXISTS alert_feedback_check;
ALTER TABLE alert_feedback ADD CONSTRAINT alert_feedback_kind_check
    CHECK (kind IN ('vote', 'comment', 'suggestion'));
ALTER TABLE alert_feedback ADD CONSTRAINT alert_feedback_check
    CHECK ((kind = 'vote' AND verdict IS NOT NULL) OR (kind <> 'vote' AND comment IS NOT NULL));

-- Which alert each person is giving suggestions on in the bot's private chat.
CREATE TABLE feedback_sessions (
    telegram_user_id text PRIMARY KEY,
    alert_id         bigint NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    started_at       timestamptz NOT NULL DEFAULT now()
);

-- Re-send buttons on alerts already sent so they get the new layout (no "Old news").
UPDATE alerts SET feedback_markup_at = NULL
WHERE status = 'sent' AND telegram_message_id IS NOT NULL;

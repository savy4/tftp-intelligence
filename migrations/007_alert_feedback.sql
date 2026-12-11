-- 007: staff feedback on alerts (Telegram buttons and discussion-group comments).
CREATE TABLE alert_feedback (
    id                  bigserial PRIMARY KEY,
    alert_id            bigint NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    kind                text NOT NULL CHECK (kind IN ('vote', 'comment')),
    verdict             text CHECK (verdict IN ('good', 'not_useful', 'already_knew')),
    comment             text,
    telegram_user_id    text NOT NULL,
    telegram_user_name  text,
    telegram_chat_id    text,
    telegram_message_id text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'vote' AND verdict IS NOT NULL) OR (kind = 'comment' AND comment IS NOT NULL))
);
-- One current vote per person per alert; tapping another button changes it.
CREATE UNIQUE INDEX alert_feedback_vote_uq ON alert_feedback (alert_id, telegram_user_id)
    WHERE kind = 'vote';
CREATE INDEX alert_feedback_alert_idx ON alert_feedback (alert_id);
CREATE INDEX alert_feedback_comment_msg_idx ON alert_feedback (telegram_chat_id, telegram_message_id)
    WHERE kind = 'comment';

-- When the alert's message got feedback buttons, and the copy Telegram auto-forwards to
-- the linked discussion group (comments are replies in that copy's thread).
ALTER TABLE alerts ADD COLUMN feedback_markup_at timestamptz;
ALTER TABLE alerts ADD COLUMN discussion_message_id text;

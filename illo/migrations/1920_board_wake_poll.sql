SET LOCAL lock_timeout = '1s';

ALTER TABLE board_wakes DROP CONSTRAINT IF EXISTS board_wakes_target_kind_check;
ALTER TABLE board_wakes ADD CONSTRAINT board_wakes_target_kind_check
    CHECK (target_kind IN ('github_issue', 'webhook', 'poll')) NOT VALID;

CREATE INDEX IF NOT EXISTS board_wakes_poll_pending
    ON board_wakes (target_ref, due_at, id)
    WHERE target_kind = 'poll' AND finished_at IS NULL;

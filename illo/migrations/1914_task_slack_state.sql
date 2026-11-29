CREATE TABLE IF NOT EXISTS task_slack_state (
    task_id BIGINT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    pending_event_id BIGINT,
    sent_event_id BIGINT NOT NULL DEFAULT 0,
    root_text TEXT,
    dm_owner_key TEXT,
    card JSONB,
    channel_notified BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS task_slack_state_pending_idx
    ON task_slack_state (task_id)
    WHERE pending_event_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS task_slack_state_card_idx
    ON task_slack_state ((card->>'channel'), (card->>'ts'))
    WHERE card IS NOT NULL;

INSERT INTO task_slack_state (
    task_id, pending_event_id, sent_event_id, root_text, dm_owner_key, card, channel_notified
)
SELECT
    t.id,
    CASE
        WHEN jsonb_typeof(p.value) = 'object' AND (p.value->>'event') ~ '^[0-9]+$'
            THEN (p.value->>'event')::bigint
        ELSE NULL
    END,
    CASE
        WHEN s.value IS NOT NULL AND (s.value #>> '{}') ~ '^[0-9]+$'
            THEN (s.value #>> '{}')::bigint
        ELSE 0
    END,
    r.value #>> '{}',
    d.value #>> '{}',
    c.value,
    COALESCE((n.value #>> '{}') = 'true', FALSE)
FROM tasks t
LEFT JOIN kv p ON p.key = 'task:pending:' || t.id
LEFT JOIN kv s ON s.key = 'task:sent:' || t.id
LEFT JOIN kv r ON r.key = 'task:root:' || t.id
LEFT JOIN kv d ON d.key = 'task:dm-owner:' || t.id
LEFT JOIN kv c ON c.key = 'task:card:' || t.id
LEFT JOIN kv n ON n.key = 'task:channel-notice:' || t.id
WHERE p.key IS NOT NULL
   OR s.key IS NOT NULL
   OR r.key IS NOT NULL
   OR d.key IS NOT NULL
   OR c.key IS NOT NULL
   OR n.key IS NOT NULL
ON CONFLICT (task_id) DO NOTHING;

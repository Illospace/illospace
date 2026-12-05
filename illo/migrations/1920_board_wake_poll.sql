SET LOCAL lock_timeout = '1s';

ALTER TABLE board_wakes DROP CONSTRAINT IF EXISTS board_wakes_target_kind_check;
ALTER TABLE board_wakes ADD CONSTRAINT board_wakes_target_kind_check
    CHECK (target_kind IN ('github_issue', 'webhook', 'poll')) NOT VALID;

-- A wake token pulls one agent's board wakes. Older code gives an unknown scope no tools.
ALTER TABLE tokens DROP CONSTRAINT tokens_scope;
ALTER TABLE tokens ADD CONSTRAINT tokens_scope CHECK (
    scopes = ARRAY['collector']::text[] OR scopes = ARRAY['agent']::text[]
    OR scopes = ARRAY['wake']::text[]
) NOT VALID;
ALTER TABLE tokens ADD CONSTRAINT tokens_wake_agent
    CHECK (scopes <> ARRAY['wake']::text[] OR agent_key IS NOT NULL) NOT VALID;

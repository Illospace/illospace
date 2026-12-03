SET LOCAL lock_timeout = '1s';

ALTER TABLE asks
    ADD COLUMN IF NOT EXISTS looks_done_at timestamptz,
    ADD COLUMN IF NOT EXISTS looks_done_evidence jsonb,
    ADD COLUMN IF NOT EXISTS looks_done_dismissed jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS closed_by_agent text,
    ADD COLUMN IF NOT EXISTS close_evidence_url text;

ALTER TABLE asks DROP CONSTRAINT IF EXISTS asks_looks_done_dismissed_array_check;
ALTER TABLE asks ADD CONSTRAINT asks_looks_done_dismissed_array_check
    CHECK (jsonb_typeof(looks_done_dismissed) = 'array') NOT VALID;

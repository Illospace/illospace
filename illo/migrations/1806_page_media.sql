SET LOCAL lock_timeout = '1s';

CREATE TABLE IF NOT EXISTS media_uploads (
    id bigserial PRIMARY KEY,
    public_id text UNIQUE NOT NULL,
    key_hash text UNIQUE NOT NULL,
    token_id bigint REFERENCES tokens(id) ON DELETE SET NULL,
    person_id bigint NOT NULL REFERENCES people(id),
    media_type text NOT NULL,
    size integer NOT NULL,
    sha256 text NOT NULL,
    data bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    uploaded_at timestamptz,
    referenced_at timestamptz,
    unreferenced_since timestamptz
);

ALTER TABLE page_files ADD COLUMN IF NOT EXISTS part smallint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS media_id bigint REFERENCES media_uploads(id),
    ALTER COLUMN data DROP NOT NULL;
ALTER TABLE page_files DROP CONSTRAINT IF EXISTS page_files_one_source;
ALTER TABLE page_files ADD CONSTRAINT page_files_one_source CHECK (num_nonnulls(data, media_id) = 1);

CREATE INDEX IF NOT EXISTS page_files_media_idx ON page_files (media_id) WHERE media_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS page_files_task_part_idx
    ON page_files (task_id, position, part) WHERE task_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS page_files_ask_part_idx
    ON page_files (ask_id, position, part) WHERE ask_id IS NOT NULL;
DROP INDEX IF EXISTS page_files_task_idx, page_files_ask_idx;

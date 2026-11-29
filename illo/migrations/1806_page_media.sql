SET LOCAL lock_timeout = '1s';

CREATE TABLE media_uploads (
    id bigserial PRIMARY KEY,
    public_id text UNIQUE NOT NULL,
    key_hash text UNIQUE NOT NULL,
    token_id bigint NOT NULL REFERENCES tokens(id) ON DELETE CASCADE,
    person_id bigint NOT NULL REFERENCES people(id),
    media_type text NOT NULL,
    size integer NOT NULL,
    sha256 text NOT NULL,
    data bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    uploaded_at timestamptz,
    used_at timestamptz
);

ALTER TABLE page_files ADD COLUMN part smallint NOT NULL DEFAULT 0,
    ADD COLUMN uploaded boolean NOT NULL DEFAULT false;

CREATE UNIQUE INDEX page_files_task_part_idx
    ON page_files (task_id, position, part) WHERE task_id IS NOT NULL;
CREATE UNIQUE INDEX page_files_ask_part_idx
    ON page_files (ask_id, position, part) WHERE ask_id IS NOT NULL;
DROP INDEX page_files_task_idx, page_files_ask_idx;

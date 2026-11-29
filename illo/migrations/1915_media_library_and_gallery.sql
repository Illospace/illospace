SET LOCAL lock_timeout = '1s';

-- Additive metadata and team library visibility on media_uploads.
ALTER TABLE media_uploads
    ADD COLUMN IF NOT EXISTS visibility text NOT NULL DEFAULT 'private',
    ADD COLUMN IF NOT EXISTS title text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS caption text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS tags text[] NOT NULL DEFAULT '{}',
    ADD COLUMN IF NOT EXISTS task_id bigint REFERENCES tasks(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS source_url text;

ALTER TABLE media_uploads DROP CONSTRAINT IF EXISTS media_uploads_visibility_check;
ALTER TABLE media_uploads ADD CONSTRAINT media_uploads_visibility_check
    CHECK (visibility IN ('private', 'team')) NOT VALID;

CREATE INDEX IF NOT EXISTS media_uploads_team_recent_idx
    ON media_uploads (uploaded_at DESC, id DESC)
    WHERE visibility = 'team' AND uploaded_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS media_uploads_task_idx
    ON media_uploads (task_id)
    WHERE task_id IS NOT NULL;

-- Support multi-item gallery blocks in page_files (item_index defaults to 0 for single-media blocks).
ALTER TABLE page_files
    ADD COLUMN IF NOT EXISTS item_index smallint NOT NULL DEFAULT 0;

CREATE UNIQUE INDEX IF NOT EXISTS page_files_task_item_idx
    ON page_files (task_id, position, part, item_index) WHERE task_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS page_files_ask_item_idx
    ON page_files (ask_id, position, part, item_index) WHERE ask_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS page_files_board_item_idx
    ON page_files (board_post_id, position, part, item_index) WHERE board_post_id IS NOT NULL;

DROP INDEX IF EXISTS page_files_task_part_idx, page_files_ask_part_idx, page_files_board_part_idx;

SET LOCAL lock_timeout = '1s';

-- Migration 1904 adds board_post_id on a new install.
CREATE UNIQUE INDEX page_files_board_part_idx
    ON page_files (board_post_id, position, part) WHERE board_post_id IS NOT NULL;
DROP INDEX page_files_board_idx;

SET LOCAL lock_timeout = '1s';

ALTER TABLE board_wakes VALIDATE CONSTRAINT board_wakes_target_kind_check;

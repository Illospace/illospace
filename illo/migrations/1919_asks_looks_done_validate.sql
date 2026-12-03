SET LOCAL lock_timeout = '1s';

ALTER TABLE asks VALIDATE CONSTRAINT asks_looks_done_dismissed_array_check;

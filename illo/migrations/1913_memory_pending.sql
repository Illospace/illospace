SET LOCAL lock_timeout = '1s';

ALTER TABLE memory_changes DROP CONSTRAINT IF EXISTS memory_changes_state_check;
ALTER TABLE memory_changes ADD CONSTRAINT memory_changes_state_check
    CHECK (state IN ('pending', 'saved', 'corrected', 'forgotten')) NOT VALID;

SET LOCAL lock_timeout = '1s';

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS origin JSONB;

CREATE TABLE IF NOT EXISTS illo_watches (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK (target_kind IN ('task', 'board_thread', 'timer')),
    target_id BIGINT,
    events TEXT[] NOT NULL DEFAULT '{}',
    wake_at TIMESTAMPTZ,
    note TEXT NOT NULL DEFAULT '' CHECK (char_length(note) <= 2000),
    origin JSONB,
    visibility TEXT NOT NULL DEFAULT 'team' CHECK (visibility IN ('team', 'private')),
    owner_person_id BIGINT REFERENCES people,
    created_by TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'explicit' CHECK (source_kind IN ('auto', 'explicit')),
    once BOOLEAN NOT NULL DEFAULT true,
    state TEXT NOT NULL DEFAULT 'armed' CHECK (
        state IN ('armed', 'firing', 'fired', 'completed', 'failed', 'cancelled')
    ),
    last_fired_event_id BIGINT NOT NULL DEFAULT 0,
    last_handled_event_id BIGINT NOT NULL DEFAULT 0,
    fire_count INTEGER NOT NULL DEFAULT 0 CHECK (fire_count >= 0),
    max_fires INTEGER NOT NULL DEFAULT 5 CHECK (max_fires >= 1),
    fired_at TIMESTAMPTZ,
    run_id BIGINT REFERENCES runs,
    result_summary TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (visibility <> 'private' OR owner_person_id IS NOT NULL),
    CHECK (
        (target_kind = 'timer' AND target_id IS NULL AND wake_at IS NOT NULL)
        OR (target_kind IN ('task', 'board_thread') AND target_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS illo_watches_armed_state
    ON illo_watches (state, target_kind, target_id)
    WHERE state IN ('armed', 'firing');

CREATE INDEX IF NOT EXISTS illo_watches_timer_due
    ON illo_watches (wake_at)
    WHERE state = 'armed' AND target_kind = 'timer';

CREATE INDEX IF NOT EXISTS illo_watches_task_lookup
    ON illo_watches (target_id, state)
    WHERE target_kind = 'task';

CREATE UNIQUE INDEX IF NOT EXISTS illo_watches_one_auto_per_task
    ON illo_watches (target_id)
    WHERE target_kind = 'task' AND source_kind = 'auto' AND state IN ('armed', 'firing');

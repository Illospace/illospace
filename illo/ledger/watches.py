"""Store follow-up watches and capture neutral origin provenance."""

from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from illo.db import all_rows, one
from illo.ledger import kv

TASK_EVENTS = frozenset({"returned", "done", "wake_failed", "escalated", "question", "cancelled"})
DEFAULT_TASK_EVENTS = ("returned", "done", "wake_failed", "escalated")
BOARD_EVENTS = frozenset({"resolved", "stalled", "new_post"})
DEFAULT_BOARD_EVENTS = ("resolved", "stalled")
DEFAULT_MAX_FIRES = 5
MAX_OPEN_WATCHES = 50


class WatchError(ValueError):
    """A fixed reason that a caller can read."""


async def _channel_name(conn, workspace, channel_id: str) -> str | None:
    for entry in workspace.config.slack.channels:
        if entry.id == channel_id and entry.name:
            return entry.name
    cached = await kv.get(conn, "slack:member-channels")
    return (cached or {}).get("channels", {}).get(channel_id)


async def extract_origin(conn, workspace, run: dict | None) -> dict | None:
    """Capture neutral, privacy-safe provenance from the run's inbound event."""
    if not run:
        return None
    event_id = run.get("event_id")
    if not event_id and run.get("deep_run_id"):
        deep = await one(conn, "SELECT origin_event_id FROM deep_runs WHERE id=%s", (run["deep_run_id"],))
        event_id = deep["origin_event_id"] if deep else None
    if not event_id:
        return None
    event = await one(
        conn,
        "SELECT id, channel, kind, principal, person_id, payload FROM events WHERE id=%s",
        (event_id,),
    )
    if not event:
        return None
    if event["channel"] == "deep" and run.get("deep_run_id"):
        deep = await one(conn, "SELECT origin_event_id FROM deep_runs WHERE id=%s", (run["deep_run_id"],))
        if deep and deep["origin_event_id"]:
            origin_event = await one(
                conn,
                "SELECT id, channel, kind, principal, person_id, payload FROM events WHERE id=%s",
                (deep["origin_event_id"],),
            )
            if origin_event:
                event = origin_event
    outer = event.get("payload") or {}
    inner = outer.get("payload") if isinstance(outer.get("payload"), dict) else {}
    task_actor = outer.get("task_actor")
    if isinstance(task_actor, str) and task_actor:
        requested_by = f"person:{task_actor}"
    elif isinstance(event.get("principal"), str) and event["principal"].startswith("person:"):
        requested_by = event["principal"]
    elif isinstance(run.get("principal"), str) and run["principal"].startswith("person:"):
        requested_by = run["principal"]
    else:
        requested_by = None

    channel = event["channel"]
    if channel == "slack":
        if event["kind"] in {"dm", "message.im"}:
            return {
                "channel": "slack",
                "kind": "dm",
                **({"requested_by": requested_by} if requested_by else {}),
            }
        channel_id = inner.get("channel_id")
        channel_class = inner.get("channel_class")
        cfg = workspace.config.slack.channel(channel_id) if isinstance(channel_id, str) and channel_id else None
        # Never store a private/members-only channel ID on shared team provenance.
        if (
            not isinstance(channel_id, str)
            or not channel_id
            or channel_class == "members"
            or (cfg is not None and (cfg.visibility == "private" or cfg.mode == "off"))
        ):
            return {
                "channel": "slack",
                "kind": "private_channel",
                **({"requested_by": requested_by} if requested_by else {}),
            }
        thread_ts = inner.get("thread_ts") or inner.get("message_ts") or outer.get("reply_to")
        name = await _channel_name(conn, workspace, channel_id)
        return {
            "channel": "slack",
            "kind": "channel_thread",
            "channel_id": channel_id,
            **({"channel_name": name} if name else {}),
            **({"thread_ts": thread_ts} if isinstance(thread_ts, str) and thread_ts else {}),
            **({"requested_by": requested_by} if requested_by else {}),
        }
    if channel == "watch":
        carried = inner.get("origin")
        if isinstance(carried, dict) and carried:
            return dict(carried)
    if channel == "routine":
        routine_name = inner.get("routine")
        return {
            "channel": "routine",
            **({"routine": routine_name} if isinstance(routine_name, str) and routine_name else {}),
            **({"requested_by": requested_by} if requested_by else {}),
        }
    return {
        "channel": channel,
        **({"requested_by": requested_by} if requested_by else {}),
    }


def _normalize_events(target_kind: str, events: list[str] | tuple[str, ...] | None) -> list[str]:
    if target_kind == "timer":
        if events:
            raise WatchError("A timer watch does not take event names.")
        return []
    allowed = TASK_EVENTS if target_kind == "task" else BOARD_EVENTS
    default = DEFAULT_TASK_EVENTS if target_kind == "task" else DEFAULT_BOARD_EVENTS
    chosen = list(default) if not events else list(dict.fromkeys(events))
    invalid = [name for name in chosen if name not in allowed]
    if invalid:
        raise WatchError(
            f"Unsupported watch events for {target_kind}: {', '.join(invalid)}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )
    return chosen


async def _initial_cursor(conn, target_kind: str, target_id: int | None) -> int:
    if target_kind == "task" and target_id is not None:
        row = await one(conn, "SELECT COALESCE(MAX(id), 0) AS n FROM task_events WHERE task_id=%s", (target_id,))
        return int(row["n"]) if row else 0
    if target_kind == "board_thread" and target_id is not None:
        row = await one(conn, "SELECT COALESCE(MAX(id), 0) AS n FROM board_posts WHERE thread_id=%s", (target_id,))
        return int(row["n"]) if row else 0
    return 0


async def _enforce_open_limit(conn, *, visibility: str, owner_person_id: int | None) -> None:
    if visibility == "private":
        row = await one(
            conn,
            "SELECT COUNT(*) AS n FROM illo_watches WHERE state IN ('armed', 'firing') AND visibility='private' AND owner_person_id=%s",
            (owner_person_id,),
        )
    else:
        row = await one(
            conn,
            "SELECT COUNT(*) AS n FROM illo_watches WHERE state IN ('armed', 'firing') AND visibility='team'",
        )
    if row and row["n"] >= MAX_OPEN_WATCHES:
        raise WatchError(f"There are already {MAX_OPEN_WATCHES} active watches. Cancel one first.")


async def arm_auto_task_watch(
    conn,
    *,
    task_row: dict,
    origin: dict | None,
    created_by: str,
) -> dict | None:
    """Automatically arm a follow-up watch when Illo creates a task in conversation."""
    if not origin or task_row["state"] in {"done", "cancelled"}:
        return None
    visibility = task_row["visibility"]
    owner_person_id = task_row["owner_person_id"] if visibility == "private" else None
    cursor = await _initial_cursor(conn, "task", task_row["id"])
    return await one(
        conn,
        """
        INSERT INTO illo_watches (
            target_kind, target_id, events, note, origin,
            visibility, owner_person_id, created_by,
            source_kind, once, last_fired_event_id, max_fires
        )
        VALUES ('task', %s, %s, '', %s, %s, %s, %s, 'auto', false, %s, %s)
        ON CONFLICT (target_id) WHERE target_kind = 'task' AND source_kind = 'auto' AND state IN ('armed', 'firing')
        DO NOTHING
        RETURNING *
        """,
        (
            task_row["id"],
            list(DEFAULT_TASK_EVENTS),
            Jsonb(origin),
            visibility,
            owner_person_id,
            created_by,
            cursor,
            DEFAULT_MAX_FIRES,
        ),
    )


async def set_watch(
    conn,
    *,
    target_kind: str,
    target_id: int | None = None,
    events: list[str] | tuple[str, ...] | None = None,
    wake_at: datetime | None = None,
    note: str = "",
    origin: dict | None = None,
    visibility: str = "team",
    owner_person_id: int | None = None,
    created_by: str,
    once: bool = True,
    max_fires: int = DEFAULT_MAX_FIRES,
) -> dict:
    """Create or upgrade an explicit watch."""
    if target_kind not in {"task", "board_thread", "timer"}:
        raise WatchError("Use target_kind 'task', 'board_thread', or 'timer'.")
    if visibility not in {"team", "private"}:
        raise WatchError("Invalid watch visibility.")
    if visibility == "private" and owner_person_id is None:
        raise WatchError("A private watch needs an owner.")
    if visibility == "team":
        owner_person_id = None
    if target_kind == "timer":
        if target_id is not None:
            raise WatchError("A timer watch cannot set target_id.")
        if wake_at is None or wake_at.tzinfo is None:
            raise WatchError("A timer watch needs a time with a time zone.")
        wake_at = wake_at.astimezone(UTC)
        once = True
    else:
        if target_id is None:
            raise WatchError(f"A {target_kind} watch needs target_id.")
        if wake_at is not None:
            raise WatchError(f"A {target_kind} watch does not take wake_at.")
    normalized = _normalize_events(target_kind, events)
    note = note.strip()

    # If a task already has an armed auto watch with the same visibility scope, upgrade it in place
    # so Illo wakes once per milestone instead of twice.
    if target_kind == "task":
        existing_auto = await one(
            conn,
            """
            SELECT * FROM illo_watches
            WHERE target_kind='task' AND target_id=%s AND source_kind='auto' AND state='armed'
              AND visibility=%s AND owner_person_id IS NOT DISTINCT FROM %s
            FOR UPDATE
            """,
            (target_id, visibility, owner_person_id),
        )
        if existing_auto:
            merged_origin = origin if origin is not None else existing_auto["origin"]
            return await one(
                conn,
                """
                UPDATE illo_watches
                SET source_kind='explicit',
                    events=%s,
                    note=%s,
                    origin=%s,
                    once=%s,
                    max_fires=%s,
                    created_by=%s,
                    updated_at=now()
                WHERE id=%s
                RETURNING *
                """,
                (
                    normalized,
                    note,
                    Jsonb(merged_origin) if merged_origin is not None else None,
                    once,
                    max(1, min(20, max_fires)),
                    created_by,
                    existing_auto["id"],
                ),
            )

    if target_kind == "board_thread":
        existing = await one(
            conn,
            """
            SELECT * FROM illo_watches
            WHERE target_kind='board_thread' AND target_id=%s AND state='armed'
              AND visibility=%s AND owner_person_id IS NOT DISTINCT FROM %s
              AND created_by=%s
            ORDER BY id DESC LIMIT 1 FOR UPDATE
            """,
            (target_id, visibility, owner_person_id, created_by),
        )
        if existing:
            merged_origin = origin if origin is not None else existing["origin"]
            return await one(
                conn,
                """
                UPDATE illo_watches
                SET events=%s,
                    note=%s,
                    origin=%s,
                    once=%s,
                    max_fires=%s,
                    updated_at=now()
                WHERE id=%s
                RETURNING *
                """,
                (
                    normalized,
                    note,
                    Jsonb(merged_origin) if merged_origin is not None else None,
                    once,
                    max(1, min(20, max_fires)),
                    existing["id"],
                ),
            )

    await _enforce_open_limit(conn, visibility=visibility, owner_person_id=owner_person_id)
    cursor = await _initial_cursor(conn, target_kind, target_id)
    return await one(
        conn,
        """
        INSERT INTO illo_watches (
            target_kind, target_id, events, wake_at, note, origin,
            visibility, owner_person_id, created_by,
            source_kind, once, last_fired_event_id, max_fires
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'explicit', %s, %s, %s)
        RETURNING *
        """,
        (
            target_kind,
            target_id,
            normalized,
            wake_at,
            note,
            Jsonb(origin) if origin is not None else None,
            visibility,
            owner_person_id,
            created_by,
            once,
            cursor,
            max(1, min(20, max_fires)),
        ),
    )


async def get_watch(conn, watch_id: int) -> dict | None:
    return await one(conn, "SELECT * FROM illo_watches WHERE id=%s", (watch_id,))


async def list_watches(
    conn,
    *,
    viewer_visibility: str,
    owner_person_id: int | None,
    state: str | None = "armed",
    target_kind: str | None = None,
    target_id: int | None = None,
    limit: int = 30,
) -> list[dict]:
    if viewer_visibility == "person" and owner_person_id is not None:
        vis_sql = "(visibility = 'team' OR (visibility = 'private' AND owner_person_id = %s))"
        params: list = [owner_person_id]
    else:
        vis_sql = "visibility = 'team'"
        params = []
    filters = [vis_sql]
    if state and state != "all":
        filters.append("state = %s")
        params.append(state)
    if target_kind:
        filters.append("target_kind = %s")
        params.append(target_kind)
    if target_id is not None:
        filters.append("target_id = %s")
        params.append(target_id)
    params.append(max(1, min(100, limit)))
    return await all_rows(
        conn,
        f"SELECT * FROM illo_watches WHERE {' AND '.join(filters)} ORDER BY id DESC LIMIT %s",
        tuple(params),
    )


async def cancel_watch(
    conn,
    watch_id: int,
    *,
    viewer_visibility: str,
    owner_person_id: int | None,
) -> dict:
    if viewer_visibility == "person" and owner_person_id is not None:
        row = await one(
            conn,
            """
            SELECT * FROM illo_watches
            WHERE id=%s AND (visibility='team' OR (visibility='private' AND owner_person_id=%s))
            FOR UPDATE
            """,
            (watch_id, owner_person_id),
        )
    else:
        row = await one(
            conn,
            "SELECT * FROM illo_watches WHERE id=%s AND visibility='team' FOR UPDATE",
            (watch_id,),
        )
    if not row:
        raise WatchError("The watch was not found.")
    if row["state"] not in {"armed", "firing"}:
        raise WatchError(f"The watch is already {row['state']}.")
    return await one(
        conn,
        "UPDATE illo_watches SET state='cancelled', updated_at=now() WHERE id=%s RETURNING *",
        (watch_id,),
    )

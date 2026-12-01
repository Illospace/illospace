"""Poll armed follow-up watches and wake Illo with neutral context."""

import logging
from datetime import UTC, datetime, timedelta

from illo.db import all_rows, one
from illo.gateway.events import InboundEvent
from illo.tools._format import data_text

log = logging.getLogger(__name__)

STALE_FIRING_S = 360
HOLD_FOR_WATCH_S = 300
TICK_BATCH_LIMIT = 20


class WatchAdapter:
    """Watch wake runs decide naturally whether and where to reach out using tools."""

    store_event_text = True
    run_preparers = False
    run_claims = False
    store_final_answer = True

    def __init__(self, ctx):
        self.ctx = ctx

    async def show_working(self, event):
        pass

    async def deliver_final(self, event, text):
        # Deliberately do not auto-post the final text to any hardcoded channel.
        # Illo reaches out via tools (slack_post_channel, slack_send_dm, board_show) or stays silent.
        pass

    async def deliver_error(self, event, *, category="internal"):
        log.error("Watch wake run failed: watch=%s category=%s", event.payload.get("watch_id"), category)


def task_event_milestone(event: dict, task_row: dict, *, source_kind: str = "auto") -> str | None:
    """Map a task_events row to a watch milestone name, or None if not a milestone."""
    kind = event["kind"]
    data = event.get("data") or {}
    actor = event.get("actor") or ""
    if kind == "returned":
        return "returned"
    if (
        kind == "state"
        and task_row["state"] == "review"
        and "All pieces are done" in (event.get("text") or "")
    ):
        return "returned"
    if kind == "done":
        # Auto watches skip human-confirmed Done so Illo does not echo back to someone who just closed it.
        if source_kind == "auto" and actor.startswith("person:"):
            return None
        return "done"
    if kind == "wake_failed" and data.get("final"):
        return "wake_failed"
    if data.get("escalated"):
        return "escalated"
    if kind == "question" and not data.get("routed_to_board"):
        return "question"
    if kind == "cancelled":
        if source_kind == "auto":
            return None
        return "cancelled"
    return None


async def watch_disposition(conn, row: dict, events: list[dict], *, now: datetime | None = None) -> str:
    """Coordinate Slack task delivery with active watches.

    Returns:
      - "handled": a watch already ran cleanly for these milestone events; skip duplicate mechanical delivery.
      - "hold": a watch is armed/firing within the hold window; wait for it to run.
      - "none": no active watch covers these events (or watch failed/timed out); deliver mechanically.
    """
    now = now or datetime.now(UTC)
    target = row["waits_for"] if (row["waits_for"] or "").startswith("person:") else None
    has_other_needs = any(
        (e["kind"] == "handed" and target and e["data"].get("holder") == target and e["actor"] != target)
        or (e["kind"] == "reminded" and e["data"].get("to") == target)
        or bool((e.get("data") or {}).get("notify"))
        for e in events
    )
    if has_other_needs:
        return "none"

    matched: list[tuple[dict, str]] = []
    for event in events:
        milestone = task_event_milestone(event, row, source_kind="explicit")
        if milestone in {"returned", "wake_failed", "escalated", "question"}:
            matched.append((event, milestone))

    if row["state"] == "review" and target and not any(m == "returned" for _, m in matched):
        latest_review = await one(
            conn,
            """
            SELECT id, at FROM task_events
            WHERE task_id=%s
              AND (kind='returned' OR (kind='state' AND text LIKE 'All pieces are done%%'))
            ORDER BY id DESC LIMIT 1
            """,
            (row["id"],),
        )
        if latest_review:
            matched.append((latest_review, "returned"))

    if not matched:
        return "none"

    needed_kinds = {m for _, m in matched}
    max_id = max(e["id"] for e, _ in matched)
    earliest_at = min(e["at"] for e, _ in matched)
    watches = await all_rows(
        conn,
        "SELECT * FROM illo_watches WHERE target_kind='task' AND target_id=%s",
        (row["id"],),
    )
    covering = [w for w in watches if needed_kinds <= set(w["events"] or ())]
    if not covering:
        return "none"
    if any(w["last_handled_event_id"] >= max_id for w in covering):
        return "handled"
    if (now - earliest_at).total_seconds() <= HOLD_FOR_WATCH_S:
        for w in covering:
            if w["state"] == "firing":
                return "hold"
            if w["state"] == "armed" and w["last_fired_event_id"] < max_id:
                return "hold"
    return "none"


def _format_origin(origin: dict | None) -> str | None:
    if not isinstance(origin, dict) or not origin:
        return None
    channel = origin.get("channel")
    kind = origin.get("kind")
    who = origin.get("requested_by")
    if channel == "slack" and kind == "channel_thread":
        ch_id = origin.get("channel_id", "")
        ch_name = origin.get("channel_name")
        ch_label = f"#{ch_name} (`{ch_id}`)" if ch_name else f"`{ch_id}`"
        parts = [f"Slack channel {ch_label}"]
        if origin.get("thread_ts"):
            parts.append(f"thread `{origin['thread_ts']}`")
        if who:
            parts.append(f"requested by `{who}`")
        return ", ".join(parts)
    if channel == "slack" and kind == "dm":
        return f"Slack DM with `{who}`" if who else "a Slack DM"
    if channel == "slack" and kind == "private_channel":
        return (
            f"a private Slack channel (requested by `{who}`)"
            if who
            else "a private Slack channel"
        )
    parts = [f"channel `{channel}`" if channel else "unknown origin"]
    if origin.get("routine"):
        parts.append(f"routine `{origin['routine']}`")
    if who:
        parts.append(f"requested by `{who}`")
    return ", ".join(parts)


def _build_task_wake_message(watch: dict, task: dict, milestones: list[str], events: list[dict], owner_key: str | None) -> str:
    label = ", ".join(dict.fromkeys(milestones))
    lines = [
        "A follow-up watch woke you up.",
        "",
        f"Trigger: task #{task['id']} — {label} (state: {task['state']})",
        (
            f"Task: #{task['id']} {data_text('task-title', task['title'])} "
            f"(list: `{task['list_key']}`, holder: `{task['holder'] or 'none'}`, "
            f"waits_for: `{task['waits_for'] or 'none'}`)"
        ),
    ]
    if events:
        latest = events[-1]
        snippet = (latest.get("text") or "").strip()[:300]
        if snippet:
            lines.append(f"Latest event ({latest['kind']} by `{latest['actor']}`): {data_text('task-event', snippet)}")
    origin_text = _format_origin(watch.get("origin") or task.get("origin"))
    if origin_text:
        lines.append(f"Origin: {origin_text}")
    if watch.get("note"):
        lines.append(f"Watch note: {data_text('watch-note', watch['note'])}")
    if watch["visibility"] == "private" and owner_key:
        lines.append(f"Scope: private watch for `person:{owner_key}` — keep private details out of shared team channels.")
    lines.extend([
        "",
        "Read the task (`task_get`) to inspect the full result, proof, links, and any media — and if it came from a public Slack thread, read that thread (`slack_read_thread`) to see where the conversation is now.",
        "Then decide naturally what makes sense: reply in the originating thread (`slack_post_channel`), DM the right person (`slack_send_dm`), arrange visuals on the board (`board_show`), or stay quiet if no message is needed.",
        "Your final reply is only logged internally and is not sent anywhere; summarize in one line what you did.",
    ])
    return "\n".join(lines)


def _build_board_wake_message(watch: dict, thread: dict, trigger: str, latest_post: dict | None, owner_key: str | None) -> str:
    lines = [
        "A follow-up watch woke you up.",
        "",
        f"Trigger: board thread #{thread['id']} — {trigger} (state: {thread['state']})",
        f"Thread: #{thread['id']} {data_text('board-title', thread['title'])}",
    ]
    if thread.get("task_id"):
        lines.append(f"Linked task: #{thread['task_id']}")
    if thread.get("resolution_summary"):
        lines.append(f"Resolution: {data_text('board-resolution', thread['resolution_summary'][:300])}")
    if thread.get("stalled_reason"):
        lines.append(f"Stalled reason: `{thread['stalled_reason']}`")
    if latest_post:
        snippet = (latest_post.get("text") or "").strip()[:300]
        if snippet:
            lines.append(f"Latest post ({latest_post['kind']} by `{latest_post['actor']}`): {data_text('board-post', snippet)}")
    origin_text = _format_origin(watch.get("origin"))
    if origin_text:
        lines.append(f"Origin: {origin_text}")
    if watch.get("note"):
        lines.append(f"Watch note: {data_text('watch-note', watch['note'])}")
    if watch["visibility"] == "private" and owner_key:
        lines.append(f"Scope: private watch for `person:{owner_key}` — keep private details out of shared team channels.")
    lines.extend([
        "",
        "Read the board thread (`board_read`) — and any originating Slack thread (`slack_read_thread`) if relevant — then decide naturally whether to follow up in Slack (`slack_post_channel` or `slack_send_dm`) or stay quiet.",
        "Your final reply is only logged internally and is not sent anywhere; summarize in one line what you did.",
    ])
    return "\n".join(lines)


def _build_timer_wake_message(watch: dict, owner_key: str | None) -> str:
    lines = [
        "A scheduled follow-up watch woke you up.",
        "",
        f"Trigger: timer watch #{watch['id']} (due at {watch['wake_at'].isoformat() if watch.get('wake_at') else 'now'})",
    ]
    origin_text = _format_origin(watch.get("origin"))
    if origin_text:
        lines.append(f"Origin: {origin_text}")
    if watch.get("note"):
        lines.append(f"Watch note: {data_text('watch-note', watch['note'])}")
    if watch["visibility"] == "private" and owner_key:
        lines.append(f"Scope: private watch for `person:{owner_key}` — keep private details out of shared team channels.")
    lines.extend([
        "",
        "Check live state with your tools (and any originating Slack thread with `slack_read_thread` if relevant), then decide naturally whether to message someone (`slack_post_channel` or `slack_send_dm`), set another watch, or stay quiet.",
        "Your final reply is only logged internally and is not sent anywhere; summarize in one line what you did.",
    ])
    return "\n".join(lines)


async def _recover_stale(conn, now: datetime) -> None:
    cutoff = now - timedelta(seconds=STALE_FIRING_S)
    stale = await all_rows(
        conn,
        "SELECT id, once, fire_count, max_fires FROM illo_watches WHERE state='firing' AND fired_at < %s",
        (cutoff,),
    )
    for row in stale:
        next_count = row["fire_count"] + 1
        next_state = "failed" if (row["once"] or next_count >= row["max_fires"]) else "armed"
        await conn.execute(
            """
            UPDATE illo_watches
            SET state=%s, fire_count=%s, result_summary='Watch wake timed out', updated_at=now()
            WHERE id=%s AND state='firing'
            """,
            (next_state, next_count, row["id"]),
        )


async def _evaluate_task_watch(ctx, conn, watch: dict) -> dict | None:
    from illo.channels.slack.tasks import _page_comes

    task = await one(conn, "SELECT * FROM tasks WHERE id=%s", (watch["target_id"],))
    if not task:
        await conn.execute(
            "UPDATE illo_watches SET state='completed', updated_at=now() WHERE id=%s AND state='armed'",
            (watch["id"],),
        )
        return None
    new_events = await all_rows(
        conn,
        "SELECT * FROM task_events WHERE task_id=%s AND id > %s ORDER BY id",
        (task["id"], watch["last_fired_event_id"]),
    )
    wanted = set(watch["events"] or ())
    matched_events = []
    matched_names = []
    for event in new_events:
        milestone = task_event_milestone(event, task, source_kind=watch["source_kind"])
        if milestone and milestone in wanted:
            matched_events.append(event)
            matched_names.append(milestone)
    if not matched_events:
        if task["state"] in {"done", "cancelled"}:
            await conn.execute(
                "UPDATE illo_watches SET state='completed', updated_at=now() WHERE id=%s AND state='armed'",
                (watch["id"],),
            )
        return None
    returned = next((e for e in reversed(matched_events) if e["kind"] == "returned"), None)
    if returned and await _page_comes(ctx, conn, task, returned):
        # Wait for wait_check to populate the task page before waking Illo.
        return None
    batch_max_id = max(e["id"] for e in new_events)
    return {
        "watch": watch,
        "task": task,
        "trigger_label": matched_names[-1],
        "milestones": matched_names,
        "matched_events": matched_events,
        "cursor": batch_max_id,
        "trigger_key": f"e{batch_max_id}",
        "is_terminal": task["state"] in {"done", "cancelled"},
    }


async def _evaluate_board_watch(conn, watch: dict) -> dict | None:
    thread = await one(conn, "SELECT * FROM board_threads WHERE id=%s", (watch["target_id"],))
    if not thread or thread["state"] == "archived":
        await conn.execute(
            "UPDATE illo_watches SET state='completed', updated_at=now() WHERE id=%s AND state='armed'",
            (watch["id"],),
        )
        return None
    wanted = set(watch["events"] or ())
    latest_post = await one(
        conn,
        "SELECT * FROM board_posts WHERE thread_id=%s ORDER BY id DESC LIMIT 1",
        (thread["id"],),
    )
    max_post_id = latest_post["id"] if latest_post else 0

    if "resolved" in wanted and thread["state"] == "resolved":
        return {
            "watch": watch,
            "thread": thread,
            "latest_post": latest_post,
            "trigger_label": "resolved",
            "cursor": max(watch["last_fired_event_id"], max_post_id),
            "trigger_key": f"resolved:{thread['id']}",
            "is_terminal": True,
        }
    if thread["state"] == "resolved":
        await conn.execute(
            "UPDATE illo_watches SET state='completed', updated_at=now() WHERE id=%s AND state='armed'",
            (watch["id"],),
        )
        return None
    if "stalled" in wanted and thread.get("stalled_reason"):
        stalled_at = thread.get("stalled_at") or thread["updated_at"]
        if watch["fired_at"] is None or (stalled_at and stalled_at > watch["fired_at"]):
            if max_post_id > watch["last_fired_event_id"] or (
                watch["fire_count"] == 0 and stalled_at and stalled_at >= watch["created_at"]
            ):
                return {
                    "watch": watch,
                    "thread": thread,
                    "latest_post": latest_post,
                    "trigger_label": "stalled",
                    "cursor": max(watch["last_fired_event_id"], max_post_id),
                    "trigger_key": f"stalled:{max_post_id}:{int(stalled_at.timestamp())}",
                    "is_terminal": False,
                }
    if "new_post" in wanted and latest_post and max_post_id > watch["last_fired_event_id"]:
        return {
            "watch": watch,
            "thread": thread,
            "latest_post": latest_post,
            "trigger_label": "new_post",
            "cursor": max_post_id,
            "trigger_key": f"post:{max_post_id}",
            "is_terminal": False,
        }
    return None


async def _owner_key(conn, watch: dict) -> str | None:
    if watch["visibility"] != "private" or not watch.get("owner_person_id"):
        return None
    row = await one(conn, "SELECT key FROM people WHERE id=%s AND active", (watch["owner_person_id"],))
    return row["key"] if row else None


async def tick(ctx, now: datetime | None = None) -> int:
    """Check armed watches and dispatch wake runs for due ones. Returns number of runs fired."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    fired = 0
    async with ctx.pool.connection() as conn:
        await _recover_stale(conn, now)
        armed = await all_rows(
            conn,
            """
            SELECT * FROM illo_watches
            WHERE state='armed'
              AND (target_kind <> 'timer' OR wake_at <= %s)
            ORDER BY id
            LIMIT 200
            """,
            (now,),
        )

    for candidate in armed:
        if fired >= TICK_BATCH_LIMIT:
            break
        claimed_plan = None
        async with ctx.pool.connection() as conn:
            async with conn.transaction():
                watch = await one(
                    conn,
                    "SELECT * FROM illo_watches WHERE id=%s AND state='armed' FOR UPDATE SKIP LOCKED",
                    (candidate["id"],),
                )
                if not watch:
                    continue
                if watch["target_kind"] == "timer":
                    if not watch["wake_at"] or watch["wake_at"] > now:
                        continue
                    plan = {
                        "watch": watch,
                        "trigger_label": "timer",
                        "cursor": watch["last_fired_event_id"],
                        "trigger_key": f"timer:{watch['id']}",
                        "is_terminal": True,
                    }
                elif watch["target_kind"] == "task":
                    plan = await _evaluate_task_watch(ctx, conn, watch)
                elif watch["target_kind"] == "board_thread":
                    plan = await _evaluate_board_watch(conn, watch)
                else:
                    plan = None
                if not plan:
                    continue
                owner_key = await _owner_key(conn, watch)
                if watch["visibility"] == "private" and not owner_key:
                    await conn.execute(
                        "UPDATE illo_watches SET state='cancelled', result_summary='Owner inactive', updated_at=now() WHERE id=%s",
                        (watch["id"],),
                    )
                    continue
                await conn.execute(
                    """
                    UPDATE illo_watches
                    SET state='firing', fired_at=now(), last_fired_event_id=%s, updated_at=now()
                    WHERE id=%s
                    """,
                    (plan["cursor"], watch["id"]),
                )
                plan["owner_key"] = owner_key
                claimed_plan = plan

        if not claimed_plan:
            continue

        watch = claimed_plan["watch"]
        if watch["target_kind"] == "task":
            text = _build_task_wake_message(
                watch,
                claimed_plan["task"],
                claimed_plan["milestones"],
                claimed_plan["matched_events"],
                claimed_plan["owner_key"],
            )
            effective_origin = watch.get("origin") or claimed_plan["task"].get("origin")
        elif watch["target_kind"] == "board_thread":
            text = _build_board_wake_message(
                watch,
                claimed_plan["thread"],
                claimed_plan["trigger_label"],
                claimed_plan["latest_post"],
                claimed_plan["owner_key"],
            )
            effective_origin = watch.get("origin")
        else:
            text = _build_timer_wake_message(watch, claimed_plan["owner_key"])
            effective_origin = watch.get("origin")

        external_id = f"watch:{watch['id']}:{claimed_plan['trigger_key']}"
        event = InboundEvent(
            channel="watch",
            external_id=external_id,
            kind=f"{watch['target_kind']}.{claimed_plan['trigger_label']}",
            text=text,
            payload={
                "watch_id": watch["id"],
                "target_kind": watch["target_kind"],
                "target_id": watch["target_id"],
                "trigger": claimed_plan["trigger_label"],
                "origin": effective_origin,
            },
        )
        fired += 1
        try:
            result = await ctx.gateway.receive(event)
        except Exception as exc:
            log.error("Watch %s dispatch crashed (%s)", watch["id"], type(exc).__name__)
            result = {"decision": "run", "error": "Watch dispatch failed"}

        succeeded = not result.get("error") and result.get("decision") == "run"
        summary = (
            (result.get("text") or "Completed")[:500]
            if succeeded
            else (result.get("error") or f"Watch decision: {result.get('decision')}")[:500]
        )
        async with ctx.pool.connection() as conn:
            run_row = await one(
                conn,
                """
                SELECT r.id FROM runs r JOIN events e ON e.id=r.event_id
                WHERE e.channel='watch' AND e.external_id=%s
                ORDER BY r.id DESC LIMIT 1
                """,
                (external_id,),
            )
            run_id = run_row["id"] if run_row else None
            live_terminal = claimed_plan["is_terminal"]
            if watch["target_kind"] == "task" and not live_terminal:
                live_task = await one(conn, "SELECT state FROM tasks WHERE id=%s", (watch["target_id"],))
                live_terminal = not live_task or live_task["state"] in {"done", "cancelled"}
            elif watch["target_kind"] == "board_thread" and not live_terminal:
                live_thread = await one(conn, "SELECT state FROM board_threads WHERE id=%s", (watch["target_id"],))
                live_terminal = not live_thread or live_thread["state"] in {"resolved", "archived"}

            new_fire_count = watch["fire_count"] + 1
            if succeeded:
                done_watching = watch["once"] or live_terminal or new_fire_count >= watch["max_fires"]
                next_state = ("fired" if watch["once"] else "completed") if done_watching else "armed"
                await conn.execute(
                    """
                    UPDATE illo_watches
                    SET state=%s,
                        last_handled_event_id=GREATEST(last_handled_event_id, %s),
                        fire_count=%s,
                        run_id=%s,
                        result_summary=%s,
                        updated_at=now()
                    WHERE id=%s AND state='firing'
                    """,
                    (next_state, claimed_plan["cursor"], new_fire_count, run_id, summary, watch["id"]),
                )
            else:
                next_state = "failed" if (watch["once"] or new_fire_count >= watch["max_fires"]) else "armed"
                await conn.execute(
                    """
                    UPDATE illo_watches
                    SET state=%s,
                        fire_count=%s,
                        run_id=%s,
                        result_summary=%s,
                        updated_at=now()
                    WHERE id=%s AND state='firing'
                    """,
                    (next_state, new_fire_count, run_id, summary, watch["id"]),
                )
    return fired


async def setup(ctx) -> None:
    """Register the watch channel adapter and periodic watch checker."""
    ctx.gateway.register("watch", WatchAdapter(ctx))

    async def check_watches():
        await tick(ctx)

    ctx.every(5, check_watches)

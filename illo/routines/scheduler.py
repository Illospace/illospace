"""Small asyncio timers with sensor reports for each job."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from croniter import croniter

from illo.db import all_rows, one
from illo.gateway.events import InboundEvent
from illo.ledger import audit, claims, drafts, kv, people, sensors
from illo.slackapi import dm_person

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, ctx):
        self.ctx = ctx
        self.started_at = datetime.now(UTC)
        self.tasks: list[asyncio.Task] = []
        self.names: set[str] = set()

    async def setup(self) -> None:
        """Keep the scheduler compatible with the module setup contract."""

    async def forget_removed_jobs(self) -> None:
        """Delete the sensors of jobs that this release no longer has. A silent old sensor is a false fault."""
        async with self.ctx.pool.connection() as conn:
            await conn.execute("DELETE FROM sensors WHERE key LIKE 'job:%%' AND NOT key=ANY(%s)", (sorted(self.names),))

    async def _call(self, fn, seconds=None):
        name = f"job:{fn.__module__}.{fn.__name__}"
        try:
            await fn()
        except Exception as exc:
            # The type name helps a repair. The message can hold private text, so it stays out.
            log.error("Scheduled job failed: %s (%s)", name, type(exc).__name__)
            try:
                async with self.ctx.pool.connection() as conn:
                    await sensors.error(conn, name, "The scheduled job failed", expected_every_s=seconds)
            except Exception:
                log.error("Could not record the failed job sensor: %s", name)
        else:
            try:
                async with self.ctx.pool.connection() as conn:
                    await sensors.ok(conn, name, expected_every_s=seconds)
            except Exception:
                log.error("Could not record the job sensor: %s", name)

    def every(self, seconds: float, fn) -> asyncio.Task:
        """Run after each interval. Slow jobs never overlap with themselves."""
        if seconds <= 0:
            raise ValueError("The interval must be positive")
        self.names.add(f"job:{fn.__module__}.{fn.__name__}")

        async def loop():
            while True:
                await asyncio.sleep(seconds)
                await self._call(fn, seconds)

        task = asyncio.create_task(loop())
        self.tasks.append(task)
        return task

    def cron(self, expr: str, fn) -> asyncio.Task:
        """Use the team's IANA time zone for five-field cron schedules."""
        if len(expr.split()) != 5 or not croniter.is_valid(expr):
            raise ValueError("Use a five-field cron schedule")
        self.names.add(f"job:{fn.__module__}.{fn.__name__}")

        async def loop():
            while True:
                now = datetime.now(ZoneInfo(self.ctx.workspace.config.timezone))
                next_time = croniter(expr, now).get_next(datetime)
                await asyncio.sleep(max(0, next_time.timestamp() - now.timestamp()))
                await self._call(fn, (croniter(expr, next_time).get_next(datetime) - next_time).total_seconds())

        task = asyncio.create_task(loop())
        self.tasks.append(task)
        return task

    async def close(self) -> None:
        """Cancel jobs before the database pool closes."""
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def setup(ctx) -> None:
    """Register persisted routines and run the startup catch-up once."""
    from illo.board import coordinator, escalate
    from illo.board import wake as board_wake
    from illo.tasks import release, wake

    await wake.setup(ctx)
    await release.setup(ctx)
    board = ctx.workspace.config.board
    if board.enabled and (board.wake_github or board.wake_webhooks):
        async def check_board_wakes():
            await board_wake.drain(ctx)

        ctx.every(2, check_board_wakes)
    if board.enabled and board.coordinator.enabled:
        async def coordinate_board():
            await coordinator.run_coordinator(ctx)

        async def deliver_board():
            await escalate.send_due(ctx)

        ctx.every(board.coordinator.tick_seconds, coordinate_board)
        ctx.every(board.coordinator.send_tick_seconds, deliver_board)
    from illo.routines import watches

    await watches.setup(ctx)
    ctx.gateway.register("routine", RoutineAdapter(ctx))
    ctx.draft_performers["routine_delivery"] = perform_delivery

    async def run_routines():
        await tick_routines(ctx)

    ctx.every(60, run_routines)
    await run_routines()


def next_due(schedule: str, after: datetime, timezone: str) -> datetime:
    """Compare instants in UTC, including skipped and repeated local hours."""
    return (
        croniter(schedule, after.astimezone(ZoneInfo(timezone))).get_next(datetime).astimezone(UTC)
    )


_SILENT_MARKERS = frozenset({"no_action", "nothing_to_report", "no_update", "silent"})


def is_silent_reply(text: str | None) -> bool:
    """Return True when a routine intentionally chooses not to message anyone."""
    if not text:
        return True
    cleaned = text.strip()
    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(lines[1:-1]).strip() if len(lines) >= 2 else ""
    cleaned = cleaned.strip("` \t\r\n.!?").casefold()
    return not cleaned or cleaned in _SILENT_MARKERS


class RoutineAdapter:
    def __init__(self, ctx):
        self.ctx = ctx

    async def show_working(self, event):
        pass

    async def deliver_final(self, event, text):
        destination = event.payload["destination"]
        if destination == "none" or is_silent_reply(text):
            return
        async with self.ctx.pool.connection() as conn:
            row = await one(
                conn,
                """
                SELECT r.* FROM runs r JOIN events e ON e.id=r.event_id
                WHERE e.channel='routine' AND e.external_id=%s ORDER BY r.id DESC LIMIT 1
            """,
                (event.external_id,),
            )
            if row and row["personal_read"] and destination != row["principal"]:
                await drafts.create(
                    conn,
                    run_id=row["id"],
                    approver_person_id=row["person_id"],
                    kind="routine_delivery",
                    destination=destination,
                    content={"destination": destination, "text": text},
                )
                await audit.write(
                    conn,
                    run_id=row["id"],
                    principal=row["principal"],
                    tool="routine_delivery",
                    args={"destination": destination},
                    decision="draft",
                    reason="Personal data needs approval",
                )
                return
        await deliver_routine(self.ctx, destination, text)

    async def deliver_error(self, event, *, category="internal"):
        # Do not post an error to a shared destination from a personal run.
        log.error("Routine failed: %s", event.payload["routine"])


async def deliver_routine(ctx, destination: str, text: str, *, delivery_key=None, conn=None):
    if destination.startswith("person:"):
        if not await dm_person(ctx, destination[7:], text):
            raise RuntimeError("The routine DM could not be sent")
    elif destination.startswith("channel:") and ctx.slack_client:
        from illo.asks.service import message_id
        from illo.channels.slack.access import channel_private
        from illo.channels.slack.channels import resolve_channel
        from illo.channels.slack.formatting import chunks

        channel = await resolve_channel(ctx, destination[8:], conn=conn)
        if channel.mode == "off" or await channel_private(ctx, channel.id, conn=conn):
            raise ValueError("The routine needs a channel that the team can read.")
        destination = "channel:" + channel.id
        root = None
        for index, part in enumerate(chunks(text)):
            options = {"thread_ts": root} if root else {}
            if delivery_key:
                options["client_msg_id"] = message_id("routine", f"{delivery_key}:{index}")
            sent = await ctx.slack_client.chat_postMessage(
                channel=destination[8:], text=part, unfurl_links=False, unfurl_media=False, **options
            )
            if root is None:
                root = sent["ts"]
        return {"channel": destination[8:], "ts": root}
    else:
        raise RuntimeError("The routine destination is unavailable")


async def perform_delivery(ctx, draft):
    if draft["state"] != "approved":
        raise ValueError("The draft needs approval")
    await deliver_routine(ctx, draft["destination"], draft["content"]["text"])


def routine_destination(ctx, value: str) -> str:
    if value.startswith("dm:"):
        return "person:" + value[3:]
    if value.startswith("channel:"):
        for channel in ctx.workspace.config.slack.channels:
            if value[8:] in {channel.name, channel.id}:
                return "channel:" + ctx.workspace.config.slack.channel(channel.id).id
    return value


async def tick_routines(ctx, now: datetime | None = None):
    """Commit each scheduled claim before the gateway starts its run."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    from illo.routines.digest import is_digest

    for routine in list(ctx.workspace.routines):
        if is_digest(routine):
            continue
        destination = routine_destination(ctx, routine.destination)
        timezone = ctx.workspace.config.timezone
        # A channel keeps the team time zone, even with a person principal.
        target = destination if destination.startswith("person:") else routine.principal
        personal = not destination.startswith("channel:") and target.startswith("person:")
        if personal:
            async with ctx.pool.connection() as conn:
                person = await people.get(conn, target[7:])
            if not person:
                continue
            timezone = person["timezone"]
        identity = f"{routine.schedule}|{timezone}|{routine.enabled}|{routine.principal}|{destination}"
        async with ctx.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO routine_state (key) VALUES (%s) ON CONFLICT (key) DO NOTHING
            """,
                (routine.name,),
            )
            state = await one(
                conn, "SELECT * FROM routine_state WHERE key=%s FOR UPDATE", (routine.name,)
            )
            previous = await kv.get(conn, "routine-config:" + routine.name)
            scheduled = state["next_run_at"]
            zone_changed = previous is not None and previous.split("|")[1] != timezone
            if personal and zone_changed and state["last_run_at"]:
                await kv.set(conn, "routine-zone-day:" + routine.name,
                             state["last_run_at"].astimezone(ZoneInfo(timezone)).date().isoformat())
            if previous != identity or scheduled is None:
                scheduled = next_due(
                    routine.schedule,
                    now.replace(second=0, microsecond=0) - timedelta(microseconds=1),
                    timezone,
                )
                await kv.set(conn, "routine-config:" + routine.name, identity)
                await conn.execute(
                    "UPDATE routine_state SET next_run_at=%s WHERE key=%s",
                    (scheduled, routine.name),
                )
            if not routine.enabled:
                await conn.execute(
                    "UPDATE routine_state SET last_status='disabled',next_run_at=NULL WHERE key=%s",
                    (routine.name,),
                )
                continue
            if scheduled > now:
                continue
            next_time = next_due(routine.schedule, now, timezone)
            key = f"routine:{routine.name}:{scheduled.isoformat()}"
            same_day = bool(
                personal and await kv.get(conn, "routine-zone-day:" + routine.name)
                == scheduled.astimezone(ZoneInfo(timezone)).date().isoformat()
            )
            claimed = not same_day and await claims.take(conn, key, None, "Scheduled routine")
            late = now - scheduled >= timedelta(hours=6)
            await conn.execute(
                """
                UPDATE routine_state SET next_run_at=%s,last_run_at=%s,last_status=%s WHERE key=%s
            """,
                (
                    next_time,
                    scheduled if claimed else state["last_run_at"],
                    ("skipped" if late else "running") if claimed else state["last_status"],
                    routine.name,
                ),
            )
        if not claimed:
            continue
        if late:
            log.warning("Skipped a routine more than six hours late: %s", routine.name)
            continue
        prompt = routine.body
        for skill in ctx.workspace.skills:
            if skill.name in routine.skills:
                prompt += f"\n\nSkill: {skill.name}\n{skill.body}"
        event = InboundEvent(
            channel="routine",
            external_id=key,
            kind="scheduled",
            text=prompt,
            payload={
                "routine": routine.name,
                "principal": routine.principal,
                "destination": routine_destination(ctx, routine.destination),
            },
        )
        result = await ctx.gateway.receive(event)
        async with ctx.pool.connection() as conn:
            await conn.execute(
                "UPDATE routine_state SET last_status=%s WHERE key=%s AND last_run_at=%s",
                ("failed" if result.get("error") else "completed", routine.name, scheduled),
            )


async def list_routines(conn, workspace):
    states = {row["key"]: row for row in await all_rows(conn, "SELECT * FROM routine_state")}
    return [
        {
            "name": r.name,
            "next_run_at": states.get(r.name, {}).get("next_run_at"),
            "last_status": states.get(r.name, {}).get("last_status") or "not run",
        }
        for r in workspace.routines
    ]

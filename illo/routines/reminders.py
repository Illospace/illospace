"""Send at most one due or 7-day age reminder for each ask."""

from datetime import UTC, datetime

from illo.asks import cards
from illo.asks.service import is_live, message_id
from illo.ledger import ask_workflow as ledger
from illo.slackapi import post_message

REMINDER = "This still waits for you. The agent cannot continue without it."
AGE_REMINDER = "This ask has been open for 7 days. Is it done, still open, or no longer needed?"


async def remind(ctx):
    if not ctx.slack_client:
        return
    evidence_ready = bool(getattr(ctx, "_evidence_pass_completed", False))
    async with ctx.pool.connection() as conn:
        ids = await ledger.due_asks(conn)
        stale_ids = await ledger.stale_no_lane_asks(conn) if evidence_ready else []
    for row in ids:
        async with ctx.pool.connection() as conn:
            ask = await ledger.lock_ask(conn, row["id"])
            if (
                not await is_live(conn, ask)
                or ask["reminded_at"]
                or (ask["expires_at"] and ask["expires_at"] <= datetime.now(UTC))
            ):
                continue
            await post_message(
                ctx,
                ask["slack_channel"],
                REMINDER,
                thread_ts=ask["slack_ts"],
                client_msg_id=message_id("reminder", ask["id"]),
            )
            await ledger.mark_reminded(conn, ask["id"])
    for row in stale_ids:
        async with ctx.pool.connection() as conn:
            ask = await ledger.lock_ask(conn, row["id"])
            if (
                not await is_live(conn, ask)
                or ask["reminded_at"]
                or ask["lane_id"] is not None
                or ask["due_at"] is not None
                or ask["looks_done_at"] is not None
                or not ask["slack_ts"]
                or (ask["expires_at"] and ask["expires_at"] <= datetime.now(UTC))
            ):
                continue
            await post_message(
                ctx,
                ask["slack_channel"],
                AGE_REMINDER,
                blocks=cards.age_reminder_blocks(ask["id"], AGE_REMINDER),
                thread_ts=ask["slack_ts"],
                client_msg_id=message_id("age_reminder", ask["id"]),
            )
            await ledger.mark_reminded(conn, ask["id"])


async def setup(ctx):
    async def check_reminders():
        await remind(ctx)

    ctx.every(2, check_reminders)

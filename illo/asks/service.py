"""Route asks and refresh their cards from the ledger every two seconds."""

import logging
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from illo import slackapi
from illo.asks import cards, evidence, proof
from illo.connectors.http import private_http_logs
from illo.db import one
from illo.ledger import ask_workflow as ledger
from illo.ledger import asks, board, items, lanes, rules, sensors
from illo.tasks import pages
from illo.tools._comms_guard import contains_secret, has_hidden_format
from illo.tools.registry import Refusal

log = logging.getLogger(__name__)


def message_id(kind, row_id):
    return str(uuid5(NAMESPACE_URL, f"illo:{kind}:{row_id}"))


def parse_iso_timestamp(value, *, error_message="Use an ISO timestamp with a time zone"):
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed
    except ValueError:
        raise ValueError(error_message) from None


async def ensure_saved_visible(
    conn,
    proof_dict,
    *,
    principal,
    requester_person_id,
    targets,
    share_saved: bool = False,
):
    """Verify every `saved:<id>` reference in proof is visible to caller and all targets."""
    saved = await proof.saved_items(conn, proof_dict, principal)
    for ref, item in saved.items():
        if not item:
            raise ValueError(f"You cannot see {ref}.")
        missing_for_target = False
        for target in targets:
            if not await items.get(conn, ref, principal="person:" + target["key"]):
                missing_for_target = True
                break
        if missing_for_target:
            if (
                share_saved
                and requester_person_id is not None
                and item["kind"] == "saved"
                and item["owner_person_id"] == requester_person_id
            ):
                combined = f"{item['title']}\n{item['body']}"
                if contains_secret(combined) or has_hidden_format(combined):
                    raise Refusal(
                        "This saved item cannot be shared automatically because it contains "
                        "sensitive credentials or hidden control characters."
                    )
                published = await items.publish(conn, ref, owner_person_id=requester_person_id)
                if not published:
                    raise ValueError(f"The person who must answer cannot see {ref}.")
            else:
                raise ValueError(f"The person who must answer cannot see {ref}.")
    return saved


async def post_dm(ctx, person, text, blocks, kind, row_id, *, metadata=None, channel=None):
    """Use a stable message ID across a retry after an uncertain Slack response."""
    return await slackapi.dm_open_and_post(
        ctx,
        person,
        text,
        blocks=blocks,
        client_msg_id=message_id(kind, row_id),
        metadata=metadata,
        channel=channel,
    )


async def notify_agent_answer(ctx, conn, answered: dict, agent_label: str) -> None:
    """Update the owner's Slack card and post a concise audit notice after a personal-agent answer."""
    if not ctx.slack_client:
        return
    try:
        async with conn.transaction():
            await sync_card(ctx, conn, answered, force=True)
        await conn.commit()
    except Exception:
        pass
    option_label = next(
        (o["label"] for o in answered["options"] if o["id"] == answered["answer_option"]), ""
    )
    summary = " — ".join(
        part for part in (option_label, (answered["answer_text"] or "").strip()) if part
    )
    if len(summary) > 300:
        summary = summary[:297] + "..."
    notice = f"Answered ask #{answered['id']} via {agent_label}: {summary}"
    try:
        if answered.get("slack_channel") and answered.get("slack_ts"):
            await slackapi.post_message(
                ctx,
                answered["slack_channel"],
                notice,
                thread_ts=answered["slack_ts"],
                client_msg_id=message_id("ask_agent_answer", answered["id"]),
            )
        else:
            person = await one(conn, "SELECT * FROM people WHERE id=%s", (answered["owner_person_id"],))
            await post_dm(ctx, person, notice, None, "ask_agent_answer", answered["id"])
    except Exception:
        pass


async def notify_agent_cancel(
    ctx, conn, cancelled: dict, agent_label: str, evidence_url: str
) -> None:
    """Update the owner's Slack card and post one concise notice after an agent closes an ask with evidence."""
    if not ctx.slack_client:
        return
    try:
        async with conn.transaction():
            await sync_card(ctx, conn, cancelled, force=True)
        await conn.commit()
    except Exception:
        pass
    notice = f"Closed ask #{cancelled['id']} by {agent_label}, evidence: {evidence_url}"
    try:
        if cancelled.get("slack_channel") and cancelled.get("slack_ts"):
            await slackapi.post_message(
                ctx,
                cancelled["slack_channel"],
                notice,
                thread_ts=cancelled["slack_ts"],
                client_msg_id=message_id("ask_agent_cancel", cancelled["id"]),
            )
        else:
            person = await one(conn, "SELECT * FROM people WHERE id=%s", (cancelled["owner_person_id"],))
            await post_dm(ctx, person, notice, None, "ask_agent_cancel", cancelled["id"])
    except Exception:
        pass


async def sync_card(ctx, conn, ask, *, force=False):
    if await asks.is_board_ask(conn, ask):
        from illo.board import acl

        thread = await acl.thread_access(conn, await board.ask_thread_id(conn, ask["id"]))
        owner = await one(conn, "SELECT * FROM people WHERE id=%s", (ask["owner_person_id"],))
        if not thread or not await acl.recipient_ok(conn, thread, owner):
            return
        escalation = await one(conn, "SELECT recipient_slack_user FROM board_escalations WHERE ask_id=%s",
                               (ask["id"],))
        if not ask["slack_ts"] or not escalation or escalation["recipient_slack_user"] != owner["slack_id"]:
            return
    if not ctx.slack_client:
        await sensors.error(
            conn, "asks:slack", "Slack is not connected. Ask cards wait in the ledger."
        )
        return
    data = await ledger.card_data(conn, ask)
    if (
        data["lane"]
        and data["lane"]["visibility"] == "private"
        and data["lane"]["owner_person_id"] != ask["owner_person_id"]
    ):
        await sensors.error(
            conn,
            "asks:owner",
            "A private lane and its ask have different owners. The card stays unsent.",
        )
        return
    if not data["owner"]:
        await sensors.error(conn, "asks:owner", "An ask owner is missing or inactive.")
        return
    await prepare_card(ctx, conn, data)
    blocks = cards.ask_card(data)
    digest = cards.digest(blocks)
    sent = {"channel": ask["slack_channel"], "ts": ask["slack_ts"]}
    if ask["slack_ts"]:
        if force or ask["card_digest"] != digest:
            with private_http_logs():
                await ctx.slack_client.chat_update(
                    channel=ask["slack_channel"],
                    ts=ask["slack_ts"],
                    text=cards.fallback(data),
                    blocks=blocks,
                )
    elif ask["state"] == "open":
        sent = await post_dm(ctx, data["owner"], cards.fallback(data), blocks, "ask", ask["id"])
    else:
        return
    if sent:
        await ledger.save_ask_card(conn, ask["id"], sent, digest)
        await sensors.ok(conn, "asks:slack")


async def refresh_ask(ctx, ask_id, *, force=False):
    async with ctx.pool.connection() as conn:
        ask = await ledger.lock_ask(conn, ask_id)
        if ask:
            await sync_card(ctx, conn, ask, force=force)


async def tick(ctx, *, force=False):
    async with ctx.pool.connection() as conn:
        await ledger.close_stale(conn)
        await ledger.expire(conn)
    try:
        await evidence.check_done_evidence(ctx)
    except Exception:
        log.error("Could not check completion evidence for open asks")
    async with ctx.pool.connection() as conn:
        ids = await ledger.asks_to_check(conn)
    for row in ids:
        try:
            async with ctx.pool.connection() as conn:
                ask = await ledger.lock_ask(conn, row["id"])
                if ask["state"] == "open" and not await asks.is_board_ask(conn, ask):
                    ask = await ledger.route(conn, ask, ctx.workspace.config.default_owner)
                    rule = await rules.match_ask(conn, ask) if await is_live(conn, ask) else None
                    if rule:
                        ask = await asks.answer_with_rule(conn, ask["id"], rule["id"]) or ask
                ask = await ledger.lock_ask(conn, row["id"])
                await sync_card(ctx, conn, ask, force=force)
        except Exception:
            log.error("Could not refresh ask %s", row["id"])
            async with ctx.pool.connection() as conn:
                await sensors.error(conn, "asks:slack", "An ask card could not be sent or updated.")
    async with ctx.pool.connection() as conn:
        await ledger.record_decisions(conn)


async def open_asks_summary(person, ctx=None):
    """Accept a loaded snapshot, or load one for a prompt caller with a context."""
    rows = person.get("asks", [])
    if ctx is not None:
        async with ctx.pool.connection() as conn:
            rows = await asks.list_open(
                conn, owner_person_id=person["id"], principal=f"person:{person['key']}"
            )
    if not rows:
        return "You have no open asks."
    return f"You have {len(rows)} open asks:\n" + "\n".join(
        f"- {row['question']} (ask {row['id']})" for row in rows
    )


async def is_live(conn, ask):
    """Close source asks before a click can answer a finished lane."""
    if ask["state"] != "open":
        return False
    if ask["expires_at"] and ask["expires_at"] <= datetime.now(UTC):
        await ledger.expire_ask(conn, ask["id"])
        return False
    if ask["source_ref"] and ask["lane_id"]:
        # Lock the source state while the answer commits.
        lane = await ledger.lock_lane_state(conn, ask["lane_id"])
        if lane and (lane["state"] in {"done", "failed"} or lane["closed_at"]):
            await asks.cancel(conn, ask["id"])
            return False
    return True


async def prepare_card(ctx, conn, data):
    data['page_url'] = None
    if pages.enabled(ctx):
        destination = (await pages.person_path(conn, ctx.workspace, data['owner'], data['id'], ask=True)
                       if data.get('owner') else f"/web/a/{data['id']}")
        data['page_url'] = pages.base_url(ctx) + destination
    if await asks.is_board_ask(conn, data):
        from illo.board.policy import board_pages_ready

        thread_id = await board.ask_thread_id(conn, data["id"])
        data["board_card"] = True
        use_ask_page = bool(data.get("blocks") and not await asks.is_board_native(conn, data) and pages.enabled(ctx))
        if use_ask_page:
            data["page_action"] = f"web-open-ask:{data['id']}"
        else:
            has_page = board_pages_ready(ctx) and thread_id is not None
            data["page_url"] = pages.base_url(ctx) + f"/web/board/t/{thread_id}" if has_page else None
            data["page_action"] = f"web-open-board:{thread_id}" if has_page else None
    requester = data.get('requester') or {}
    data['full_proof'] = not pages.enabled(ctx) and requester.get('scopes') == ['agent']
    if data['full_proof'] and data.get('owner'):
        data['saved_items'] = await proof.saved_items(conn, data['proof'], 'person:' + data['owner']['key'])
    return data


async def answer(conn, ask_id, person_id, *, option=None, text=None, workspace=None, delegated_by=None):
    """All direct person answers lock the ask and write the same decision."""
    from illo.board.asks import can_answer, on_answer

    ask = await board.lock_for_ask(conn, ask_id)
    owner = await one(conn, 'SELECT id FROM people WHERE id=%s AND active FOR SHARE', (person_id,))
    if not ask or not owner or ask['owner_person_id'] != person_id or not await is_live(conn, ask):
        return None
    if not await can_answer(conn, ask, person_id):
        return None
    if option is None and not (text and text.strip()):
        return None
    async with conn.transaction():
        answered = await asks.answer(conn, ask_id, person_id=person_id, option=option, text=text)
        if answered:
            from illo.board import doors

            post_id = await board.record_decision(
                conn, answered, workspace=workspace, delegated_by=delegated_by
            )
            await ledger.decision(conn, answered)
            post_id = await on_answer(
                conn, answered, workspace=workspace, delegated_by=delegated_by
            ) or post_id
            scout_finding = await doors.sync_scout_finding_answer(conn, answered)
            if post_id is not None:
                answered = {**answered, "board_post_id": post_id}
            if scout_finding is not None:
                answered = {**answered, "scout_task_finding": scout_finding}
        return answered


async def reassign_ask(
    app,
    conn,
    *,
    ask_id: int,
    actor_person_id: int | None,
    new_owner: dict,
    principal: str,
    commit_before_slack: bool = False,
) -> dict:
    """Reassign an open ask (and any linked board escalation) to `new_owner`."""
    from illo.board import doors

    board_info = None
    old_channel = None
    old_ts = None
    is_board = False
    async with conn.transaction():
        ask = await board.lock_for_ask(conn, ask_id)
        if not ask or not await is_live(conn, ask):
            raise ValueError("The ask is no longer open.")
        if actor_person_id not in {ask["owner_person_id"], ask["requester_person_id"]}:
            raise Refusal("Only the current owner or requester can reassign this ask.")
        caller = await one(conn, "SELECT * FROM people WHERE id=%s AND active", (actor_person_id,))
        if not caller:
            raise Refusal("Caller is inactive.")
        if new_owner["id"] == ask["owner_person_id"]:
            return {
                "reassigned": False,
                "ask_id": ask["id"],
                "owner": new_owner["key"],
                "reason": "already_owner",
            }
        if ask["lane_id"]:
            lane = await lanes.get(conn, ask["lane_id"], principal=principal)
            if not lane or (
                lane["visibility"] == "private" and lane["owner_person_id"] != new_owner["id"]
            ):
                raise ValueError("The lane is not visible to the new owner.")
        await ensure_saved_visible(
            conn,
            ask.get("proof") or {},
            principal=principal,
            requester_person_id=actor_person_id,
            targets=[new_owner],
            share_saved=False,
        )
        old_owner_id = ask["owner_person_id"]
        old_channel, old_ts = ask.get("slack_channel"), ask.get("slack_ts")
        is_board = await asks.is_board_ask(conn, ask)
        if is_board:
            board_info = await doors.reassign_board_ask(
                conn,
                app.workspace,
                ask,
                old_owner_id=old_owner_id,
                new_owner=new_owner,
                caller=caller,
                slack_connected=bool(app.slack_client),
            )
        updated = await asks.reassign(conn, ask["id"], new_owner_id=new_owner["id"])
        if not updated:
            raise ValueError("The ask is no longer open.")
    if commit_before_slack:
        await conn.commit()
    if app.slack_client and old_channel and old_ts:
        notice = f"Reassigned to {new_owner['name']}."
        try:
            await app.slack_client.chat_update(
                channel=old_channel,
                ts=old_ts,
                text=notice,
                blocks=[cards.section(f"Reassigned to *{cards.escape(new_owner['name'])}*.")],
            )
        except Exception:
            pass
    if not is_board and app.slack_client:
        try:
            if commit_before_slack:
                async with conn.transaction():
                    await sync_card(app, conn, updated)
                await conn.commit()
            else:
                await sync_card(app, conn, updated)
        except Exception:
            pass
    result = {
        "reassigned": True,
        "ask_id": updated["id"],
        "owner": new_owner["key"],
    }
    if board_info:
        result["thread_id"] = board_info["thread_id"]
    return result


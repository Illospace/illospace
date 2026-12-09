"""Send task questions and returned work after the task transaction commits."""

from collections import Counter
from uuid import NAMESPACE_URL, uuid5

from psycopg.types.json import Jsonb

from illo.asks.cards import button, escape, section, task_return_card
from illo.channels.slack.access import channel_private
from illo.channels.slack.channels import ChannelLookupError, resolve_channel
from illo.channels.slack.formatting import mrkdwn
from illo.db import all_rows, one
from illo.ledger import audit, kv, people, sensors
from illo.ledger import tasks as ledger
from illo.tasks.pages.markdown import _visible
from illo.tasks.release import in_window
from illo.tools._format import data_text, json_text


def title_link(ctx, row):
    if ctx.workspace.config.pages.enabled:
        from illo.tasks.pages import url

        return "<" + escape(row.get("page_url") or url(ctx, row["id"])) + "|" + escape(row["title"]) + ">"
    return escape(row["title"])


def notice(ctx, row, text):
    """Give the text of a notice. With pages on, add the page link and the button that signs in the browser."""
    if not ctx.workspace.config.pages.enabled:
        return {"text": text}
    text += "\n" + title_link(ctx, row)
    if len(text) > 3000:
        # A section holds 3,000 characters. A long question stays whole as plain text, with the link and no button.
        return {"text": text}
    return {"text": text, "blocks": [section(text), {"type": "actions", "elements": [
        button("Open the page", f"web-open:{row['id']}")]}]}


def state_label(state):
    return {"todo": "to do", "working": "in work", "review": "in review",
            "done": "done", "cancelled": "cancelled"}[state]


def agent_message(event):
    # Escape source text before the helper makes Slack links.
    text = mrkdwn(escape(_visible(event["text"])))
    if len(text) > 600:
        cut = 600
        # Keep a converted Markdown link whole at the cut.
        opening = text.rfind("<", 0, cut)
        if opening > text.rfind(">", 0, cut):
            cut = opening
        text = text[:cut] + "…"
        if url := event["data"].get("url"):
            text += f" <{escape(url)}|Read the rest>"
    return text


async def holder_name(ctx, conn, ref):
    if not ref:
        return "No holder"
    kind, _, key = ref.partition(":")
    if kind == "person":
        person = await people.get(conn, key)
        return person["name"] if person else key
    agent = next((a for a in ctx.workspace.agents if a.key == key), None)
    return agent.name if agent else key


def message_id(kind, task_id, event_id=0):
    return str(uuid5(NAMESPACE_URL, f"illo:task:{kind}:{task_id}:{event_id}"))


async def _channel(ctx, conn, row, entry, person):
    if row["visibility"] == "team" and entry.slack_channel:
        channel = await resolve_channel(ctx, entry.slack_channel, conn=conn)
        if channel.mode != "off" and not await channel_private(ctx, channel.id, conn=conn):
            return channel.id
    if not person or not person["slack_id"]:
        raise ValueError("The task needs a person with Slack access.")
    response = await ctx.slack_client.conversations_open(users=person["slack_id"])
    return response["channel"]["id"]


async def _state(conn, task_id: int) -> dict:
    return await one(conn, "SELECT * FROM task_slack_state WHERE task_id=%s", (task_id,)) or {
        "task_id": task_id,
        "pending_event_id": None,
        "sent_event_id": 0,
        "root_text": None,
        "dm_owner_key": None,
        "card": None,
        "channel_notified": False,
    }


async def _set_field(conn, task_id: int, column: str, value) -> None:
    if column not in {"sent_event_id", "root_text", "dm_owner_key", "card", "channel_notified"}:
        raise ValueError(f"Unknown task_slack_state column: {column}")
    encoded = Jsonb(value) if column == "card" else value
    await conn.execute(
        f"""INSERT INTO task_slack_state (task_id, {column}) VALUES (%s, %s)
        ON CONFLICT (task_id) DO UPDATE SET {column} = EXCLUDED.{column}""",
        (task_id, encoded),
    )


async def _clear_pending(conn, task_id: int, pending_event_id: int | None) -> None:
    await conn.execute(
        "UPDATE task_slack_state SET pending_event_id=NULL WHERE task_id=%s AND pending_event_id IS NOT DISTINCT FROM %s",
        (task_id, pending_event_id),
    )


async def _thread(ctx, conn, row, entry, person):
    if row["slack_channel"] and row["slack_ts"]:
        # Recheck a configured channel before any later post.
        if not row["slack_channel"].startswith("D") and await channel_private(ctx, row["slack_channel"], conn=conn):
            raise ValueError("The task channel is now private.")
        return row
    channel = await _channel(ctx, conn, row, entry, person)
    text = ("Task: " + title_link(ctx, row) + " · " + escape(entry.name) + " · "
            + escape(await holder_name(ctx, conn, row["holder"])) + " · " + escape(state_label(row["state"])))
    sent = await ctx.slack_client.chat_postMessage(channel=channel, text=text,
        unfurl_links=False, client_msg_id=message_id("root", row["id"]))
    row.update(await one(conn, "UPDATE tasks SET slack_channel=%s,slack_ts=%s WHERE id=%s RETURNING *",
                         (channel, sent["ts"], row["id"])))
    await kv.set(conn, f"slack:thread:{channel}:{sent['ts']}", True)
    if channel.startswith("D"):
        await _set_field(conn, row["id"], "dm_owner_key", person["key"])
    return row


async def _recipient_channel(ctx, conn, row, person):
    if row["slack_channel"].startswith("D") and person and (
        (await _state(conn, row["id"]))["dm_owner_key"] != person["key"]
    ):
        opened = await ctx.slack_client.conversations_open(users=person["slack_id"])
        return opened["channel"]["id"]
    return row["slack_channel"]


async def _thread_task(conn, channel, thread):
    row = await one(conn, "SELECT id FROM tasks WHERE slack_channel=%s AND slack_ts=%s", (channel, thread))
    if row:
        return row
    card = await one(
        conn,
        "SELECT task_id AS id FROM task_slack_state WHERE card->>'channel'=%s AND card->>'ts'=%s",
        (channel, thread),
    )
    return card if card else None


HOLD_FOR_PAGE = 360
PAGE_SHOWS = "The work came back. The task page shows it."


async def _look(conn, task_id, returned):
    """Give what Illo's look at the returned work said, if that look has ended with a message."""
    return await one(conn, """SELECT * FROM task_events WHERE task_id=%s AND id>%s AND kind IN ('message','reminded')
        AND data->>'source'='wait_check' ORDER BY id DESC LIMIT 1""", (task_id, returned["id"]))


async def _page_comes(ctx, conn, row, returned):
    """Say if the review card must wait: Illo's look at the returned work fills the task page first.

    The wait ends when the look has a result, when its run ends, or after `HOLD_FOR_PAGE` seconds.
    """
    config = ctx.workspace.config
    if not (config.pages.enabled and config.tasks.wait_check and config.deep.enabled
            and row["visibility"] != "private" and row["state"] == "review"):
        return False
    waited = await one(conn, """SELECT clock_timestamp()-%s > make_interval(secs=>%s) AS long,
        (SELECT state FROM deep_runs WHERE kind='check' AND context->'wait'->>'task_id'=%s
           AND context->'wait'->>'round'='-1' AND created_at>=%s ORDER BY id DESC LIMIT 1) AS run""",
        (returned["at"], HOLD_FOR_PAGE, str(row["id"]), returned["at"]))
    if waited["long"] or waited["run"] in {"done", "failed", "cancelled"}:
        return False
    return not await _look(conn, row["id"], returned)


async def _returned_words(conn, task_id, returned):
    """Give the holder's last message before a return signal. It says what came back."""
    if returned["data"].get("source") == "wait_check":
        return escape(returned["data"]["detail"])
    if returned["actor"] != "code":
        # A holder that returns the work itself writes the return text.
        return None
    said = await one(conn, """SELECT * FROM task_events WHERE task_id=%s AND kind='message'
        AND actor LIKE 'agent:%%' AND id<%s AND id>coalesce((SELECT max(id) FROM task_events
            WHERE task_id=%s AND id<%s AND kind IN ('handed','reopened','returned')),0)
        ORDER BY id DESC LIMIT 1""", (task_id, returned["id"], task_id, returned["id"]))
    return (agent_message(said) or None) if said else None


async def _send(ctx, conn, task_id, reminder_counts=None):
    # This separate connection can see only committed task changes.
    await conn.execute("SELECT pg_advisory_xact_lock(12000002)")
    state = await _state(conn, task_id)
    pending_version = state["pending_event_id"]
    row = await one(conn, "SELECT * FROM tasks WHERE id=%s", (task_id,))
    if not row:
        await _clear_pending(conn, task_id, pending_version)
        return
    entry = next((entry for entry in ctx.workspace.lists if entry.key == row["list_key"]), None)
    if not entry:
        raise ValueError("The task list is missing.")
    cursor = state["sent_event_id"] or 0
    events = await all_rows(conn, "SELECT * FROM task_events WHERE task_id=%s AND id>%s ORDER BY id", (task_id, cursor))
    target = row["waits_for"] if (row["waits_for"] or "").startswith("person:") else None
    if row["visibility"] == "private":
        person = await one(conn, "SELECT * FROM people WHERE id=%s AND active", (row["owner_person_id"],))
    else:
        ref = target or await ledger.reviewer(conn, ctx.workspace, row)
        person = await people.get(conn, ref[7:]) if ref else None
    came_back = next((e for e in reversed(events) if e["kind"] == "returned"), None)
    if came_back and await _page_comes(ctx, conn, row, came_back):
        # Not an error: the pending marker stays. One message then opens the page with the work on it.
        return True
    from illo.routines.watches import watch_disposition

    disposition = await watch_disposition(conn, row, events)
    if disposition == "hold":
        # Wait for Illo's follow-up watch to wake up; mechanical Slack card stays ready as fallback.
        return True
    if disposition == "handled" and not state["card"]:
        if events:
            await _set_field(conn, task_id, "sent_event_id", events[-1]["id"])
        await _clear_pending(conn, task_id, pending_version)
        return
    reminder = next((e for e in reversed(events) if e["kind"] == "reminded"
                     and e["data"].get("to") == target), None)
    if reminder and (not in_window(ctx.workspace, person) or
                     (reminder_counts is not None and reminder_counts[target] >= 5)):
        # Not an error: the pending marker stays, and a later tick sends the reminder.
        return
    # The thread starts only when the task needs a person: a question, work waiting for review,
    # or a hand-over from someone else. Auto-completed work and reads never start a channel thread.
    handed = [e for e in events if e["kind"] == "handed" and target
              and e["data"].get("holder") == target and e["actor"] != target]
    needs_thread = handed or any(
        (e["kind"] == "question" and not e["data"].get("routed_to_board"))
        or (e["kind"] == "returned" and row["state"] == "review")
        or (e["kind"] == "wake_failed" and e["data"].get("final"))
        or e["data"].get("escalated") or e["data"].get("notify") for e in events) or (
        row["state"] == "review" and target)
    if not row["slack_ts"] and not needs_thread and not reminder:
        if events:
            await _set_field(conn, task_id, "sent_event_id", events[-1]["id"])
        await _clear_pending(conn, task_id, pending_version)
        return
    if ctx.workspace.config.pages.enabled:
        from illo.tasks.pages import base_url, person_path, url

        row["page_url"] = (base_url(ctx) + await person_path(conn, ctx.workspace, person, row['id'])
                           if person else url(ctx, row['id']))
    if not row["slack_ts"] and not needs_thread and reminder and row["visibility"] == "team" and entry.slack_channel:
        # Personal reminders must not open a new root thread in a shared team channel.
        if not person or not person["slack_id"]:
            raise ValueError("The task needs a person with Slack access.")
        opened = await ctx.slack_client.conversations_open(users=person["slack_id"])
        prefix = f"Task {task_id}: " if ctx.workspace.config.pages.enabled else f"Task {task_id} ({escape(row['title'])}): "
        await ctx.slack_client.chat_postMessage(
            channel=opened["channel"]["id"],
            **notice(ctx, row, prefix + escape(reminder["text"])),
            client_msg_id=message_id("reminded-dm", task_id, reminder["id"]),
        )
        if reminder_counts is not None:
            reminder_counts[target] += 1
        if events:
            await _set_field(conn, task_id, "sent_event_id", events[-1]["id"])
        await _clear_pending(conn, task_id, pending_version)
        return
    row = await _thread(ctx, conn, row, entry, person)
    root_text = ("Task: " + title_link(ctx, row) + " · " + escape(entry.name) + " · "
                 + escape(await holder_name(ctx, conn, row["holder"])) + " · " + escape(state_label(row["state"])))
    if state["root_text"] != root_text:
        await ctx.slack_client.chat_update(channel=row["slack_channel"], ts=row["slack_ts"], text=root_text)
        await _set_field(conn, task_id, "root_text", root_text)
    mention = f"<@{person['slack_id']}> " if person and person["slack_id"] else ""
    card = state["card"]
    returned = next((e for e in reversed(events) if e["kind"] == "returned"), None)
    for event in events:
        if event["kind"] in {"reminded", "wake_failed"} or event["data"].get("escalated") or event["data"].get("notify"):
            if event["kind"] == "reminded" and event is not reminder:
                continue
            if event["kind"] == "wake_failed" and not event["data"].get("final"):
                continue
            text = event["text"]
            name = await holder_name(ctx, conn, event["data"].get("holder") or row["holder"])
            if event["kind"] == "wake_failed":
                text = wake_failure_text(name, row["id"], text, event["data"].get("guidance"))
            elif event["data"].get("escalated"):
                text += f" Holder: {name}. Silence: {event['data']['hours']} hours. Illo tried {event['data']['restarts']} restarts."
            await ctx.slack_client.chat_postMessage(channel=row["slack_channel"], thread_ts=row["slack_ts"],
                **notice(ctx, row, mention + escape(text)), client_msg_id=message_id(event["kind"], task_id, event["id"]))
            direct = await _recipient_channel(ctx, conn, row, person)
            if direct != row["slack_channel"]:
                await ctx.slack_client.chat_postMessage(channel=direct, **notice(ctx, row, mention + f"Task {task_id}: " + escape(text)),
                    client_msg_id=message_id("notice-" + event["kind"], task_id, event["id"]))
        elif event["kind"] == "question":
            if event["data"].get("routed_to_board"):
                continue
            asked = await people.get(conn, event["data"].get("to", "")[7:])
            prefix = f"<@{asked['slack_id']}> " if asked and asked["slack_id"] else mention
            await ctx.slack_client.chat_postMessage(channel=row["slack_channel"], thread_ts=row["slack_ts"],
                text=prefix + escape(event["text"]), client_msg_id=message_id("question", task_id, event["id"]))
            if asked:
                direct = await _recipient_channel(ctx, conn, row, asked)
                if direct != row["slack_channel"]:
                    await ctx.slack_client.chat_postMessage(channel=direct,
                        text=f"Task {task_id}: " + escape(row["title"]) + "\n" + escape(event["text"])
                             + f"\nReply with task {task_id} and your answer.",
                        client_msg_id=message_id("question-notice", task_id, event["id"]))
        elif event in handed and event is handed[-1]:
            await ctx.slack_client.chat_postMessage(channel=row["slack_channel"], thread_ts=row["slack_ts"],
                text=mention + "You hold this task now.", client_msg_id=message_id("handed", task_id, event["id"]))
        elif event["kind"] == "message" and event["actor"].startswith("agent:") and not returned:
            # A comment that holds only a hidden marker has no text to send.
            if text := agent_message(event):
                await ctx.slack_client.chat_postMessage(channel=row["slack_channel"], thread_ts=row["slack_ts"],
                    text=text, client_msg_id=message_id("message", task_id, event["id"]))
    message = returned["text"] if returned else "All pieces are done. Confirm the whole task."
    detail = await _returned_words(conn, task_id, returned) if returned else None
    look = await _look(conn, task_id, returned) if returned and row.get("page_url") else None
    if look:
        # Illo read the work and put it on the page. Its words say what to review. The holder's own
        # message, with its file links, is on the page.
        message, detail = PAGE_SHOWS, escape(look["text"])
    if row["state"] == "review" and (returned or not card):
        if card:
            await ctx.slack_client.chat_update(channel=card.get("channel", row["slack_channel"]), ts=card["ts"],
                text="The holder returned a newer result.",
                blocks=task_return_card(row, card["message"], [], final="The holder returned a newer result.",
                                        detail=card.get("detail")))
        proof = await ledger.proof(conn, ctx.workspace, row, ctx)
        blocks = task_return_card(row, message, proof, detail=detail)
        delivery_channel = await _recipient_channel(ctx, conn, row, person)
        if delivery_channel != row["slack_channel"]:
            await ctx.slack_client.chat_postMessage(channel=row["slack_channel"], thread_ts=row["slack_ts"],
                text="Returned: " + title_link(ctx, row) + ". The review card waits in the reviewer's DM.",
                client_msg_id=message_id("review-notice", task_id, returned["id"] if returned else events[-1]["id"]))
        sent = await ctx.slack_client.chat_postMessage(channel=delivery_channel,
            **({"thread_ts": row["slack_ts"]} if delivery_channel == row["slack_channel"] else {}),
            text=mention + f"Task {task_id}. Returned: " + title_link(ctx, row), blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": mention or " "}}, *blocks],
            client_msg_id=message_id("returned", task_id, returned["id"] if returned else events[-1]["id"]))
        card = {"ts": sent["ts"], "message": message, "detail": detail, "channel": delivery_channel,
                "thread": row["slack_ts"] if delivery_channel == row["slack_channel"] else sent["ts"],
                "return": returned["id"] if returned else None, "looked": bool(look)}
        await _set_field(conn, task_id, "card", card)
    elif card:
        late = (await _look(conn, task_id, {"id": card["return"]})
                if row["state"] == "review" and row.get("page_url") and card.get("return") and not card.get("looked")
                else None)
        if late:
            # The look ended after the card went out. Put its words on the card, and say that the page is ready.
            card = {**card, "message": PAGE_SHOWS, "detail": escape(late["text"]), "looked": True}
            await _set_field(conn, task_id, "card", card)
            await ctx.slack_client.chat_postMessage(channel=card.get("channel", row["slack_channel"]),
                thread_ts=card.get("thread", row["slack_ts"]),
                **notice(ctx, row, mention + "The task page now shows the returned work."),
                client_msg_id=message_id("page-ready", task_id, late["id"]))
        if returned:
            # A newer return closed before this delivery. The card must show that return, not the old one.
            card = {**card, "message": message, "detail": detail}
            await _set_field(conn, task_id, "card", card)
        proof = await ledger.proof(conn, ctx.workspace, row, ctx)
        final = None if row["state"] == "review" else ("Done." if row["state"] == "done" else "Sent back." if row["state"] in {"todo", "working"} else "Cancelled.")
        await ctx.slack_client.chat_update(channel=card.get("channel", row["slack_channel"]), ts=card["ts"],
            text=title_link(ctx, row) + " · " + state_label(row["state"]),
            blocks=task_return_card(row, card["message"], proof, final=final, detail=card.get("detail")))
    if reminder and reminder_counts is not None:
        reminder_counts[target] += 1
    if events:
        await _set_field(conn, task_id, "sent_event_id", events[-1]["id"])
    await _clear_pending(conn, task_id, pending_version)


async def tick(ctx):
    if not ctx.slack_client:
        return
    async with ctx.pool.connection() as conn:
        pending = await all_rows(
            conn,
            "SELECT task_id FROM task_slack_state WHERE pending_event_id IS NOT NULL ORDER BY task_id LIMIT 200",
        )
    reminder_counts = Counter()
    sent = 0
    for value in pending:
        if sent >= 50:
            break
        task_id = value["task_id"]
        try:
            async with ctx.pool.connection() as conn:
                # A card that waits for its page costs one read. It must not take a place from another task.
                sent += not await _send(ctx, conn, task_id, reminder_counts)
                await sensors.ok(conn, "tasks:slack")
        except ChannelLookupError as exc:
            async with ctx.pool.connection() as conn:
                await sensors.error(conn, "slack:channel-name", str(exc))
                await sensors.error(conn, "tasks:slack", str(exc))
                row = await one(conn, "SELECT created_by,list_key FROM tasks WHERE id=%s", (task_id,))
                state = await _state(conn, task_id)
                if row and row["created_by"].startswith("person:") and not state["channel_notified"]:
                    person = await people.get(conn, row["created_by"][7:])
                    if person and person["slack_id"]:
                        try:
                            opened = await ctx.slack_client.conversations_open(users=person["slack_id"])
                            await ctx.slack_client.chat_postMessage(channel=opened["channel"]["id"], text=str(exc))
                        except Exception:
                            pass
                        else:
                            await _set_field(conn, task_id, "channel_notified", True)
        except Exception:
            async with ctx.pool.connection() as conn:
                await sensors.error(conn, "tasks:slack", "A task message waits for a Slack retry.")


async def _can_review(conn, workspace, row, person):
    ref = "person:" + person["key"]
    return person["active"] and (person["role"] == "owner" or ref == await ledger.reviewer(conn, workspace, row))


async def handle(ctx, person, action):
    parts = action.get("action_id", "").split(":")
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in {"done", "back"}:
        return
    task_id, operation = int(parts[1]), parts[2]
    viewer = ledger.Viewer(person["key"], "person:" + person["key"], human=True)
    notice = None
    async with ctx.pool.connection() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(12000001)")
        row = await ledger.get(conn, task_id, viewer=viewer, lock=True)
        card = (await _state(conn, task_id))["card"]
        if not row or row["state"] != "review" or not card or not await _can_review(conn, ctx.workspace, row, person):
            return
        if action.get("channel") != card.get("channel", row["slack_channel"]) or action.get("message_ts") != card["ts"]:
            return
        if not row["slack_channel"].startswith("D") and await channel_private(ctx, row["slack_channel"], conn=conn):
            return
        try:
            if operation == "done":
                await ledger.done(conn, task_id, workspace=ctx.workspace, viewer=viewer, ctx=ctx)
            else:
                await kv.set(conn, f"task:back:{task_id}:{person['id']}", card["ts"])
                notice = "Reply in this thread with one line that says why the task needs more work."
        except ledger.TaskError as exc:
            notice = str(exc)
        await audit.write(conn, principal=viewer.actor, tool="task_" + operation,
                          args={"id": task_id}, decision="deny" if notice and operation == "done" else "allow",
                          reason=notice or "The person acts on the task card.", target=f"task {task_id}")
    if notice:
        await ctx.slack_client.chat_postMessage(channel=card.get("channel", row["slack_channel"]),
            thread_ts=card.get("thread", row["slack_ts"]), text=notice)
    await tick(ctx)


async def claim_back(ctx, event, authority):
    if event.channel != "slack" or authority.tainted:
        return None
    async with ctx.pool.connection() as conn:
        person = await people.by_slack_id(conn, event.sender)
        if not person:
            return None
        row = await _thread_task(conn, event.payload.get("channel_id"), event.payload.get("thread_ts") or event.reply_to)
        if not row or not await kv.get(conn, f"task:back:{row['id']}:{person['id']}"):
            return None
        viewer = ledger.Viewer(person["key"], "person:" + person["key"], human=True)
        task = await ledger.get(conn, row["id"], viewer=viewer)
        card = (await _state(conn, row["id"]))["card"]
        pending = await kv.get(conn, f"task:back:{row['id']}:{person['id']}")
        if not task or task["state"] != "review" or not card or pending != card["ts"] or not await _can_review(conn, ctx.workspace, task, person):
            return None
        if not event.text.strip():
            return "Give one line that says why the task needs more work."
        await ledger.reopen(conn, task["id"], workspace=ctx.workspace, viewer=viewer, reason=event.text)
        await kv.delete(conn, f"task:back:{row['id']}:{person['id']}")
        await audit.write(conn, principal=viewer.actor, tool="task_reopen", args={"id": row["id"]},
                          decision="allow", reason="The reviewer sends the task back.", target=f"task {row['id']}")
    await tick(ctx)
    return "The task goes back to its holder."


async def context(ctx, event):
    if event.payload.get("bot") or event.payload.get("outside_workspace"):
        return None
    async with ctx.pool.connection() as conn:
        person = await people.by_slack_id(conn, event.sender)
        if not person:
            return None
        viewer = ledger.Viewer(person["key"], "person:" + person["key"], human=True,
                               team_only=not event.payload["channel_id"].startswith("D"))
        ref = await _thread_task(conn, event.payload["channel_id"], event.payload.get("thread_ts") or event.reply_to)
        row = await ledger.get(conn, ref["id"], viewer=viewer) if ref else None
        if not row:
            return None
        marker = f"task:message:{event.external_id}"
        if not await kv.get(conn, marker):
            await ledger.post(conn, row["id"], workspace=ctx.workspace, viewer=viewer, text=event.text)
            await kv.set(conn, marker, True)
        row = await ledger.get(conn, row["id"], viewer=viewer)
        value = {key: row[key] for key in ("id", "title", "list_key", "holder", "state", "waits_for")}
        value["events"] = [{key: (entry[key][:200] if key == "text" else entry[key])
                            for key in ("actor", "kind", "text")}
                           for entry in await ledger.events(conn, row["id"], viewer=viewer, limit=10)]
        return data_text("task-context", json_text(value))


async def setup(ctx):
    ctx.slack_actions.register("task:", handle)
    ctx.gateway.register_claim(claim_back)

    async def check_tasks():
        await tick(ctx)

    ctx.every(2, check_tasks)


def wake_failure_text(name, task_id, reason, guidance=None):
    detail = guidance or reason + " Try again, or tell me another holder."
    return f"I could not start {name} on task #{task_id}. {detail}"

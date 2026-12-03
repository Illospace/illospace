"""Ledger queries for cards, routing, and the decision log."""

from datetime import datetime

from illo.db import Connection, all_rows, one
from illo.ledger import asks, items


async def route(conn: Connection, ask, default_owner):
    """Keep an explicit owner. Otherwise use area, lane, token, then default."""
    if ask["owner_person_id"]:
        return ask
    owner = None
    area = ask.get("area") or ask["proof"].get("area")
    if area and ask["kind"] in {"action", "decision"}:
        owner = await one(
            conn,
            "SELECT id FROM people WHERE active AND %s=ANY(areas) ORDER BY key LIMIT 1",
            (area,),
        )
    if not owner and ask["lane_id"]:
        owner = await one(
            conn,
            "SELECT p.id FROM people p JOIN lanes l ON l.owner_person_id=p.id WHERE l.id=%s AND p.active",
            (ask["lane_id"],),
        )
    if not owner and ask["requester_token_id"]:
        owner = await one(
            conn,
            "SELECT p.id FROM people p JOIN tokens t ON t.person_id=p.id WHERE t.id=%s AND p.active",
            (ask["requester_token_id"],),
        )
    if not owner and ask["requester_person_id"]:
        owner = await one(
            conn, "SELECT id FROM people WHERE id=%s AND active", (ask["requester_person_id"],)
        )
    if not owner:
        owner = await one(conn, "SELECT id FROM people WHERE key=%s AND active", (default_owner,))
    if not owner:
        return ask
    # A private lane never sends its contents to another person through routing.
    lane = (
        await one(conn, "SELECT * FROM lanes WHERE id=%s", (ask["lane_id"],))
        if ask["lane_id"]
        else None
    )
    if lane and lane["visibility"] == "private" and owner["id"] != lane["owner_person_id"]:
        owner = {"id": lane["owner_person_id"]}
    return await one(
        conn, "UPDATE asks SET owner_person_id=%s WHERE id=%s RETURNING *", (owner["id"], ask["id"])
    )


async def card_data(conn: Connection, ask):
    row = dict(ask)
    row["lane"] = (
        await one(conn, "SELECT * FROM lanes WHERE id=%s", (ask["lane_id"],))
        if ask["lane_id"]
        else None
    )
    row["owner"] = await one(
        conn, "SELECT * FROM people WHERE id=%s AND active", (ask["owner_person_id"],)
    )
    row["requester"] = (
        await one(
            conn,
            "SELECT t.label,t.scopes,p.id AS person_id,p.name AS person_name,p.key AS person_key "
            "FROM tokens t JOIN people p ON p.id=t.person_id WHERE t.id=%s",
            (ask["requester_token_id"],),
        )
        if ask["requester_token_id"]
        else None
    )
    row["rule"] = (
        await one(conn, "SELECT * FROM rules WHERE id=%s", (ask["rule_id"],))
        if ask["rule_id"]
        else None
    )
    return row


async def close_stale(conn: Connection):
    """A source reference follows the lane's terminal state."""
    await conn.execute("""
        UPDATE asks a SET state='cancelled',cancelled_at=clock_timestamp() FROM lanes l WHERE a.lane_id=l.id
        AND a.source_ref IS NOT NULL AND a.state='open'
        AND (l.state IN ('done','failed') OR l.closed_at IS NOT NULL)
    """)


async def expire(conn: Connection):
    await asks.expire(conn)
    await conn.execute("""
        UPDATE drafts SET state='expired',decided_at=now()
        WHERE state='pending' AND created_at<=now()-interval '24 hours'
    """)


async def decision(conn: Connection, ask):
    """Upsert a complete decision. Preserve the lane's visibility."""
    data = await card_data(conn, ask)
    lane = data["lane"] or {}
    option = next((o["label"] for o in ask["options"] if o["id"] == ask["answer_option"]), "")
    owner = data["owner"] or {}
    body = "\n".join(
        [
            ask["question"],
            "Options:",
            *[f"{o['id']}: {o['label']}. {o.get('detail', '')}" for o in ask["options"]],
            f"Answer: {option} {ask['answer_text'] or ''}",
            f"Who: {owner.get('name', 'Unknown')}",
            f"When: {ask['answered_at'].isoformat()}",
            f"How: {ask['answered_via']}",
            f"Lane: {lane.get('title', '')}",
            *[str(link) for link in lane.get("links", [])],
        ]
    )
    return await items.upsert(
        conn,
        source_ref=f"ask:{ask['id']}",
        title=ask["question"],
        kind="decision",
        body=body,
        summary=f"{option} {ask['answer_text'] or ''}".strip(),
        owner_person_id=(lane.get("owner_person_id") or ask["owner_person_id"])
        if lane
        else (ask["requester_person_id"] or ask["owner_person_id"]),
        visibility=lane.get("visibility", "private"),
        links=lane.get("links", []),
        source_at=ask["answered_at"],
        meta={"ask_id": ask["id"], "via": ask["answered_via"], "rule_id": ask["rule_id"]},
    )


async def record_decisions(conn: Connection):
    for ask in await all_rows(
        conn,
        "SELECT a.* FROM asks a LEFT JOIN items i ON i.source_ref='ask:' || a.id WHERE a.state='answered' AND i.id IS NULL",
    ):
        await decision(conn, ask)
    for lane in await all_rows(
        conn,
        "SELECT l.* FROM lanes l LEFT JOIN items i ON i.source_ref='lane:' || l.id || ':end' WHERE l.end_summary IS NOT NULL AND l.state IN ('done','failed') AND i.id IS NULL",
    ):
        await items.upsert(
            conn,
            source_ref=f"lane:{lane['id']}:end",
            title=lane["title"],
            kind="lane_summary",
            body=lane["end_summary"],
            summary=lane["end_summary"],
            owner_person_id=lane["owner_person_id"],
            visibility=lane["visibility"],
            links=lane["links"],
            source_at=lane["closed_at"],
        )


async def digest_data(conn: Connection, person, now, workspace):
    """Use the same snapshot as the personal read tool."""
    from illo.ledger.digest_snapshot import build

    return await build(conn, person, now, workspace)


async def asks_to_check(conn: Connection):
    return await all_rows(
        conn,
        "SELECT id FROM asks WHERE state='open' OR (slack_ts IS NOT NULL AND (state IS DISTINCT FROM card_state OR delivery_state IS DISTINCT FROM card_delivery_state)) ORDER BY id",
    )


async def lock_ask(conn: Connection, ask_id):
    return await one(conn, "SELECT * FROM asks WHERE id=%s FOR UPDATE", (ask_id,))


async def save_ask_card(conn: Connection, ask_id, sent, card_digest):
    await conn.execute(
        "UPDATE asks SET slack_channel=%s,slack_ts=%s,card_digest=%s,card_sent_at=COALESCE(card_sent_at,now()),card_state=state,card_delivery_state=delivery_state WHERE id=%s",
        (sent["channel"], sent["ts"], card_digest, ask_id),
    )


async def await_text(conn: Connection, ask_id):
    await conn.execute("UPDATE asks SET awaiting_text=true WHERE id=%s AND state='open'", (ask_id,))


async def thread_ask(conn: Connection, person_id, channel, thread):
    from illo.ledger.board import lock_for_ask

    row = await one(conn, """SELECT id FROM asks WHERE owner_person_id=%s
        AND slack_channel=%s AND slack_ts=%s AND awaiting_text=true""", (person_id, channel, thread))
    if not row:
        return None
    ask = await lock_for_ask(conn, row["id"])
    return ask if (ask and ask["owner_person_id"] == person_id and ask["slack_channel"] == channel
                   and ask["slack_ts"] == thread and ask["awaiting_text"]) else None


async def due_asks(conn: Connection):
    return await all_rows(
        conn,
        """SELECT id FROM asks WHERE state='open' AND due_at<=now() AND reminded_at IS NULL
        AND slack_ts IS NOT NULL
        AND NOT COALESCE(starts_with(source_ref,'board:'),false)
        AND NOT EXISTS (SELECT 1 FROM board_posts WHERE ask_id=asks.id)
        AND NOT EXISTS (SELECT 1 FROM board_escalations WHERE ask_id=asks.id)
        ORDER BY id""",
    )


async def stale_no_lane_asks(conn: Connection):
    """Open asks with no lane, no due_at, and no looks-done evidence after 7 days."""
    return await all_rows(
        conn,
        f"""SELECT a.id FROM asks a
        WHERE a.state='open'
          AND a.lane_id IS NULL
          AND a.due_at IS NULL
          AND a.looks_done_at IS NULL
          AND a.reminded_at IS NULL
          AND a.slack_ts IS NOT NULL
          AND a.created_at <= now() - interval '7 days'
          AND (a.expires_at IS NULL OR a.expires_at > now())
          AND NOT {asks.BOARD_NATIVE_SQL}
        ORDER BY a.id""",
    )


async def open_no_lane_asks(conn: Connection):
    """Open asks with no lane that are eligible for done-evidence checks and re-verification."""
    return await all_rows(
        conn,
        """SELECT a.*, p.key AS owner_key, req.key AS requester_key
        FROM asks a
        LEFT JOIN people p ON p.id=a.owner_person_id AND p.active
        LEFT JOIN people req ON req.id=a.requester_person_id AND req.active
        WHERE a.state='open'
          AND a.lane_id IS NULL
          AND (a.expires_at IS NULL OR a.expires_at > now())
        ORDER BY a.id""",
    )


async def mark_reminded(conn: Connection, ask_id):
    await conn.execute("UPDATE asks SET reminded_at=now() WHERE id=%s", (ask_id,))


async def drafts_to_check(conn: Connection):
    return await all_rows(
        conn,
        "SELECT id FROM drafts WHERE state='pending' OR (slack_ts IS NOT NULL AND (state IS DISTINCT FROM card_state OR send_error IS DISTINCT FROM card_send_error)) ORDER BY id",
    )


async def lock_draft(conn: Connection, draft_id):
    draft = await one(conn, "SELECT * FROM drafts WHERE id=%s FOR UPDATE", (draft_id,))
    if draft and draft["kind"] == "asks_answer":
        args = draft["content"]["arguments"]
        ask = await one(conn, "SELECT * FROM asks WHERE id=%s", (args["id"],))
        if ask and ask["owner_person_id"] == draft["approver_person_id"]:
            option = next((o for o in ask["options"] if o["id"] == args["option"]), None)
            draft["answer_preview"] = {
                "question": ask["question"],
                "option": option,
                "text": args["text"],
            }
    return draft


async def draft_owner(conn: Connection, draft):
    return await one(
        conn, "SELECT * FROM people WHERE id=%s AND active", (draft["approver_person_id"],)
    )


async def requester_name(conn: Connection, person_id: int | None) -> str:
    row = await one(conn, "SELECT name FROM people WHERE id=%s", (person_id,))
    return row["name"] if row else "none"


async def save_draft_card(conn: Connection, draft_id, sent, card_digest):
    await conn.execute(
        "UPDATE drafts SET slack_channel=%s,slack_ts=%s,card_digest=%s,card_state=state,card_send_error=send_error WHERE id=%s",
        (sent["channel"], sent["ts"], card_digest, draft_id),
    )


async def draft_failed(conn: Connection, draft_id):
    await conn.execute(
        "UPDATE drafts SET send_error=true WHERE id=%s AND state='approved'", (draft_id,)
    )


async def record_digest_run(conn: Connection, key: str, when: datetime, status: str) -> None:
    """Keep the latest daily brief result."""
    await conn.execute(
        """INSERT INTO routine_state (key,last_run_at,last_status) VALUES (%s,%s,%s)
        ON CONFLICT (key) DO UPDATE SET last_run_at=EXCLUDED.last_run_at,last_status=EXCLUDED.last_status""",
        (key, when, status),
    )


async def digest_sent(conn: Connection, person_key, now):
    await record_digest_run(conn, f"digest:{person_key}", now, "ok")


async def digest_last_sent(conn: Connection, person_key):
    row = await one(
        conn, "SELECT last_run_at FROM routine_state WHERE key=%s", (f"digest:{person_key}",)
    )
    return row["last_run_at"] if row else None


async def stats(conn: Connection):
    return {
        "cards": await all_rows(conn, "SELECT * FROM ask_daily_stats ORDER BY day,person"),
        "rules": await all_rows(conn, "SELECT * FROM ask_rule_stats ORDER BY person"),
    }


async def lock_lane_state(conn: Connection, lane_id):
    return await one(conn, "SELECT state,closed_at FROM lanes WHERE id=%s FOR SHARE", (lane_id,))


async def expire_draft(conn: Connection, draft_id):
    await conn.execute(
        "UPDATE drafts SET state='expired',decided_at=now() WHERE id=%s AND state='pending' AND created_at<=now()-interval '24 hours'",
        (draft_id,),
    )


async def lock_digest(conn: Connection, person_key):
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (f"illo:digest:{person_key}",)
    )


async def expire_ask(conn: Connection, ask_id: int) -> None:
    await conn.execute(
        "UPDATE asks SET state='expired' WHERE id=%s AND state='open' AND expires_at<=now()",
        (ask_id,),
    )


PAGE_FROM = """FROM asks a JOIN people p ON p.id=%s AND p.active
    WHERE p.id IN (a.owner_person_id,a.requester_person_id)"""


async def page_search(conn, person_id, *, limit=30):
    """Use the page access rule for the open requests that this person must answer."""
    from illo.ledger import board

    return await all_rows(conn, f"""SELECT a.*,count(*) OVER () AS board_total,
        linked.id AS board_thread_id,linked.title AS board_thread_title
        FROM asks a JOIN people p ON p.id=%s AND p.active
        LEFT JOIN LATERAL (
            SELECT min(b.id) AS id,min(b.title) AS title,
                (count(*)=1 AND bool_and({board.visible_to('p.id')})) AS visible
            FROM board_threads b WHERE b.id IN (
                SELECT thread_id FROM board_posts WHERE ask_id=a.id
                UNION SELECT thread_id FROM board_escalations WHERE ask_id=a.id)
            HAVING count(*)>0
        ) linked ON true
        WHERE linked.visible IS DISTINCT FROM false
        AND a.owner_person_id=p.id AND a.state='open'
        AND (a.expires_at IS NULL OR a.expires_at>clock_timestamp())
        AND NOT EXISTS (SELECT 1 FROM lanes l WHERE l.id=a.lane_id AND a.source_ref IS NOT NULL
            AND (l.state IN ('done','failed') OR l.closed_at IS NOT NULL))
        ORDER BY a.created_at,a.id LIMIT %s""", (person_id, min(30, max(1, limit))))


async def page_read(conn, ask_id, person_id, *, lock=False):
    """A page belongs only to the ask's active participants, regardless of lane rights."""
    from illo.ledger.board import lock_for_ask

    query = "SELECT a.* " + PAGE_FROM + " AND a.id=%s"
    row = await one(conn, query, (person_id, ask_id))
    if row and lock:
        if not await lock_for_ask(conn, row["id"]):
            return None
        row = await one(conn, query, (person_id, ask_id))
    if row:
        from illo.ledger import board

        thread_id = await board.ask_thread_id(conn, ask_id)
        if thread_id is not None and not await one(conn, f"""SELECT 1 FROM board_threads b
            WHERE b.id=%(thread_id)s AND {board.VISIBLE}""", {"thread_id": thread_id, "person_id": person_id}):
            return None
    return row

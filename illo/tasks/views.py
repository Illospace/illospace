"""Keep outside text inside data markers in task results."""

import json

from illo.db import all_rows, one
from illo.ledger import drafts, tasks
from illo.tasks import pages, progress
from illo.tools._format import data_text

WAKE_PENDING = ("Illo starts this agent in the next minute. If the agent needs a ticket, Illo files it "
                "and adds the link. Do not file a ticket for this task.")


def compact(row):
    return {key: (data_text("task-title", row[key]) if key == "title" else row.get(key))
            for key in ("id", "title", "list_key", "holder", "state", "waits_for", "due_at", "open_pieces", "visibility", "silent_hours")}


async def full(conn, workspace, row, viewer, *, limit=20, ctx=None):
    result = {key: value for key, value in row.items() if key != "tsv"}
    latest = await one(conn, """SELECT text FROM task_events WHERE task_id=%s
        AND kind IN ('woken','wake_failed') ORDER BY id DESC LIMIT 1""", (row["id"],))
    result["progress"] = await progress.read(conn, row, viewer)
    if workspace.config.pages.enabled:
        on_board = False
        if viewer.human and workspace.config.pages.open == 'board':
            from illo.tasks.pages.board import needs

            person = await tasks._identity(conn, viewer)
            frames, _ = await needs(conn, person)
            on_board = any(kind == 't' and task['id'] == row['id'] for _, kind, task in frames)
        result["page_url"] = (pages.url(getattr(ctx, "app", ctx), row["id"], on_board=on_board) if ctx
                              else pages.workspace_url(workspace, row["id"], on_board=on_board))
        media_row = await one(
            conn,
            """SELECT (
                (SELECT count(*) FROM page_files WHERE task_id=%s AND part=0)
                + (SELECT count(*) FROM media_uploads m
                   WHERE m.task_id=%s AND m.uploaded_at IS NOT NULL
                     AND (m.referenced_at IS NOT NULL OR m.expires_at>clock_timestamp())
                     AND m.visibility='team'
                     AND NOT EXISTS (
                         SELECT 1 FROM page_files pf
                         WHERE pf.task_id=%s AND pf.media_id=m.id AND pf.part=0
                     ))
            ) AS n""",
            (row["id"], row["id"], row["id"]),
        )
        if media_row and media_row["n"]:
            result["media_count"] = int(media_row["n"])
    result["wake"] = data_text("task-wake", latest["text"]) if latest else None
    agent = next((a for a in workspace.agents if "agent:" + a.key == row["holder"]), None)
    if agent and await one(conn, "SELECT 1 FROM task_wakes WHERE task_id=%s AND finished_at IS NULL", (row["id"],)):
        # The wake runs after this result. Without this fact, a run files a second ticket for the same work.
        result["wake_pending"] = WAKE_PENDING
    result["title"] = data_text("task-title", row["title"])
    if not row["created_by"].startswith("person:"):
        result["brief"] = data_text("task-brief", row["brief"])
    result["result"] = data_text("task-result", row["result"])
    result["links"] = [{**link, "title": data_text("task-link", link.get("title", ""))} for link in row["links"]]
    result["pieces"] = [compact(piece) for piece in await tasks.search(conn, viewer=viewer, parent_id=row["id"], limit=100)]
    result["events"] = []
    for event in await tasks.events(conn, row["id"], viewer=viewer, limit=limit):
        result["events"].append({**event, "text": data_text("task-event", event["text"]),
                                  "data": data_text("task-event-data", json.dumps(event["data"]))})
    result["checks"] = [{**check, "text": data_text("task-check", check["text"])}
                        for check in await tasks.proof(conn, workspace, row, ctx)]
    ticket_urls = [
        link["url"] for link in row["links"] if link.get("kind") == "ticket" and link.get("url")
    ]
    pending = await drafts.pending_for_tickets(
        conn, ticket_urls, viewer_person=viewer.person if viewer.human else None
    )
    if pending:
        result["pending_drafts"] = pending
    return result


async def by_thread(conn, channel, ts):
    return await all_rows(conn, "SELECT id FROM tasks WHERE slack_channel=%s AND slack_ts=%s", (channel, ts))

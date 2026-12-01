"""Tools for setting, listing, and cancelling Illo follow-up watches."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import Field

from illo.board import acl as board_acl
from illo.db import one
from illo.ledger import board as board_ledger
from illo.ledger import tasks as tasks_ledger
from illo.ledger import watches as watches_ledger
from illo.tasks.access import run_viewer
from illo.tools._format import data_text
from illo.tools.registry import Arguments, Refusal, Registry, Tool, ToolContext

PROFILES = frozenset({"person_dm", "team_channel", "routine"})


class WatchSet(Arguments):
    target_kind: Literal["task", "board_thread", "timer"]
    target_id: int | None = Field(default=None, ge=1)
    events: list[str] | None = Field(default=None, max_length=10)
    wake_at: str | None = None
    after_minutes: int | None = Field(default=None, ge=1, le=43200)
    note: str = Field(default="", max_length=2000)
    once: bool = True


class WatchList(Arguments):
    state: Literal["armed", "firing", "fired", "completed", "failed", "cancelled", "all"] = "armed"
    target_kind: Literal["task", "board_thread", "timer"] | None = None
    target_id: int | None = Field(default=None, ge=1)
    limit: int = Field(default=30, ge=1, le=100)


class WatchCancel(Arguments):
    id: int = Field(ge=1)


def _parse_iso(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise Refusal("Use an ISO date and time with a time zone.") from None
    if parsed.tzinfo is None:
        raise Refusal("Use an ISO date and time with a time zone.")
    return parsed.astimezone(UTC)


async def _viewer_scope(ctx: ToolContext) -> tuple[str, int | None, str]:
    run = ctx.run
    if run["profile"] == "person_dm" and run.get("person_id") and ctx.principal.startswith("person:"):
        return "person", run["person_id"], ctx.principal
    created_by = ctx.principal
    if run["profile"] == "team_channel" and run.get("event_id"):
        row = await one(
            ctx.conn,
            "SELECT payload->>'task_actor' AS actor FROM events WHERE id=%s",
            (run["event_id"],),
        )
        if row and row["actor"]:
            created_by = f"person:{row['actor']}"
    return "team", None, created_by


def _view(row: dict) -> dict:
    return {
        "id": row["id"],
        "target_kind": row["target_kind"],
        "target_id": row["target_id"],
        "events": list(row["events"] or ()),
        "wake_at": row["wake_at"],
        "note": data_text("watch-note", row["note"]) if row.get("note") else "",
        "origin": row["origin"],
        "visibility": row["visibility"],
        "source_kind": row["source_kind"],
        "once": row["once"],
        "state": row["state"],
        "fire_count": row["fire_count"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
    }


async def set_handler(ctx: ToolContext, args: dict) -> dict:
    viewer_vis, viewer_person_id, created_by = await _viewer_scope(ctx)
    target_kind = args["target_kind"]
    target_id = args.get("target_id")
    wake_at = None

    if target_kind == "timer":
        if target_id is not None:
            raise Refusal("A timer watch cannot set target_id.")
        has_wake = args.get("wake_at") is not None
        has_after = args.get("after_minutes") is not None
        if has_wake == has_after:
            raise Refusal("For a timer watch, give either wake_at or after_minutes.")
        wake_at = (
            _parse_iso(args["wake_at"])
            if has_wake
            else datetime.now(UTC) + timedelta(minutes=args["after_minutes"])
        )
        visibility = "private" if viewer_vis == "person" else "team"
        owner_person_id = viewer_person_id if visibility == "private" else None
    elif target_kind == "task":
        if target_id is None:
            raise Refusal("A task watch needs target_id.")
        if args.get("wake_at") is not None or args.get("after_minutes") is not None:
            raise Refusal("A task watch does not take wake_at or after_minutes.")
        try:
            viewer = await run_viewer(ctx)
            task = await tasks_ledger.get(ctx.conn, target_id, viewer=viewer)
        except tasks_ledger.TaskError as exc:
            raise Refusal(str(exc)) from None
        if not task:
            raise Refusal("The task was not found.")
        if task["visibility"] == "private":
            visibility, owner_person_id = "private", task["owner_person_id"]
        elif ctx.run.get("personal_read") and viewer_person_id is not None:
            visibility, owner_person_id = "private", viewer_person_id
        else:
            visibility, owner_person_id = "team", None
    else:
        if target_id is None:
            raise Refusal("A board_thread watch needs target_id.")
        if args.get("wake_at") is not None or args.get("after_minutes") is not None:
            raise Refusal("A board_thread watch does not take wake_at or after_minutes.")
        thread = await board_acl.thread_access(ctx.conn, target_id)
        if not thread:
            raise Refusal("The board thread was not found.")
        is_private_thread = (
            thread["visibility"] == "private"
            or thread["effective_owner"] is not None
            or thread["task_visibility"] == "private"
            or bool(thread["guest_person_ids"])
        )
        if viewer_vis == "team":
            if is_private_thread:
                raise Refusal("The board thread was not found.")
            visibility, owner_person_id = "team", None
        else:
            visible = await one(
                ctx.conn,
                f"SELECT 1 FROM board_threads b WHERE b.id=%(id)s AND {board_ledger.visible_to()}",
                {"id": target_id, "person_id": viewer_person_id},
            )
            if not visible:
                raise Refusal("The board thread was not found.")
            if is_private_thread or ctx.run.get("personal_read"):
                visibility, owner_person_id = "private", viewer_person_id
            else:
                visibility, owner_person_id = "team", None

    origin = await watches_ledger.extract_origin(ctx.conn, ctx.app.workspace, ctx.run)
    try:
        row = await watches_ledger.set_watch(
            ctx.conn,
            target_kind=target_kind,
            target_id=target_id,
            events=args.get("events"),
            wake_at=wake_at,
            note=args.get("note", ""),
            origin=origin,
            visibility=visibility,
            owner_person_id=owner_person_id,
            created_by=created_by,
            once=args.get("once", True),
        )
    except watches_ledger.WatchError as exc:
        raise Refusal(str(exc)) from None
    return _view(row)


async def list_handler(ctx: ToolContext, args: dict) -> dict:
    viewer_vis, viewer_person_id, _ = await _viewer_scope(ctx)
    rows = await watches_ledger.list_watches(
        ctx.conn,
        viewer_visibility=viewer_vis,
        owner_person_id=viewer_person_id,
        state=args.get("state", "armed"),
        target_kind=args.get("target_kind"),
        target_id=args.get("target_id"),
        limit=args.get("limit", 30),
    )
    return {"watches": [_view(row) for row in rows]}


async def cancel_handler(ctx: ToolContext, args: dict) -> dict:
    viewer_vis, viewer_person_id, _ = await _viewer_scope(ctx)
    try:
        row = await watches_ledger.cancel_watch(
            ctx.conn,
            args["id"],
            viewer_visibility=viewer_vis,
            owner_person_id=viewer_person_id,
        )
    except watches_ledger.WatchError as exc:
        raise Refusal(str(exc)) from None
    return _view(row)


def register(registry: Registry) -> None:
    registry.add(
        Tool(
            "watch_set",
            "watches",
            "write_internal",
            lambda a: "ledger",
            False,
            set_handler,
            "Arm a follow-up alarm so Illo wakes up later and decides naturally whether to reach out. Use `target_kind='task'` (`events`: returned, done, wake_failed, escalated, question, cancelled), `'board_thread'` (`events`: resolved, stalled, new_post), or `'timer'` (`after_minutes` or ISO `wake_at`). Setting a watch on a task upgrades any automatic watch on it.",
            WatchSet,
            profiles=PROFILES,
        )
    )
    registry.add(
        Tool(
            "watch_list",
            "watches",
            "read",
            lambda a: "ledger",
            False,
            list_handler,
            "List follow-up watches visible to this run (defaults to `state='armed'`).",
            WatchList,
            profiles=PROFILES,
        )
    )
    registry.add(
        Tool(
            "watch_cancel",
            "watches",
            "write_internal",
            lambda a: "ledger",
            False,
            cancel_handler,
            "Cancel an armed follow-up watch by `id`.",
            WatchCancel,
            profiles=PROFILES,
        )
    )

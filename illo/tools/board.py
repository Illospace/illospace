"""Brain tools to discover visible media, read the board, and compose board showcases."""

from typing import Annotated, Literal

from pydantic import Field, field_validator

from illo.db import one
from illo.ledger import board
from illo.tasks import pages
from illo.tasks.pages import media
from illo.tools._format import data_text
from illo.tools.checks import Decision
from illo.tools.registry import Arguments, Refusal, Tool

PROFILES = frozenset({"person_dm", "team_channel", "routine", "agent_request"})
Id = Annotated[int, Field(ge=1, le=2**63 - 1)]


class MediaList(Arguments):
    query: str | None = Field(default=None, max_length=200)
    task_id: Id | None = None
    thread_id: Id | None = None
    source_url: str | None = Field(default=None, max_length=2000)
    media_type: Literal["image", "video"] | None = None
    limit: int = Field(default=20, ge=1, le=50)


class BoardRead(Arguments):
    thread_id: Id | None = None
    after_post_id: int = Field(default=0, ge=0, le=2**63 - 1)
    state: board.STATES | None = "open"
    task_id: Id | None = None
    ticket_url: str | None = Field(default=None, max_length=2000)
    query: str | None = Field(default=None, max_length=200)
    group_key: str | None = Field(default=None, max_length=48)
    limit: int = Field(default=30, ge=1, le=100)


class BoardShow(Arguments):
    text: str = Field(min_length=1, max_length=16000)
    blocks: list[board.Block] = Field(default_factory=list, max_length=12)
    thread_id: Id | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    task_id: Id | None = None
    ticket_url: str | None = Field(default=None, max_length=2000)
    visibility: Literal["team", "private"] | None = None
    group_key: str | None = Field(default=None, max_length=48)
    mentions: list[str] = Field(default_factory=list, max_length=10)

    _preview_images = field_validator("blocks", mode="before")(board.reject_preview_image)


async def _run_person(ctx):
    """Return the authenticated person for private visibility, or None for team-only runs."""
    run = ctx.run
    if run.get("tainted") or run.get("profile") == "team_channel" or run.get("person_id") is None:
        return None
    return await one(
        ctx.conn,
        "SELECT id,key,name FROM people WHERE id=%s AND active",
        (run["person_id"],),
    )


async def _media_available(ctx):
    return pages.enabled(ctx.app)


async def _board_available(ctx):
    return ctx.app.workspace.config.board.enabled


async def _show_available(ctx):
    return ctx.app.workspace.config.board.enabled and pages.enabled(ctx.app)


async def _media_preflight(ctx, args):
    return (
        Decision("allow", "Task pages are on.")
        if await _media_available(ctx)
        else Decision("deny", "Task pages are off.")
    )


async def _board_preflight(ctx, args):
    return (
        Decision("allow", "The board is on.")
        if await _board_available(ctx)
        else Decision("deny", "The board is off.")
    )


async def _show_preflight(ctx, args):
    if not await _show_available(ctx):
        return Decision("deny", "The board or task pages are off.")
    if ctx.run.get("personal_read"):
        if args.get("visibility") == "private":
            return Decision("allow", "Private showcase stays private to its owner.")
        if (thread_id := args.get("thread_id")) is not None:
            row = await one(ctx.conn, "SELECT visibility FROM board_threads WHERE id=%s", (thread_id,))
            if row and row["visibility"] == "private":
                return Decision("allow", "Appending to a private thread keeps it private.")
        if (task_id := args.get("task_id")) is not None:
            row = await one(ctx.conn, "SELECT visibility FROM tasks WHERE id=%s", (task_id,))
            if row and row["visibility"] == "private":
                return Decision("allow", "A private task thread stays private.")
        return Decision(
            "deny",
            "Personal data was read in this run. Set visibility='private' to keep this board showcase private.",
        )
    return Decision("allow", "Board showcase is allowed.")


def _wrap_media_item(item):
    wrapped = dict(item)
    if wrapped.get("title"):
        wrapped["title"] = data_text("media-title", wrapped["title"])
    if wrapped.get("caption"):
        wrapped["caption"] = data_text("media-caption", wrapped["caption"])
    if wrapped.get("tags"):
        wrapped["tags"] = [data_text("media-tag", tag) for tag in wrapped["tags"]]
    return wrapped


def _wrap_board_result(result):
    if "threads" in result:
        return {
            "threads": [
                {**t, "title": data_text("board-title", t["title"])}
                for t in result["threads"]
            ]
        }
    thread = {**result["thread"], "title": data_text("board-title", result["thread"]["title"])}
    posts = []
    for post in result["posts"]:
        wrapped = dict(post)
        if not wrapped.get("is_human") and wrapped.get("text"):
            wrapped["text"] = data_text("board-post", wrapped["text"])
        posts.append(wrapped)
    return {"thread": thread, "posts": posts, "open_decision_ids": result["open_decision_ids"]}


async def handle_media_list(ctx, args):
    try:
        person = await _run_person(ctx)
        items = await media.list_visible(
            ctx.conn,
            pages.base_url(ctx.app),
            person_id=person["id"] if person else None,
            **args,
        )
        return {"media": [_wrap_media_item(item) for item in items]}
    except ValueError as exc:
        raise Refusal(str(exc)) from None


async def handle_board_read(ctx, args):
    try:
        person = await _run_person(ctx)
        result = await board.read_for_brain(
            ctx.conn,
            workspace=ctx.app.workspace,
            person=person,
            **args,
        )
        return _wrap_board_result(result)
    except ValueError as exc:
        raise Refusal(str(exc)) from None


async def handle_board_show(ctx, args):
    try:
        person = await _run_person(ctx)
        return await board.show(
            ctx.conn,
            workspace=ctx.app.workspace,
            person=person,
            run_id=ctx.run.get("id"),
            base_url=pages.base_url(ctx.app),
            **args,
        )
    except ValueError as exc:
        raise Refusal(str(exc)) from None


def register(registry):
    registry.add(
        Tool(
            "media_list",
            "board",
            "read",
            lambda _: "ledger",
            False,
            handle_media_list,
            description=(
                "List uploaded screenshots and videos visible in this scope, with their media_id, "
                "title, caption, tags, where they are referenced, and viewer URL. Filter by query, "
                "task_id, thread_id, source_url, or media_type."
            ),
            arguments=MediaList,
            profiles=PROFILES,
            available=_media_available,
            preflight=_media_preflight,
        )
    )
    registry.add(
        Tool(
            "board_read",
            "board",
            "read",
            lambda _: "ledger",
            False,
            handle_board_read,
            description=(
                "Read visible board threads or one thread's posts, blocks, and media IDs. "
                "Use media_count and blocks to find what screenshots or videos agents have posted."
            ),
            arguments=BoardRead,
            profiles=PROFILES,
            available=_board_available,
            preflight=_board_preflight,
        )
    )
    registry.add(
        Tool(
            "board_show",
            "board",
            "write_internal",
            lambda _: "ledger",
            False,
            handle_board_show,
            description=(
                "Compose and present screenshots, videos, checks, and notes on the board for people. "
                "Choose a gallery layout from the context: hero (one main visual or video + supporting shots), "
                "compare (2-3 side-by-side states like before/after or desktop/mobile), grid (2-3 column overview), "
                "strip (ordered flow steps), or stack (tall single-column views). Pass uploaded media IDs via "
                "{\"upload\": \"upl_...\"}. Mention people to surface the thread in their Needs you strip. "
                "Returns the board thread URL and board frame URL."
            ),
            arguments=BoardShow,
            profiles=PROFILES,
            available=_show_available,
            preflight=_show_preflight,
        )
    )

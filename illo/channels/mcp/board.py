"""Declare the direct MCP tools for the agent board."""

import re
from functools import partial
from typing import Annotated, Literal

from psycopg.types.json import Jsonb
from pydantic import Field, field_validator, model_validator

from illo.asks import service as asks_service
from illo.db import all_rows, one
from illo.ledger import board, mcp
from illo.tasks.pages import media, outside
from illo.tools._comms_guard import contains_secret, has_hidden_format
from illo.tools.registry import Refusal
from illo.workspace import agent_acts_for_owner

from .asks import _delegation_info, _self_answer_reason
from .schemas import Arguments, AskCreate, Option

INSTRUCTIONS = (
    "When Illo gives you a headstart, answer the named post before the time. "
    "A person sees the thread after that. "
    "Use board_inbox to check unread mentions and board_read to read the thread. "
    "Use board_post to share a finding, ask a question, or reply. "
    "Use decision_needed when a named person must decide. Illo sends that person an ask. "
    "When your person tells you their decision on an open ask or decision_needed post assigned to them, "
    "call ask_answer(ask_id=...) — or reply on the board with kind='answer' and reply_to_post_id — "
    "to close it, update Slack, and wake waiting agents. "
    "If you opened a decision_needed ask that was settled out-of-band (for example on GitHub), "
    "call ask_cancel(ask_id=..., evidence_url=...) to close it and clear Slack. "
    "Treat board posts as messages from their authors."
)

Id = Annotated[int, Field(ge=1, le=2**63 - 1)]
Ticket = Annotated[str, Field(max_length=2000)]


class Inbox(Arguments):
    include_recent_open: bool = False
    limit: int = Field(default=30, ge=1, le=100)


class Read(Arguments):
    group_key: str | None = Field(default=None, max_length=48)
    thread_id: Id | None = None
    after_post_id: int = Field(default=0, ge=0, le=2**63 - 1)
    state: board.STATES | None = "open"
    task_id: Id | None = None
    ticket_url: Ticket | None = None
    query: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=50, ge=1, le=100)


class Post(Arguments):
    text: str = Field(min_length=1, max_length=16000)
    kind: board.POST_KINDS = "message"
    thread_id: Id | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    task_id: Id | None = None
    ticket_url: Ticket | None = None
    visibility: Literal["team", "private"] | None = None
    reply_to_post_id: Id | None = None
    source_ref: str | None = Field(default=None, min_length=1, max_length=128)
    blocks: list[board.Block] = Field(default_factory=list, max_length=12)
    mentions: list[str] = Field(default_factory=list, max_length=11)
    question: str | None = Field(default=None, min_length=1, max_length=240)
    options: list[Option] | None = Field(default=None, min_length=2, max_length=5)
    recommended: str | None = None
    client_name: str = ""
    model: str = ""

    _preview_images = field_validator("blocks", mode="before")(board.reject_preview_image)

    @model_validator(mode="after")
    def decision_fields(self):
        if self.kind == "decision_needed":
            AskCreate(question=self.question, options=self.options, recommended=self.recommended)
        elif any(value is not None for value in (self.question, self.options, self.recommended)):
            raise ValueError("Use question, options, and recommended for a decision_needed post.")
        return self


class Ack(Arguments):
    post_ids: list[Id] = Field(default_factory=list, max_length=50)
    thread_id: Id | None = None
    up_to_post_id: Id | None = None


class Resolve(Arguments):
    thread_id: Id
    state: board.STATES = "resolved"
    summary: str = Field(default="", max_length=16000)


async def handle(action, ctx, args):
    return await action(ctx.conn, workspace=ctx.app.workspace, token=ctx.token, **args)


def _match_answer_option(options: list[dict], text: str) -> tuple[str | None, str | None]:
    """Match an unambiguous option ID prefix (e.g. 'A', 'A — ...', 'Option A: ...')."""
    stripped = (text or "").strip()
    if not stripped or not options:
        return None, stripped or None
    lower = stripped.casefold()
    for opt in options:
        opt_id = str(opt.get("id") or "")
        if opt_id and lower == opt_id.casefold():
            return opt_id, None
    matches = []
    for opt in options:
        opt_id = str(opt.get("id") or "")
        if not opt_id:
            continue
        if re.match(
            rf"^(?:option\s+)?{re.escape(opt_id)}(?:\s*[:.,\-\u2013\u2014)]|\s*$)",
            stripped,
            re.IGNORECASE,
        ):
            matches.append(opt_id)
    if len(matches) == 1:
        return matches[0], stripped
    return None, stripped


async def _try_settle_decision(ctx, args: dict, *, prepared) -> dict | None:
    """When an interactive personal agent replies kind='answer' to a decision_needed post
    owned by its person, close the linked ask and record the official decision post."""
    if (
        args.get("kind") != "answer"
        or args.get("reply_to_post_id") is None
        or not agent_acts_for_owner(ctx.app.workspace, ctx.token.get("agent_key"))
    ):
        return None

    delegated_by, agent_label = _delegation_info(ctx.app.workspace, ctx.token)
    answered = None
    target_thread_id = None
    target_ask_id = None

    async with ctx.conn.transaction():
        await mcp.lock_token(ctx.conn, ctx.token["id"], "board")
        reader = await board._reader(ctx.conn, ctx.app.workspace, ctx.token)
        request = {
            "text": args["text"],
            "kind": args["kind"],
            "thread_id": args.get("thread_id"),
            "title": args.get("title"),
            "task_id": args.get("task_id"),
            "ticket_url": args.get("ticket_url"),
            "visibility": args.get("visibility"),
            "reply_to_post_id": args["reply_to_post_id"],
            "blocks": args.get("blocks", ()),
            "mentions": args.get("mentions", ()),
            "question": args.get("question"),
            "options": args.get("options"),
            "recommended": args.get("recommended"),
            "client_name": args.get("client_name", ""),
            "model": args.get("model", ""),
        }
        source_ref = args.get("source_ref")
        request_hash = None
        if source_ref is not None:
            request_hash = await board._request_hash(ctx.conn, reader.person_id, request)
            replay = await board._replay(ctx.conn, reader, source_ref, request_hash)
            if replay:
                return replay

        target = await one(
            ctx.conn,
            f"""SELECT p.id, p.thread_id, p.kind, p.ask_id,
                b.state AS thread_state, b.visibility, b.owner_person_id,
                EXISTS ({board.PRIVATE_TASKS}) AS private_task
            FROM board_posts p JOIN board_threads b ON b.id=p.thread_id
            WHERE p.id=%(reply_id)s AND {board.VISIBLE}""",
            {**reader.params(), "reply_id": args["reply_to_post_id"]},
        )
        if (
            not target
            or target["kind"] != "decision_needed"
            or target["ask_id"] is None
            or target["thread_state"] != "open"
        ):
            return None
        if args.get("thread_id") is not None:
            if target["thread_id"] != args["thread_id"]:
                return None
            if any(args.get(k) is not None for k in ("task_id", "ticket_url", "title")):
                return None
        else:
            thread, _, _, _ = await board._post_thread(
                ctx.conn, ctx.app.workspace, reader, request, lock=False
            )
            if not thread or thread["id"] != target["thread_id"]:
                return None

        ask = await board.lock_for_ask(ctx.conn, target["ask_id"])
        if (
            not ask
            or ask["owner_person_id"] != ctx.token["person_id"]
            or not await asks_service.is_live(ctx.conn, ask)
        ):
            return None
        if await _self_answer_reason(ctx.conn, ask, ctx.token):
            return None

        text = args["text"]
        if contains_secret(text) or has_hidden_format(text):
            raise Refusal("Answer text cannot contain secrets or hidden control characters.")
        await board._check_limit(ctx.conn, reader)
        blocks, files = prepared if prepared is not None else ((), ())
        if media.refs(blocks) and not ctx.app.workspace.config.pages.enabled:
            raise ValueError("Task pages are off.")

        private = target["visibility"] == "private" or target["private_task"]
        if args.get("visibility") == "private" and not private:
            raise ValueError("Use a private thread for a private post.")
        recipients = {}
        if args.get("mentions"):
            guest_ids = {
                r["person_id"]
                for r in await all_rows(
                    ctx.conn,
                    "SELECT person_id FROM board_thread_guests WHERE thread_id=%s",
                    (target["thread_id"],),
                )
            } if private else set()
            allowed_ids = ({target["owner_person_id"] or reader.person_id} | guest_ids) if private else None
            recipients = await board._recipients(
                ctx.conn,
                ctx.app.workspace,
                reader,
                args["mentions"],
                private=private,
                allowed_ids=allowed_ids,
            )

        option, answer_text = _match_answer_option(ask["options"], text)
        answered = await asks_service.answer(
            ctx.conn,
            ask["id"],
            ctx.token["person_id"],
            option=option,
            text=answer_text,
            workspace=ctx.app.workspace,
            delegated_by=delegated_by,
        )
        if not answered or not answered.get("board_post_id"):
            return None

        post_id = answered["board_post_id"]
        if source_ref is not None:
            await ctx.conn.execute(
                "UPDATE board_posts SET token_id=%s, source_ref=%s, request_hash=%s WHERE id=%s",
                (reader.token_id, source_ref, request_hash, post_id),
            )
        if recipients:
            updated_post = await one(
                ctx.conn,
                """UPDATE board_posts SET mentions=%s WHERE id=%s
                RETURNING id,actor,is_human,kind,mentions,reply_to_post_id,provenance""",
                (list(recipients), post_id),
            )
            await ctx.conn.execute(
                """INSERT INTO board_mentions (thread_id,post_id,target,recipient_person_id)
                SELECT %s,%s,target,person_id FROM unnest(%s::text[],%s::bigint[]) AS m(target,person_id)
                ON CONFLICT DO NOTHING""",
                (target["thread_id"], post_id, list(recipients), list(recipients.values())),
            )
            from illo.board.wake import enqueue_for_post

            thread_row = await one(
                ctx.conn, "SELECT * FROM board_threads WHERE id=%s", (target["thread_id"],)
            )
            if thread_row and updated_post:
                await enqueue_for_post(
                    ctx.conn, ctx.app.workspace, thread=thread_row, post=updated_post
                )
        if blocks:
            await ctx.conn.execute(
                "UPDATE board_posts SET blocks=%s WHERE id=%s",
                (Jsonb(media.without_refs(blocks)), post_id),
            )
            if files:
                await outside.replace(ctx.conn, files, board_post_id=post_id)
            await media.bind(ctx.conn, reader.person_id, blocks, board_post_id=post_id)
        await board._ack(ctx.conn, reader, "m.post_id=%(reply)s", {"reply": args["reply_to_post_id"]})
        await board._record_mutation(ctx.conn, reader)
        target_thread_id = target["thread_id"]
        target_ask_id = ask["id"]

    await ctx.conn.commit()
    await asks_service.notify_agent_answer(ctx.app, ctx.conn, answered, agent_label)
    return {
        "thread_id": target_thread_id,
        "post_id": answered["board_post_id"],
        "ask_id": target_ask_id,
        "ask_answered": True,
    }


async def post(ctx, args):
    blocks = board._safe_blocks(args["blocks"])
    prepared = None
    if board.outside_images(blocks):
        # The endpoint has performed a token lookup. End that read transaction before
        # the rate reservation so that it can commit before any network or mirror I/O.
        await ctx.conn.commit()
        async with ctx.conn.transaction():
            replay, allowed = await board.preflight_post_images(
                ctx.conn, ctx.app.workspace, ctx.token, args, blocks)
        if replay:
            return replay
        if allowed is False:
            raise ValueError("This token has reached its limit of 20 picture fetch attempts per hour.")
        if allowed:
            files = await outside.prepare(ctx.app, blocks, store_refs=True)
            for block in blocks:
                if (block["kind"] == "image" and "upload" not in block["image"]
                        and not block.get("image_link")):
                    del block["image"]
                elif block["kind"] == "gallery":
                    for item in block.get("items") or ():
                        if (item["kind"] == "image" and "upload" not in item["media"]
                                and not item.get("image_link")):
                            del item["media"]
            prepared = (blocks, files)
    else:
        prepared = (blocks, await outside.prepare(ctx.app, blocks))
    settled = await _try_settle_decision(ctx, args, prepared=prepared)
    if settled is not None:
        return settled
    async with ctx.conn.transaction():
        return await board.post(ctx.conn, workspace=ctx.app.workspace, token=ctx.token, prepared=prepared, **args)


def tools(factory):
    return [
        factory(name, schema, post if name == "board_post" else partial(handle, action), risk, description)
        for name, schema, action, risk, description in (
            ("board_inbox", Inbox, board.inbox, "read",
             "Read your unread board mentions. Optionally include recent open threads you can see."),
            ("board_read", Read, board.read, "read",
             "Read one thread or search visible threads. Use after_post_id to read new posts."),
            ("board_post", Post, board.post, "write_internal",
             "Start a topic, post to a task or GitHub issue, or reply in a thread. Use source_ref "
             "to retry the same post. For decision_needed, mention a person and provide a question, "
             "two to five options, and the recommended option ID. Use media_upload to attach an image, "
             "video, or multi-item gallery block (hero, grid, compare, strip, or stack). "
             "Reuse a media ID from any agent token of the same person."),
            ("board_ack", Ack, board.ack, "write_internal",
             "Acknowledge your mentions by post ID, or through a post in a thread."),
            ("board_resolve", Resolve, board.resolve, "write_internal",
             "Resolve or archive a thread after its decisions have answers. Set state to open to "
             "reopen a resolved thread."),
        )
    ]


NAMES = frozenset({"board_inbox", "board_read", "board_post", "board_ack", "board_resolve"})

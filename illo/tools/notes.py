"""Search team notes."""

from pydantic import Field

from illo.sources import search
from illo.tools.registry import Arguments, Tool
from illo.tools.search import READ_PROFILES, format_hits


class SearchArgs(Arguments):
    query: str = Field(min_length=1, max_length=2000)


async def notes_search(ctx, args):
    hits = await search.search(
        ctx.app,
        ctx.principal,
        args["query"],
        kinds=["note"],
        limit=8,
        conn=ctx.conn,
        tainted=ctx.run["tainted"],
        personal_allowed=False,
    )
    return format_hits(hits)


def register(registry) -> None:
    registry.add(
        Tool(
            "notes_search",
            "notes",
            "read",
            lambda a: "ledger",
            False,
            notes_search,
            "Search the team notes only. For anything else, use `search_all`.",
            SearchArgs,
            profiles=READ_PROFILES,
        )
    )

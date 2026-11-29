"""Keep confirmed team notes synced from workspace files into the searchable ledger."""

from pathlib import Path

from illo.ledger import items, people
from illo.workspace import load_workspace


async def sync(ctx, conn=None) -> None:
    """The folder is the truth. Delete index rows when their note file is gone."""
    if conn is None:
        async with ctx.pool.connection() as connection:
            await sync(ctx, connection)
        return
    notes = load_workspace(ctx.workspace.root).notes
    refs = []
    for note in notes:
        ref = "note:" + Path(note.path).name
        refs.append(ref)
        author = await people.get(conn, note.author) if note.author else None
        await items.upsert(
            conn,
            source_ref=ref,
            kind="note",
            title=note.title,
            body=note.body,
            summary=note.about,
            visibility="team",
            owner_person_id=author["id"] if author else None,
            source_at=note.created,
            meta={"path": note.path, "about": note.about, "author": note.author},
        )
    await conn.execute(
        "DELETE FROM items WHERE kind='note' AND NOT (source_ref=ANY(%s::text[]))", (refs,)
    )


async def setup(ctx) -> None:
    await sync(ctx)

    async def refresh():
        await sync(ctx)

    ctx.every(ctx.config.workspace_check_seconds, refresh)

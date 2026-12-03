"""Search saved text with a mandatory principal visibility filter."""

from psycopg.types.json import Jsonb

from illo.db import Connection, all_rows, one


async def upsert(
    conn: Connection,
    *,
    source_ref: str,
    title: str,
    kind: str = "saved",
    body: str = "",
    summary: str = "",
    owner_person_id: int | None = None,
    visibility: str = "team",
    links: list | None = None,
    meta: dict | None = None,
    source_at=None,
) -> dict:
    """Replace one source snapshot without duplicating its source reference."""
    return await one(
        conn,
        """
        INSERT INTO items (source_ref,title,kind,body,summary,owner_person_id,visibility,links,meta,source_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (source_ref) DO UPDATE SET title=EXCLUDED.title,kind=EXCLUDED.kind,
          body=EXCLUDED.body,summary=EXCLUDED.summary,owner_person_id=EXCLUDED.owner_person_id,
          visibility=EXCLUDED.visibility,links=EXCLUDED.links,meta=EXCLUDED.meta,source_at=EXCLUDED.source_at
        RETURNING id,source_ref,title,kind,summary,visibility
    """,
        (
            source_ref,
            title,
            kind,
            body,
            summary,
            owner_person_id,
            visibility,
            Jsonb(links or []),
            Jsonb(meta or {}),
            source_at,
        ),
    )


async def get(conn: Connection, source_ref: str, *, principal: str = "team") -> dict | None:
    """Read team text or the principal's own private text."""
    return await one(
        conn,
        """
        SELECT id,created_at,kind,source_ref,title,body,summary,owner_person_id,visibility,links,meta,source_at
        FROM items WHERE (source_ref=%s OR id=(SELECT item_id FROM item_aliases WHERE alias=%s)) AND (visibility='team' OR owner_person_id=
          (SELECT id FROM people WHERE 'person:' || key=%s AND active))
    """,
        (source_ref, source_ref, principal),
    )


async def publish(conn: Connection, source_ref: str, *, owner_person_id: int) -> dict | None:
    """Promote one owner-held saved item to team visibility. Never touches other people's or non-saved items."""
    return await one(
        conn,
        """
        UPDATE items
        SET visibility='team'
        WHERE (source_ref=%s OR id=(SELECT item_id FROM item_aliases WHERE alias=%s))
          AND kind='saved'
          AND owner_person_id=%s
        RETURNING id,created_at,kind,source_ref,title,body,summary,owner_person_id,visibility,links,meta,source_at
    """,
        (source_ref, source_ref, owner_person_id),
    )


async def search(
    conn: Connection,
    query: str,
    *,
    principal: str = "team",
    kinds: list[str] | None = None,
    limit: int = 10,
) -> list[dict]:
    """Search both token configurations. Keep private text out of other runs."""
    return await all_rows(
        conn,
        """
        WITH q AS MATERIALIZED (SELECT illo_search_query('simple',%s) || illo_search_query('english',%s) AS query)
        SELECT i.id,i.kind,i.source_ref,i.title,i.summary,i.links,i.source_at,ts_rank(s.vector,q.query) AS score
        FROM items i JOIN item_search s ON s.item_id=i.id CROSS JOIN q WHERE s.vector @@ (SELECT query FROM q)
          AND (visibility='team' OR owner_person_id=(SELECT id FROM people WHERE 'person:' || key=%s AND active))
          AND (%s::text[] IS NULL OR kind=ANY(%s)) ORDER BY score DESC,i.id DESC LIMIT %s
    """,
        (query, query, principal, kinds, kinds, max(1, min(limit, 50))),
    )


async def referencing_saved(
    conn: Connection,
    target_ref: str,
    *,
    principal: str,
    after_at=None,
    after_id: int | None = None,
    limit: int = 20,
) -> list[dict]:
    """Find newer saved items visible to `principal` that name `target_ref` as a source."""
    import re

    pattern = rf"(^|[^A-Za-z0-9_:])({re.escape(target_ref)})($|[^0-9])"
    return await all_rows(
        conn,
        """
        SELECT i.id,i.created_at,i.kind,i.source_ref,i.title,i.body,i.summary,
               i.owner_person_id,i.visibility,i.links,i.meta,i.source_at
        FROM items i
        WHERE i.kind='saved'
          AND i.source_ref <> %s
          AND (i.visibility='team' OR i.owner_person_id=
            (SELECT id FROM people WHERE 'person:' || key=%s AND active))
          AND (
            %s::timestamptz IS NULL
            OR COALESCE(i.source_at, i.created_at) > %s
            OR (
              %s::bigint IS NOT NULL
              AND COALESCE(i.source_at, i.created_at) = %s
              AND i.id > %s
            )
          )
          AND (i.title ~* %s OR i.body ~* %s OR i.meta::text ~* %s OR i.links::text ~* %s)
        ORDER BY COALESCE(i.source_at, i.created_at) DESC, i.id DESC
        LIMIT %s
        """,
        (
            target_ref,
            principal,
            after_at,
            after_at,
            after_id,
            after_at,
            after_id,
            pattern,
            pattern,
            pattern,
            pattern,
            max(1, min(limit, 50)),
        ),
    )


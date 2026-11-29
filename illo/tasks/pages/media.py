"""Accept uploads and store their bytes for reuse across pages."""

import hashlib
import secrets
import struct
from datetime import timedelta

from illo.db import all_rows, one
from illo.ledger.tokens import digest
from illo.tasks.pages import images, outside

MAX_BYTES = 8 * 1024 * 1024
TTL = timedelta(hours=1)
TYPES = {"image/png", "image/jpeg", "image/webp", "video/mp4"}
MP4_ERROR = "The file is not an H.264 MP4 video."
IMAGE_ERROR = "The file is not a PNG, JPEG, or WebP image."


class UploadError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _MP4:
    def __init__(self, data):
        self.data = data
        self.remaining = 4096

    def boxes(self, start, end):
        while start < end:
            self.remaining -= 1
            if self.remaining < 0 or end - start < 8:
                raise ValueError(MP4_ERROR)
            size, kind = struct.unpack_from(">I4s", self.data, start)
            header = 8
            if size == 1:
                header = 16
                if end - start < header:
                    raise ValueError(MP4_ERROR)
                size = struct.unpack_from(">Q", self.data, start + 8)[0]
            elif size == 0:
                size = end - start
            if size < header or size > end - start:
                raise ValueError(MP4_ERROR)
            yield kind, (start + header, start + size)
            start += size

    def children(self, bounds, kind, *path):
        for tag, child in self.boxes(*bounds):
            if tag == kind:
                if path:
                    yield from self.children(child, *path)
                else:
                    yield child

    def has_video(self, moov):
        found = False
        for track in self.children(moov, b"trak"):
            media_boxes = list(self.children(track, b"mdia"))
            if len(media_boxes) != 1:
                raise ValueError(MP4_ERROR)
            media = media_boxes[0]
            handlers = list(self.children(media, b"hdlr"))
            if len(handlers) != 1 or handlers[0][1] - handlers[0][0] < 12:
                raise ValueError(MP4_ERROR)
            start, _ = handlers[0]
            if self.data[start + 8:start + 12] != b"vide":
                continue
            descriptions = list(self.children(media, b"minf", b"stbl", b"stsd"))
            if len(descriptions) != 1:
                raise ValueError(MP4_ERROR)
            start, end = descriptions[0]
            if end - start < 8:
                raise ValueError(MP4_ERROR)
            count = struct.unpack_from(">I", self.data, start + 4)[0]
            actual = 0
            for entry, _ in self.boxes(start + 8, end):
                if entry not in {b"avc1", b"avc3"}:
                    raise ValueError(MP4_ERROR)
                actual += 1
            if not actual or actual != count:
                raise ValueError(MP4_ERROR)
            found = True
        return found

    def check(self):
        boxes = self.boxes(0, len(self.data))
        first = next(boxes, None)
        if not first or first[0] != b"ftyp" or first[1][1] - first[1][0] < 8:
            raise ValueError(MP4_ERROR)
        found = False
        for kind, bounds in boxes:
            if kind == b"moov" and self.has_video(bounds):
                found = True
        if not found:
            raise ValueError(MP4_ERROR)


def check_type(data, media_type):
    if media_type == "video/mp4":
        _MP4(data).check()
        return
    try:
        if media_type not in TYPES or images.media_type(data) != media_type:
            raise ValueError
        width, height = outside.dimensions(data, media_type)
        if not width or not height:
            raise ValueError
    except (ValueError, struct.error):
        raise ValueError(IMAGE_ERROR) from None
    if max(width, height) > 8000:
        raise ValueError("The picture is larger than 8,000 pixels on one side.")


async def create(
    conn,
    ctx,
    token,
    media_type,
    size,
    sha256,
    *,
    visibility="private",
    title="",
    caption="",
    tags=(),
    task_id=None,
    source_url=None,
):
    key = secrets.token_urlsafe(32)
    clean_tags = list(dict.fromkeys(tag.strip() for tag in tags if tag and tag.strip()))[:8]
    row = await one(conn, """INSERT INTO media_uploads
        (public_id,key_hash,token_id,person_id,media_type,size,sha256,expires_at,
         visibility,title,caption,tags,task_id,source_url)
        VALUES (%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+%s,%s,%s,%s,%s,%s,%s)
        RETURNING public_id,expires_at,visibility""",
        ("upl_" + secrets.token_urlsafe(18), digest(key), token["id"], token["person_id"],
         media_type, size, sha256, TTL, visibility, title, caption, clean_tags, task_id, source_url))
    return row, key


async def upload(conn, key, *, lock=False):
    row = await one(conn, """SELECT id,public_id,media_type,size,sha256,uploaded_at,visibility,
        expires_at<=clock_timestamp() AS expired FROM media_uploads WHERE key_hash=%s"""
        + (" FOR UPDATE" if lock else ""), (digest(key),))
    if not row or row["expired"]:
        raise UploadError(404, "The upload was not found or expired.")
    return row


async def store(conn, ctx, key, content_type, body_bytes):
    row = await upload(conn, key, lock=True)
    if len(body_bytes) > row["size"]:
        raise UploadError(413, "The file is larger than the declared size.")
    if content_type != row["media_type"]:
        raise UploadError(415, "The content type does not match the declared type.")
    if len(body_bytes) != row["size"] or hashlib.sha256(body_bytes).hexdigest() != row["sha256"]:
        raise UploadError(422, "The file size or SHA-256 does not match the declared value.")
    if not row["uploaded_at"]:
        try:
            check_type(body_bytes, content_type)
        except ValueError as exc:
            raise UploadError(415, str(exc)) from None
        await conn.execute("SELECT pg_advisory_xact_lock(18060001)")
        used = await one(conn, "SELECT COALESCE(sum(size),0) AS bytes FROM media_uploads WHERE data IS NOT NULL")
        if used["bytes"] + row["size"] > ctx.workspace.config.pages.media_store_mb * 1024 * 1024:
            raise UploadError(507, "The uploaded media store is full.")
        if row["visibility"] == "team":
            retention = timedelta(days=ctx.workspace.config.pages.media_retention_days)
            await conn.execute(
                """UPDATE media_uploads SET data=%s,uploaded_at=clock_timestamp(),
                   expires_at=clock_timestamp()+%s WHERE id=%s""",
                (body_bytes, retention, row["id"]),
            )
        else:
            await conn.execute(
                "UPDATE media_uploads SET data=%s,uploaded_at=clock_timestamp() WHERE id=%s",
                (body_bytes, row["id"]),
            )
    return {"upload_id": row["public_id"], **{key: row[key] for key in ("size", "sha256", "media_type")}}


def refs(blocks):
    result = []
    for position, block in enumerate(blocks):
        if block["kind"] == "image" and "upload" in (block.get("image") or {}):
            result.append((position, 0, 0, block["image"]["upload"], "image"))
        elif block["kind"] == "video":
            if "upload" in (block.get("video") or {}):
                result.append((position, 0, 0, block["video"]["upload"], "video"))
            if isinstance(block.get("poster"), dict) and "upload" in block["poster"]:
                result.append((position, 1, 0, block["poster"]["upload"], "image"))
        elif block["kind"] == "gallery":
            for item_index, item in enumerate(block.get("items") or ()):
                if isinstance(item.get("media"), dict) and "upload" in item["media"]:
                    result.append((position, 0, item_index, item["media"]["upload"], item["kind"]))
                if item.get("kind") == "video" and isinstance(item.get("poster"), dict) and "upload" in item["poster"]:
                    result.append((position, 1, item_index, item["poster"]["upload"], "image"))
    return result


def _field(block, part):
    return "poster" if part else block["kind"]


def _clone_blocks(blocks):
    result = []
    for block in blocks:
        copy = dict(block)
        if copy.get("kind") == "gallery" and isinstance(copy.get("items"), list):
            copy["items"] = [dict(item) for item in copy["items"]]
        result.append(copy)
    return result


async def hash_blocks(conn, person_id, blocks):
    result = _clone_blocks(blocks)
    for position, part, item_index, upload_id, _ in refs(blocks):
        row = await one(conn, "SELECT sha256,media_type FROM media_uploads WHERE public_id=%s AND person_id=%s",
                        (upload_id, person_id))
        if not row:
            raise ValueError(f"The upload {upload_id} was not found or expired.")
        block = result[position]
        if block["kind"] == "gallery":
            block["items"][item_index]["poster" if part else "media"] = row
        else:
            block[_field(block, part)] = row
    return result


def without_refs(blocks):
    result = _clone_blocks(blocks)
    for position, part, item_index, _, _ in refs(blocks):
        block = result[position]
        if block["kind"] == "gallery":
            item = block["items"][item_index]
            if part:
                item["poster"] = True
            else:
                item.pop("media", None)
                if item.get("kind") == "video":
                    item["poster"] = False
        elif part:
            block["poster"] = True
        else:
            del block[_field(block, part)]
            if block["kind"] == "video":
                block["poster"] = False
    return result


async def bind(conn, person_id, blocks, *, task_id=None, ask_id=None, board_post_id=None):
    references = refs(blocks)
    if not references:
        return
    # Lock the records in the same order for each write, even when the block order differs.
    rows = await all_rows(conn, """WITH locked AS MATERIALIZED (
        SELECT id,public_id,media_type,uploaded_at,referenced_at,expires_at FROM media_uploads
        WHERE person_id=%s AND public_id=ANY(%s) ORDER BY public_id FOR UPDATE
    )
    SELECT *, referenced_at IS NULL AND expires_at<=clock_timestamp() AS expired FROM locked""",
        (person_id, list({ref[3] for ref in references})))
    records = {row["public_id"]: row for row in rows}
    for position, part, item_index, upload_id, kind in references:
        row = records.get(upload_id)
        if not row or row["expired"]:
            raise ValueError(f"The upload {upload_id} was not found or expired.")
        if not row["uploaded_at"]:
            raise ValueError(f"The upload {upload_id} has no file yet.")
        if not row["media_type"].startswith(kind + "/"):
            raise ValueError(f"The upload {upload_id} is not a {kind} file.")
        await conn.execute("""INSERT INTO page_files
            (task_id,ask_id,board_post_id,position,part,item_index,media_type,media_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (task_id, ask_id, board_post_id, position, part, item_index, row["media_type"], row["id"]))
    await conn.execute("""UPDATE media_uploads SET referenced_at=clock_timestamp(),unreferenced_since=NULL
        WHERE id=ANY(%s)""", ([row["id"] for row in rows],))


def _team_visible_sql():
    from illo.ledger import board

    return f"""(
        m.visibility='team'
        OR EXISTS (
            SELECT 1 FROM page_files f JOIN board_posts p ON p.id=f.board_post_id
            JOIN board_threads b ON b.id=p.thread_id
            WHERE f.media_id=m.id AND b.visibility='team' AND NOT EXISTS ({board.PRIVATE_TASKS})
        )
        OR EXISTS (
            SELECT 1 FROM page_files f JOIN tasks t ON t.id=f.task_id
            WHERE f.media_id=m.id AND t.visibility='team'
        )
    )"""


def _person_visible_sql():
    from illo.ledger import board

    return f"""(
        {_team_visible_sql()}
        OR EXISTS (
            SELECT 1 FROM page_files f JOIN board_posts p ON p.id=f.board_post_id
            JOIN board_threads b ON b.id=p.thread_id
            WHERE f.media_id=m.id AND {board.VISIBLE}
        )
        OR EXISTS (
            SELECT 1 FROM page_files f JOIN tasks t ON t.id=f.task_id
            WHERE f.media_id=m.id AND (t.visibility='team' OR t.owner_person_id=%(person_id)s)
        )
        OR EXISTS (
            SELECT 1 FROM page_files f JOIN asks a ON a.id=f.ask_id
            WHERE f.media_id=m.id AND (a.owner_person_id=%(person_id)s OR a.requester_person_id=%(person_id)s)
        )
    )"""


async def bind_visible(
    conn,
    blocks,
    *,
    visibility,
    person_id=None,
    task_id=None,
    ask_id=None,
    board_post_id=None,
    unavailable_message=None,
):
    """Bind media already published to the team or referenced in a visible item.

    Never binds an unreferenced private upload. Team targets only bind team-visible media.
    """
    references = refs(blocks)
    if not references:
        return
    if visibility == "private" and person_id is not None:
        predicate = _person_visible_sql()
    else:
        predicate = _team_visible_sql()
    ids = list({ref[3] for ref in references})
    rows = await all_rows(
        conn,
        f"""WITH locked AS MATERIALIZED (
            SELECT m.id,m.public_id,m.media_type,m.uploaded_at,m.referenced_at,m.expires_at,
                   m.visibility,({predicate}) AS allowed
            FROM media_uploads m
            WHERE m.public_id=ANY(%(ids)s) ORDER BY m.public_id FOR UPDATE OF m
        )
        SELECT *, referenced_at IS NULL AND expires_at<=clock_timestamp() AS expired FROM locked""",
        {"ids": ids, "person_id": person_id},
    )
    records = {row["public_id"]: row for row in rows}
    bound_ids = []
    for position, part, item_index, upload_id, kind in references:
        row = records.get(upload_id)
        if not row or not row["allowed"] or not row["uploaded_at"] or row["expired"]:
            raise ValueError(unavailable_message or f"The media {upload_id} is not available in this scope.")
        if not row["media_type"].startswith(kind + "/"):
            raise ValueError(f"The upload {upload_id} is not a {kind} file.")
        await conn.execute(
            """INSERT INTO page_files
               (task_id,ask_id,board_post_id,position,part,item_index,media_type,media_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (task_id, ask_id, board_post_id, position, part, item_index, row["media_type"], row["id"]),
        )
        bound_ids.append(row["id"])
    if bound_ids:
        await conn.execute(
            """UPDATE media_uploads SET referenced_at=clock_timestamp(),unreferenced_since=NULL
               WHERE id=ANY(%s)""",
            (list(set(bound_ids)),),
        )


def _block_meta(blocks, position, item_index):
    if not isinstance(blocks, list) or position < 0 or position >= len(blocks):
        return "", ""
    block = blocks[position]
    if not isinstance(block, dict):
        return "", ""
    if block.get("kind") == "gallery":
        items = block.get("items") or []
        if 0 <= item_index < len(items) and isinstance(items[item_index], dict):
            item = items[item_index]
            label = item.get("label") or block.get("title") or ""
            caption = item.get("caption") or item.get("description") or item.get("alt") or ""
            return label, caption
        return block.get("title", ""), ""
    title = block.get("title", "")
    caption = block.get("caption") or block.get("description") or block.get("alt") or ""
    return title, caption


async def list_visible(
    conn,
    base_url,
    *,
    person_id=None,
    query=None,
    task_id=None,
    thread_id=None,
    source_url=None,
    media_type=None,
    limit=20,
):
    """Discover uploaded media visible to the current run (team-only or team + person's referenced private)."""
    from illo.ledger import board

    team_sql = _team_visible_sql()
    vis_sql = _person_visible_sql() if person_id is not None else team_sql
    board_vis = board.VISIBLE if person_id is not None else f"(b.visibility='team' AND NOT EXISTS ({board.PRIVATE_TASKS}))"
    task_vis = "(t.visibility='team' OR t.owner_person_id=%(person_id)s)" if person_id is not None else "t.visibility='team'"
    params = {
        "person_id": person_id,
        "task_id": task_id,
        "thread_id": thread_id,
        "source_url": source_url,
        "media_prefix": f"{media_type}/%" if media_type else None,
        "limit": limit,
        "fetch_limit": max(limit * 4, 80) if query else limit,
    }
    rows = await all_rows(
        conn,
        f"""SELECT m.id,m.public_id,m.media_type,m.size,m.title,m.caption,m.tags,
                   m.task_id,m.source_url,m.uploaded_at,
                   CASE WHEN {team_sql} THEN 'team' ELSE 'private' END AS effective_visibility
            FROM media_uploads m
            WHERE m.uploaded_at IS NOT NULL
              AND (m.referenced_at IS NOT NULL OR m.expires_at>clock_timestamp())
              AND {vis_sql}
              AND (%(media_prefix)s::text IS NULL OR m.media_type LIKE %(media_prefix)s)
              AND (%(source_url)s::text IS NULL OR m.source_url=%(source_url)s OR EXISTS (
                  SELECT 1 FROM page_files f JOIN board_posts p ON p.id=f.board_post_id
                  JOIN board_threads b ON b.id=p.thread_id
                  WHERE f.media_id=m.id AND {board_vis} AND b.ticket_url=%(source_url)s
              ))
              AND (%(thread_id)s::bigint IS NULL OR EXISTS (
                  SELECT 1 FROM page_files f JOIN board_posts p ON p.id=f.board_post_id
                  JOIN board_threads b ON b.id=p.thread_id
                  WHERE f.media_id=m.id AND b.id=%(thread_id)s AND {board_vis}
              ))
              AND (%(task_id)s::bigint IS NULL OR m.task_id=%(task_id)s OR EXISTS (
                  SELECT 1 FROM page_files f JOIN tasks t ON t.id=f.task_id
                  WHERE f.media_id=m.id AND t.id=%(task_id)s AND {task_vis}
              ) OR EXISTS (
                  SELECT 1 FROM page_files f JOIN board_posts p ON p.id=f.board_post_id
                  JOIN board_threads b ON b.id=p.thread_id
                  WHERE f.media_id=m.id AND b.task_id=%(task_id)s AND {board_vis}
              ))
            ORDER BY m.uploaded_at DESC,m.id DESC
            LIMIT %(fetch_limit)s""",
        params,
    )
    if not rows:
        return []
    media_ids = [r["id"] for r in rows]
    board_refs = await all_rows(
        conn,
        f"""SELECT f.media_id,f.position,f.item_index,f.part,p.id AS post_id,p.blocks,
                   b.id AS thread_id,b.title AS thread_title,b.task_id,b.ticket_url
            FROM page_files f
            JOIN board_posts p ON p.id=f.board_post_id
            JOIN board_threads b ON b.id=p.thread_id
            WHERE f.media_id=ANY(%(ids)s) AND {board_vis}
            ORDER BY p.id DESC""",
        {"ids": media_ids, "person_id": person_id},
    )
    task_refs = await all_rows(
        conn,
        f"""SELECT f.media_id,f.position,f.item_index,f.part,t.id AS task_id,t.title AS task_title,tp.blocks
            FROM page_files f
            JOIN tasks t ON t.id=f.task_id
            LEFT JOIN task_pages tp ON tp.task_id=t.id
            WHERE f.media_id=ANY(%(ids)s) AND {task_vis}
            ORDER BY t.id DESC""",
        {"ids": media_ids, "person_id": person_id},
    )
    refs_by_id: dict[int, list[dict]] = {}
    for ref in board_refs:
        if ref["part"] != 0:
            continue
        label, caption = _block_meta(ref["blocks"], ref["position"], ref["item_index"])
        refs_by_id.setdefault(ref["media_id"], []).append({
            "kind": "board_thread",
            "thread_id": ref["thread_id"],
            "post_id": ref["post_id"],
            "title": ref["thread_title"],
            **({"label": label} if label else {}),
            **({"caption": caption} if caption else {}),
            **({"task_id": ref["task_id"]} if ref["task_id"] else {}),
            **({"ticket_url": ref["ticket_url"]} if ref["ticket_url"] else {}),
            "url": f"{base_url}/web/board/t/{ref['thread_id']}#p{ref['post_id']}",
        })
    for ref in task_refs:
        if ref["part"] != 0:
            continue
        label, caption = _block_meta(ref["blocks"], ref["position"], ref["item_index"])
        refs_by_id.setdefault(ref["media_id"], []).append({
            "kind": "task",
            "task_id": ref["task_id"],
            "title": ref["task_title"],
            **({"label": label} if label else {}),
            **({"caption": caption} if caption else {}),
            "url": f"{base_url}/t/{ref['task_id']}",
        })
    terms = [part.casefold() for part in (query or "").split() if part.strip()]
    items = []
    for row in rows:
        references = refs_by_id.get(row["id"], [])[:5]
        title = row["title"] or next((r.get("label", "") for r in references if r.get("label")), "")
        caption = row["caption"] or next((r.get("caption", "") for r in references if r.get("caption")), "")
        if terms:
            haystack = " ".join([
                row["public_id"],
                row["media_type"],
                title,
                caption,
                " ".join(row["tags"] or ()),
                row["source_url"] or "",
                " ".join(
                    " ".join(filter(None, (r.get("title"), r.get("label"), r.get("caption"), r.get("ticket_url"))))
                    for r in references
                ),
            ]).casefold()
            if not all(term in haystack for term in terms):
                continue
        items.append({
            "media_id": row["public_id"],
            "kind": "video" if row["media_type"].startswith("video/") else "image",
            "media_type": row["media_type"],
            "size": row["size"],
            "title": title,
            "caption": caption,
            "tags": list(row["tags"] or ()),
            "visibility": row["effective_visibility"],
            "uploaded_at": row["uploaded_at"],
            "task_id": row["task_id"],
            "source_url": row["source_url"],
            "media_url": f"{base_url}/web/media/{row['public_id']}",
            "references": references,
        })
        if len(items) >= limit:
            break
    return items


async def cleanup(ctx):
    retention = timedelta(days=ctx.workspace.config.pages.media_retention_days)
    async with ctx.pool.connection() as conn:
        await conn.execute("""WITH candidates AS (
            SELECT m.id FROM media_uploads m WHERE m.referenced_at IS NOT NULL AND m.unreferenced_since IS NULL
                AND NOT EXISTS (SELECT 1 FROM page_files f WHERE f.media_id=m.id)
            FOR UPDATE SKIP LOCKED
        )
        UPDATE media_uploads SET unreferenced_since=clock_timestamp() WHERE id IN (SELECT id FROM candidates)""")
        await conn.execute("""WITH candidates AS (
            SELECT m.id FROM media_uploads m WHERE m.unreferenced_since IS NOT NULL
                AND EXISTS (SELECT 1 FROM page_files f WHERE f.media_id=m.id)
            FOR UPDATE SKIP LOCKED
        )
        UPDATE media_uploads SET unreferenced_since=NULL WHERE id IN (SELECT id FROM candidates)""")
        await conn.execute("""WITH expired AS (
            SELECT id FROM media_uploads
            WHERE (referenced_at IS NULL AND expires_at<=clock_timestamp())
                OR (referenced_at IS NOT NULL AND unreferenced_since<=clock_timestamp()-%(retention)s)
            FOR UPDATE SKIP LOCKED
        )
        DELETE FROM media_uploads m USING expired e WHERE m.id=e.id
            AND ((m.referenced_at IS NULL AND m.expires_at<=clock_timestamp())
                OR (m.referenced_at IS NOT NULL AND m.unreferenced_since<=clock_timestamp()-%(retention)s))
            AND NOT EXISTS (SELECT 1 FROM page_files f WHERE f.media_id=m.id)""", {"retention": retention})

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


async def create(conn, ctx, token, media_type, size, sha256):
    key = secrets.token_urlsafe(32)
    row = await one(conn, """INSERT INTO media_uploads
        (public_id,key_hash,token_id,person_id,media_type,size,sha256,expires_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+%s)
        RETURNING public_id,expires_at""",
        ("upl_" + secrets.token_urlsafe(18), digest(key), token["id"], token["person_id"],
         media_type, size, sha256, TTL))
    return row, key


async def upload(conn, key, *, lock=False):
    row = await one(conn, """SELECT id,public_id,media_type,size,sha256,uploaded_at,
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
        await conn.execute("UPDATE media_uploads SET data=%s,uploaded_at=clock_timestamp() WHERE id=%s",
                           (body_bytes, row["id"]))
    return {"upload_id": row["public_id"], **{key: row[key] for key in ("size", "sha256", "media_type")}}


def refs(blocks):
    result = []
    for position, block in enumerate(blocks):
        if block["kind"] == "image" and "upload" in (block.get("image") or {}):
            result.append((position, 0, block["image"]["upload"], "image"))
        if block["kind"] == "video":
            if "upload" in (block.get("video") or {}):
                result.append((position, 0, block["video"]["upload"], "video"))
            if isinstance(block.get("poster"), dict) and "upload" in block["poster"]:
                result.append((position, 1, block["poster"]["upload"], "image"))
    return result


def _field(block, part):
    return "poster" if part else block["kind"]


async def hash_blocks(conn, person_id, blocks):
    result = [dict(block) for block in blocks]
    for position, part, upload_id, _ in refs(blocks):
        row = await one(conn, "SELECT sha256,media_type FROM media_uploads WHERE public_id=%s AND person_id=%s",
                        (upload_id, person_id))
        if not row:
            raise ValueError(f"The upload {upload_id} was not found or expired.")
        result[position][_field(result[position], part)] = row
    return result


def without_refs(blocks):
    result = [dict(block) for block in blocks]
    for position, part, _, _ in refs(blocks):
        if part:
            result[position]["poster"] = True
        else:
            del result[position][_field(result[position], part)]
            if result[position]["kind"] == "video":
                result[position]["poster"] = False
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
        (person_id, list({ref[2] for ref in references})))
    records = {row["public_id"]: row for row in rows}
    for position, part, upload_id, kind in references:
        row = records.get(upload_id)
        if not row or row["expired"]:
            raise ValueError(f"The upload {upload_id} was not found or expired.")
        if not row["uploaded_at"]:
            raise ValueError(f"The upload {upload_id} has no file yet.")
        if not row["media_type"].startswith(kind + "/"):
            raise ValueError(f"The upload {upload_id} is not a {kind} file.")
        await conn.execute("""INSERT INTO page_files
            (task_id,ask_id,board_post_id,position,part,media_type,media_id) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (task_id, ask_id, board_post_id, position, part, row["media_type"], row["id"]))
    await conn.execute("""UPDATE media_uploads SET referenced_at=clock_timestamp(),unreferenced_since=NULL
        WHERE id=ANY(%s)""", ([row["id"] for row in rows],))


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

"""Exercise private uploads through the agent and page routes."""

import asyncio
import struct
import zlib
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest

from illo.db import all_rows, one
from illo.ledger import tokens
from illo.tasks.pages import media, outside
from tests.asks.test_request_pages import ASK, login
from tests.mcp.client import AgentClient
from tests.tasks.test_pages import ctx as ctx
from tests.tasks.test_pages import make


def png(width=1):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, 1, 8, 0, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(bytes(width + 1))) + chunk(b"IEND", b""))


def box(tag, data):
    return struct.pack(">I4s", len(data) + 8, tag) + data


def mp4(*entries, handler=b"vide"):
    ftyp = box(b"ftyp", b"isom" + bytes(4) + b"isom")
    entries = entries or (b"avc1",)
    stsd = box(b"stsd", struct.pack(">II", 0, len(entries)) + b"".join(box(entry, b"") for entry in entries))
    mdia = box(b"mdia", box(b"hdlr", bytes(8) + handler) + box(b"minf", box(b"stbl", stsd)))
    return ftyp + box(b"moov", box(b"trak", mdia))


PNG = png()
VIDEO = mp4()
PNG_TYPE = "image/png"
VIDEO_TYPE = "video/mp4"


def declared(data, media_type):
    return {"media_type": media_type, "size": len(data), "sha256": sha256(data).hexdigest()}


async def put(http, upload, data, content_type=None, **headers):
    return await http.put(upload["upload_path"], content=data,
                          headers={"Content-Type": content_type or upload["content_type"], **headers})


async def uploaded(client, data=PNG, media_type=PNG_TYPE):
    upload = await client.call("media_upload", declared(data, media_type))
    assert (await put(client.http, upload, data)).status_code == 200
    return {"upload": upload["upload_id"]}


def video_block(ref, poster=None):
    return {"kind": "video", "title": "Recording", "video": ref, "description": "The Acme preview.",
            **({"poster": poster} if poster is not None else {})}


async def test_upload_tool_and_put_retry(ctx, app, http, caplog):
    ctx.workspace.config.connect.public_url = "https://agents.example.com"
    client = await AgentClient.create(app, http)
    args = declared(PNG, PNG_TYPE)
    now = datetime.now(UTC)
    upload = await client.call("media_upload", args)
    assert upload["upload_id"].startswith("upl_") and len(upload["upload_id"]) >= 26
    path = upload["upload_path"]
    assert path.startswith("/api/media/")
    assert upload["upload_url"] == "https://agents.example.com" + path
    assert upload["method"] == "PUT"
    assert upload["content_type"] == PNG_TYPE and upload["size"] == len(PNG)
    assert now + timedelta(minutes=59) < datetime.fromisoformat(upload["expires_at"]) < now + timedelta(minutes=61)

    key = path.rsplit("/", 1)[1]
    with caplog.at_level("INFO"):
        first = await put(http, upload, PNG)
        retry = await put(http, upload, PNG)
    assert key not in caplog.text
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json() == {"upload_id": upload["upload_id"], **args}
    async with ctx.pool.connection() as conn:
        row = await one(conn, "SELECT * FROM media_uploads")
        assert row["key_hash"] == tokens.digest(key)
        assert (row["token_id"], row["person_id"]) == (client.token_id, client.person_id)
        assert row["data"] == PNG and row["uploaded_at"] and row["used_at"] is None
        await conn.execute("UPDATE agent_oauth_limits SET attempts=60 WHERE key=%s AND kind='media_upload'",
                           (str(client.token_id),))
    error = await client.call("media_upload", args, error=True)
    assert "60 upload IDs per hour" in error["error"]["message"]


@pytest.mark.parametrize(("data", "media_type", "sent", "header", "status"), [
    (PNG, PNG_TYPE, PNG[:-1], None, 422),
    (PNG, PNG_TYPE, PNG + b"x", None, 413),
    (PNG, PNG_TYPE, PNG[:-1] + b"x", None, 422),
    (PNG, PNG_TYPE, PNG, "image/jpeg", 415),
    (b"GIF89a" + bytes(10), PNG_TYPE, None, None, 415),
    (png(8001), PNG_TYPE, None, None, 415),
    (mp4(b"hvc1"), VIDEO_TYPE, None, None, 415),
    (mp4(b"avc1", b"hvc1"), VIDEO_TYPE, None, None, 415),
    (mp4(handler=b"soun"), VIDEO_TYPE, None, None, 415),
    (VIDEO[:-1], VIDEO_TYPE, None, None, 415),
])
async def test_upload_rejects_mismatched_or_unsupported_bytes(ctx, app, http, data, media_type, sent, header, status):
    client = await AgentClient.create(app, http)
    upload = await client.call("media_upload", declared(data, media_type))
    response = await put(http, upload, data if sent is None else sent, header, **{"Content-Length": "1"})
    assert response.status_code == status
    if media_type == VIDEO_TYPE:
        assert response.json()["error"] == "The file is not an H.264 MP4 video."


async def test_put_stops_reading_at_the_declared_size(ctx, app, http):
    client = await AgentClient.create(app, http)
    upload = await client.call("media_upload", declared(PNG, PNG_TYPE))

    async def body():
        yield PNG
        yield b"x"
        pytest.fail("The server read beyond the declared size plus one byte.")

    assert (await put(http, upload, body())).status_code == 413


def test_mp4_box_sizes_and_count():
    ftyp, moov = mp4(b"avc3")[:20], mp4(b"avc3")[20:]
    large = struct.pack(">I4sQ", 1, b"moov", len(moov) + 8) + moov[8:]
    until_end = box(b"free", b"") + struct.pack(">I4s", 0, b"moov") + moov[8:]
    for data in (ftyp + large, ftyp + until_end):
        media.check_type(data, VIDEO_TYPE)
    for data in (ftyp + large[:-1], ftyp + box(b"free", b"") * 4097 + moov,
                 ftyp + struct.pack(">I4sQ", 1, b"moov", 5) + moov[8:]):
        with pytest.raises(ValueError, match="not an H.264 MP4"):
            media.check_type(data, VIDEO_TYPE)


async def test_binding_expiry_reuse_and_rollback(ctx, app, http):
    client = await AgentClient.create(app, http)
    same_person = await AgentClient.create(app, http, label="Second Acme agent")
    img = await uploaded(client)
    video = await client.call("media_upload", declared(VIDEO, VIDEO_TYPE))
    missing_video = {"upload": video["upload_id"]}
    image = {"kind": "image", "image": img}
    args = {**ASK, "blocks": [image, video_block(missing_video)]}
    error = await client.call("ask_create", args, error=True)
    assert "has no file yet" in error["error"]["message"]
    error = await same_person.call("ask_create", {**ASK, "blocks": [image]}, error=True)
    assert "was not found or expired" in error["error"]["message"]
    error = await client.call("ask_create", {**ASK, "blocks": [video_block(img)]}, error=True)
    assert "is not a video file" in error["error"]["message"]
    error = await client.call("ask_create", {**ASK, "owner": None, "owners": ["ada", "ben"],
                                            "blocks": [image]}, error=True)
    assert error["error"]["message"] == "Use one owner for uploaded files."
    async with ctx.pool.connection() as conn:
        assert not await one(conn, "SELECT 1 FROM asks")
        assert not await one(conn, "SELECT 1 FROM page_files")
        await conn.execute("UPDATE media_uploads SET expires_at=now() WHERE public_id=%s", (video["upload_id"],))
    assert (await put(http, video, VIDEO)).status_code == 404
    error = await client.call("ask_create", args, error=True)
    assert "was not found or expired" in error["error"]["message"]
    first = await client.call("ask_create", {**ASK, "blocks": [image], "source_ref": "acme-ask"})
    replay = await client.call("ask_create", {**args, "source_ref": "acme-ask"})
    assert replay["ask_id"] == first["ask_id"]
    error = await client.call("ask_create", {**ASK, "blocks": [image]}, error=True)
    assert "was already used" in error["error"]["message"]

    async with ctx.pool.connection() as conn:
        row = await one(conn, "SELECT data,used_at FROM media_uploads WHERE public_id=%s", (img["upload"],))
        assert row["data"] is None and row["used_at"]
        assert await one(conn, "SELECT 1 FROM page_files WHERE ask_id=%s AND part=0 AND uploaded",
                         (first["ask_id"],))
        await conn.execute("UPDATE media_uploads SET used_at=now()-interval '8 days' WHERE used_at IS NOT NULL")
    await media.cleanup(ctx)
    async with ctx.pool.connection() as conn:
        assert not await one(conn, "SELECT 1 FROM media_uploads")
        assert await one(conn, "SELECT 1 FROM page_files WHERE ask_id=%s", (first["ask_id"],))


async def test_quota_counts_pending_and_bound_uploads(ctx, app, http, monkeypatch):
    ctx.workspace.config.pages.media_store_mb = 1
    client = await AgentClient.create(app, http)
    data = VIDEO + box(b"mdat", bytes(600 * 1024))
    args = declared(data, VIDEO_TYPE)
    a = await client.call("media_upload", args)
    b = await client.call("media_upload", args)
    responses = await asyncio.gather(put(http, a, data), put(http, b, data))
    assert sorted(response.status_code for response in responses) == [200, 507]
    first, next_upload = (a, b) if responses[0].status_code == 200 else (b, a)
    result = await client.call("ask_create", {**ASK, "blocks": [video_block({"upload": first["upload_id"]})]})
    assert (await put(http, first, data)).status_code == 409
    assert (await put(http, next_upload, data)).status_code == 507

    monkeypatch.setattr(outside, "STORE_BYTES", len(PNG))
    task = await make(ctx)
    async with ctx.pool.connection() as conn:
        await outside.replace(conn, [(0, PNG_TYPE, PNG)], task_id=task["id"])
        await conn.execute("UPDATE asks SET state='cancelled',created_at=now()-interval '91 days' WHERE id=%s",
                           (result["ask_id"],))
    await outside.cleanup(ctx)
    assert (await put(http, next_upload, data)).status_code == 200


async def test_task_and_ask_pages_render_and_serve_video(ctx, app, http):
    ctx.workspace.config.board.coordinator.enabled = False
    client = await AgentClient.create(app, http, agent_key="build")
    task = await make(ctx)
    block = video_block(await uploaded(client, VIDEO, VIDEO_TYPE), await uploaded(client))
    params = {"task": task["id"], "blocks": [block]}
    await client.call("task_page", params)
    await client.call("task_page", params, error=True)
    other_block = video_block(await uploaded(client, VIDEO, VIDEO_TYPE))
    ask = await client.call("ask_create", {**ASK, "blocks": [other_block]})
    async with ctx.pool.connection() as conn:
        rows = await all_rows(conn, "SELECT task_id,ask_id,position,part FROM page_files WHERE uploaded ORDER BY id")
        assert {(r["task_id"], r["ask_id"], r["position"], r["part"]) for r in rows} == {
            (task["id"], None, 0, 0), (task["id"], None, 0, 1), (None, ask["ask_id"], 0, 0)}

    for path in (f"/t/{task['id']}", f"/web/a/{ask['ask_id']}"):
        http.cookies.clear()
        assert (await http.get(path + "/file/0")).status_code == 404
        await login(ctx, http)
        page = await http.get(path)
        assert "media-src 'self'" in page.headers["Content-Security-Policy"]
        assert '<video controls preload="metadata" playsinline' in page.text
        assert 'aria-label="The Acme preview."' in page.text and "autoplay" not in page.text
        result = await http.get(path + "/file/0", headers={"Range": "bytes=4-7"})
        assert result.status_code == 206 and result.content == b"ftyp"
        assert result.headers["Content-Range"] == f"bytes 4-7/{len(VIDEO)}"
        assert result.headers["Content-Length"] == "4"
        assert result.headers["Cache-Control"] == "private, no-store"
        assert result.headers["Accept-Ranges"] == "bytes"
        assert result.headers["Content-Security-Policy"] == "default-src 'none'"
        assert result.headers["X-Content-Type-Options"] == "nosniff"
        assert result.headers["Content-Disposition"] == "inline"
    poster = await http.get(f"/t/{task['id']}/file/0?part=poster")
    assert poster.status_code == 200 and poster.content == PNG
    assert (await http.get(f"/web/a/{ask['ask_id']}/file/0?part=poster")).status_code == 404

    rewrite = video_block(await uploaded(client, VIDEO, VIDEO_TYPE))
    await client.call("task_page", {**params, "blocks": [rewrite]})
    assert (await http.get(f"/t/{task['id']}/file/0?part=poster")).status_code == 404

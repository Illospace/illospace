"""Board media can replay by file hash and keeps one delivery."""

import asyncio

from illo.board import coordinator, escalate
from illo.db import all_rows, one
from tests.asks.test_request_pages import login
from tests.board.test_board import DECISION
from tests.tasks.test_media import PNG, VIDEO, VIDEO_TYPE, box, uploaded, video_block


async def test_board_media_replay_and_ranges(coordinator_ctx, slack, client, http, fake_brain):
    ctx = coordinator_ctx
    await ctx.scheduler.close()
    writer = await client()
    reader = await client("ben")
    ctx.workspace.config.pages.outside_images = True

    async def prepare():
        image = {"kind": "image", "image": await uploaded(writer), "caption": "Preview"}
        video = video_block(await uploaded(writer, VIDEO, VIDEO_TYPE), await uploaded(writer))
        return [image, video]

    blocks = await prepare()
    duplicates = await prepare()
    args = {**DECISION, "mentions": ["person:ben", "agent:studio"], "title": "Review the preview",
            "source_ref": "acme-preview"}
    post, replay = await asyncio.gather(
        writer.call("board_post", {**args, "blocks": blocks}),
        writer.call("board_post", {**args, "blocks": duplicates}),
    )
    assert replay == post
    assert await writer.call("board_post", {**args, "blocks": blocks}) == post
    assert await writer.call("board_post", {**args, "blocks": duplicates}) == post
    async with ctx.pool.connection() as conn:
        assert (await one(conn, "SELECT count(*) AS n FROM board_posts"))["n"] == 1
        assert (await one(conn, "SELECT count(*) AS n FROM asks"))["n"] == 1
        assert (await one(conn, "SELECT count(*) AS n FROM media_uploads WHERE referenced_at IS NULL"))["n"] == 3
        assert not await one(conn, "SELECT 1 FROM agent_oauth_limits WHERE kind='board_image_fetch'")
        assert await all_rows(conn, "SELECT position,part FROM page_files ORDER BY position,part") == [
            {"position": 0, "part": 0}, {"position": 1, "part": 0}, {"position": 1, "part": 1}]
        stored = (await one(conn, "SELECT blocks FROM board_posts"))["blocks"]
        assert stored[0] == {"kind": "image", "title": "", "caption": "Preview", "alt": ""}
        assert stored[1] == {"kind": "video", "title": "Recording", "description": "The Acme preview.", "poster": True}
        assert await all_rows(conn, "SELECT post_id,target_ref FROM board_wakes") == [
            {"post_id": post["post_id"], "target_ref": "agent:studio"}]

    fake_brain.script = [{"name": "need_ask_person", "arguments": {
        "person": "person:ben", "format": "card", "summary": "Pick a date for the Acme release.",
    }}]
    await coordinator.run_coordinator(ctx)
    await escalate.send_due(ctx)
    assert await writer.call("board_post", {**args, "blocks": duplicates}) == post
    await escalate.send_due(ctx)
    assert len(slack.roots()) == 1
    assert "upload" not in str(slack.roots()[0]) and "The Acme preview." not in str(slack.roots()[0])

    thread = post["thread_id"]
    read = await reader.call("board_read", {"thread_id": thread})
    assert read["posts"][0]["blocks"] in [
        [{"kind": "image", "caption": "Preview", "alt": "", "stored": True, "media_id": group[0]["image"]["upload"]},
         {"kind": "video", "title": "Recording", "description": "The Acme preview.", "stored": True, "poster": True,
          "media_id": group[1]["video"]["upload"]}]
        for group in (blocks, duplicates)]
    prefix = f"/web/board/t/{thread}"
    file = f"{prefix}/file/{post['post_id']}"
    await login(ctx, http)
    page = await http.get(prefix)
    assert "media-src 'self'" in page.headers["Content-Security-Policy"]
    assert f'src="{file}/1" poster="{file}/1?part=poster"' in page.text
    assert (await http.get(file + "/0")).content == (await http.get(file + "/1?part=poster")).content == PNG
    for header, content, content_range in [
        ("bytes=0-3", VIDEO[:4], f"bytes 0-3/{len(VIDEO)}"),
        ("bytes=4-", VIDEO[4:], f"bytes 4-{len(VIDEO) - 1}/{len(VIDEO)}"),
        ("bytes=-4", VIDEO[-4:], f"bytes {len(VIDEO) - 4}-{len(VIDEO) - 1}/{len(VIDEO)}"),
    ]:
        response = await http.get(file + "/1", headers={"Range": header})
        assert response.status_code == 206 and response.content == content
        assert response.headers["Content-Range"] == content_range
        assert int(response.headers["Content-Length"]) == len(content)
    for header in ("bytes=0-1,2-3", "bytes=xyz", "bytes=4-2"):
        response = await http.get(file + "/1", headers={"Range": header})
        assert response.status_code == 200 and response.content == VIDEO
    for header in ("bytes=9000-", "bytes=-0", f"bytes={'9' * 5000}-"):
        response = await http.get(file + "/1", headers={"Range": header})
        assert response.status_code == 416 and response.headers["Content-Range"] == f"bytes */{len(VIDEO)}"


async def test_two_board_posts_reuse_media_and_count_bytes_once(coordinator_ctx, client):
    ctx = coordinator_ctx
    ctx.workspace.config.pages.media_store_mb = 1
    writer = await client()
    same_person = await client()
    other_person = await client('ben')
    data = VIDEO + box(b'mdat', bytes(600 * 1024))
    video, image = await uploaded(writer, data, VIDEO_TYPE), await uploaded(writer)
    blocks = [{"kind": "image", "image": image}, video_block(video, image)]
    first = await writer.call('board_post', {'title': 'Acme review', 'text': 'First preview.', 'blocks': blocks})
    reply = {'thread_id': first['thread_id'], 'text': 'Second preview.', 'blocks': blocks, 'source_ref': 'acme-review'}
    error = await other_person.call('board_post', reply, error=True)
    assert 'was not found or expired' in error['error']['message']
    second = await same_person.call('board_post', reply)
    assert second['post_id'] != first['post_id']
    assert await same_person.call('board_post', reply) == second
    extra = VIDEO + box(b'mdat', bytes(400 * 1024))
    await uploaded(writer, extra, VIDEO_TYPE)
    async with ctx.pool.connection() as conn:
        rows = await all_rows(conn, """SELECT m.public_id,count(*) AS refs,count(f.data) AS copies
            FROM media_uploads m JOIN page_files f ON f.media_id=m.id GROUP BY m.id ORDER BY m.id""")
        assert rows == [{"public_id": video['upload'], "refs": 2, "copies": 0},
                        {"public_id": image['upload'], "refs": 4, "copies": 0}]
        assert (await one(conn, 'SELECT sum(octet_length(data)) AS bytes FROM media_uploads'))['bytes'] == (
            len(data) + len(PNG) + len(extra))

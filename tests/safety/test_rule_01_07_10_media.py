"""Keep upload and file access with the people who can use them."""

import pytest

from illo.db import one
from illo.ledger import tokens
from illo.tasks import pages
from tests.asks.test_request_pages import ASK, login
from tests.mcp.client import AgentClient
from tests.tasks.test_media import VIDEO, VIDEO_TYPE, declared, put, uploaded, video_block
from tests.tasks.test_pages import ANA, make


async def test_private_board_media_needs_a_visible_session(app, http):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    client = await AgentClient.create(app, http)
    video = await uploaded(client, VIDEO, VIDEO_TYPE)
    poster = await uploaded(client)
    post = await client.call("board_post", {"title": "Acme review", "text": "Review the recording.",
                                            "visibility": "private", "blocks": [video_block(video, poster)]})
    path = f"/web/board/t/{post['thread_id']}/file/{post['post_id']}/0"

    for person in (None, "ben", "ada"):
        http.cookies.clear()
        if person:
            await login(ctx, http, person)
        expected = 206 if person == "ada" else 404
        for suffix in ("", "?part=poster"):
            result = await http.get(path + suffix, headers={"Range": "bytes=0-1"})
            assert result.status_code == expected
            if expected == 404:
                assert "Content-Range" not in result.headers
                assert "Accept-Ranges" not in result.headers
        result = await http.get(f"/web/media/{video['upload']}", headers={"Range": "bytes=0-1"})
        assert result.status_code == expected
        if expected == 404:
            assert "Accept-Ranges" not in result.headers


async def test_media_tool_needs_agent_and_pages(app, http):
    ctx = app.state.ctx
    agent = await AgentClient.create(app, http)
    async with ctx.pool.connection() as conn:
        key = await tokens.create(conn, agent.person_id, "Acme collector", ["collector"])
    collector = AgentClient(app, http, key, None, agent.person_id)
    ctx.workspace.config.pages.enabled = True
    args = declared(VIDEO, VIDEO_TYPE)
    for client, allowed in ((collector, False), (agent, True)):
        result = (await client.rpc("tools/list")).json()["result"]
        assert ("media_upload" in {tool["name"] for tool in result["tools"]}) is allowed
        if not allowed:
            await client.call("media_upload", args, error=True)
    upload = await agent.call("media_upload", args)
    ctx.workspace.config.pages.enabled = False
    result = (await agent.rpc("tools/list")).json()["result"]
    assert "media_upload" not in {tool["name"] for tool in result["tools"]}
    await agent.call("media_upload", args, error=True)
    assert (await put(http, upload, VIDEO)).status_code == 404


async def test_model_cannot_bind_agent_upload(app, http):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    task = await make(ctx)
    client = await AgentClient.create(app, http)
    blocks = [video_block(await uploaded(client, VIDEO, VIDEO_TYPE))]
    async with ctx.pool.connection() as conn:
        with pytest.raises(ValueError, match="Only an agent can use an uploaded file"):
            await pages.write(conn, ctx, ANA, {"task": task["id"], "blocks": blocks})
        assert not await one(conn, "SELECT 1 FROM page_files")
        assert not await one(conn, "SELECT 1 FROM media_uploads WHERE referenced_at IS NOT NULL")
    assert "media_upload" not in ctx.registry.tools


@pytest.mark.parametrize("owner_type", ("board", "ask", "task"))
async def test_direct_media_follows_reference_access(app, http, owner_type):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    ctx.workspace.config.board.coordinator.enabled = False
    client = await AgentClient.create(app, http, agent_key="build")
    video = await uploaded(client, VIDEO, VIDEO_TYPE)
    path = f"/web/media/{video['upload']}"
    blocks = [video_block(video)]

    anonymous = await http.get(path)
    assert anonymous.status_code == 404
    await login(ctx, http, "ada")
    result = await http.get(path)
    assert result.status_code == 200 and result.content == VIDEO
    await login(ctx, http, "ben")
    result = await http.get(path)
    assert result.status_code == 404 and result.content == anonymous.content

    if owner_type == "board":
        await client.call("board_post", {"title": "Acme review", "text": "Review the recording.", "blocks": blocks})
    elif owner_type == "ask":
        await client.call("ask_create", {**ASK, "blocks": blocks})
    else:
        task = await make(ctx)
        await client.call("task_page", {"task": task["id"], "blocks": blocks})

    result = await http.get(path)
    assert result.status_code == 200 and result.content == VIDEO
    result = await http.get(path, headers={"Range": "bytes=4-7"})
    assert result.status_code == 206 and result.content == b"ftyp"
    assert result.headers["Content-Range"] == f"bytes 4-7/{len(VIDEO)}"
    assert result.headers["Cache-Control"] == "private, no-store"
    assert result.headers["Content-Security-Policy"] == "default-src 'none'"
    assert result.headers["X-Content-Type-Options"] == "nosniff"
    assert result.headers["Content-Disposition"] == "inline"
    ctx.workspace.config.pages.enabled = False
    assert (await http.get(path)).status_code == 404

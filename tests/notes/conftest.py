"""Note tests write only to a temporary workspace."""

import shutil

import pytest

from illo.workspace import load_workspace
from tests.tool_results import read_result


@pytest.fixture
async def note_ctx(app, tmp_path):
    ctx = app.state.ctx
    root = tmp_path / "workspace"
    shutil.copytree(ctx.workspace.root, root)
    ctx.config.workspace_dir = root
    ctx.workspace = load_workspace(root)
    return ctx


@pytest.fixture
async def rpc_token(rpc_token, app):
    run, token = rpc_token
    async with app.state.ctx.pool.connection() as conn:
        await conn.execute("UPDATE runs SET profile='person_dm' WHERE id=%s", (run["id"],))
    run["profile"] = "person_dm"
    return run, token


@pytest.fixture
async def proposal(note_ctx, rpc, rpc_token):
    run, token = rpc_token
    async with note_ctx.pool.connection() as conn:
        await conn.execute("UPDATE runs SET personal_read=true WHERE id=%s", (run["id"],))
    response = await rpc(
        token,
        "tools/call",
        {
            "name": "note_save",
            "arguments": {
                "title": "Launch decision",
                "text": "Acme ships on Tuesday.",
                "about": "Launch",
            },
        },
    )
    result = read_result(response.json()["result"])
    assert result["decision"] == "draft"
    from illo.db import one

    async with note_ctx.pool.connection() as conn:
        return await one(
            conn, "SELECT * FROM memory_changes WHERE id=%s", (result["result"]["change_id"],)
        )

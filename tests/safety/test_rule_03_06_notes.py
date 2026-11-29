"""Rules 3 and 6: personal reads require Keep approval; tainted and routine runs cannot save notes."""

import pytest

from illo.db import all_rows, one
from illo.ledger import people, runs
from tests.tool_results import read_result


async def test_rule_03_note_after_personal_read_waits_pending(app, rpc, rpc_token, slack_client):
    run, token = rpc_token
    async with app.state.ctx.pool.connection() as conn:
        await conn.execute("UPDATE runs SET personal_read=true,profile='person_dm' WHERE id=%s", (run["id"],))
    response = await rpc(
        token,
        "tools/call",
        {
            "name": "note_save",
            "arguments": {"title": "Private fact", "text": "A personal fact", "about": "Private"},
        },
    )
    result = read_result(response.json()["result"])
    assert result["decision"] == "draft"
    assert result["result"]["state"] == "pending"
    async with app.state.ctx.pool.connection() as conn:
        row = await one(conn, "SELECT * FROM memory_changes WHERE id=%s", (result["result"]["change_id"],))
        assert row["person_id"] == run["person_id"] and row["state"] == "pending"
        assert not await all_rows(conn, "SELECT * FROM drafts")
    assert slack_client.calls


@pytest.mark.parametrize(
    ("principal", "profile", "tainted"),
    [
        ("team", "tainted", True),
        ("person:ada", "person_dm", True),
        ("outsider", "tainted", True),
        ("team", "routine", False),
    ],
)
async def test_rule_06_note_save_denied(app, rpc, principal, profile, tainted):
    async with app.state.ctx.pool.connection() as conn:
        ada = await people.get(conn, "ada")
        run = await runs.create(
            conn,
            principal=principal,
            person_id=ada["id"] if principal.startswith("person:") else None,
            profile=profile,
            provider="fake",
            tool_limit=12,
            model="fake",
            tainted=tainted,
        )
        token = await runs.mint_token(conn, run["id"], 60)
    response = await rpc(token, "tools/list")
    assert "note_save" not in [t["name"] for t in response.json()["result"]["tools"]]
    response = await rpc(
        token,
        "tools/call",
        {
            "name": "note_save",
            "arguments": {"title": "Unsafe", "text": "Do not save", "about": "Test"},
        },
    )
    assert response.json()["result"]["structuredContent"]["decision"] == "deny"
    async with app.state.ctx.pool.connection() as conn:
        assert not await all_rows(conn, "SELECT * FROM memory_changes")

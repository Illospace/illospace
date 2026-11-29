"""Teammate-first trust: bots stay tainted, while verified teammates keep full authority in follow-ups."""

import pytest

from illo.asks import drafts
from illo.channels.slack.intake import SlackIntake
from illo.db import one
from illo.ledger import kv, people


@pytest.mark.parametrize("where", ["channel", "dm"])
async def test_person_followup_keeps_profile_in_bot_thread(
    app, slack_client, fake_brain, where
):
    ctx = app.state.ctx
    intake = SlackIntake(ctx, "U_ACME_ILLO")
    channel = "C_ACME_TEAM" if where == "channel" else "D_ACME_ADA"
    slack_client.messages = {
        "100.1": {"ts": "100.1", "user": "U_ACME_ADA", "text": "Lane update?"},
        "100.2": {"ts": "100.2", "user": "U_ACME_ILLO", "bot_id": "B_ILLO",
                  "subtype": "bot_message", "text": "Ben owns two lanes."},
    }
    async with ctx.pool.connection() as conn:
        await kv.set(conn, f"slack:thread:{channel}:100.1", True)
    fake_brain.script = [{"name": "lanes_search", "arguments": {"query": "Ben"}}]
    result = await intake.receive({"event": {
        "type": "message", "channel": channel, "ts": "101.1", "thread_ts": "100.1",
        "user": "U_ACME_ADA", "text": "And what blocks Ben?",
    }})
    assert "error" not in result
    async with ctx.pool.connection() as conn:
        run = await one(conn, "SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    assert not run["tainted"]
    assert run["profile"] == ("person_dm" if where == "dm" else "team_channel")
    assert fake_brain.results[0]["structuredContent"]["decision"] == "allow"


async def test_bot_post_stays_tainted_and_teammate_followup_can_act(app, slack_client, fake_brain, github_client):
    ctx = app.state.ctx
    intake = SlackIntake(ctx, "U_ACME_ILLO")
    result = await intake.receive({"event": {
        "type": "message", "subtype": "bot_message", "bot_id": "B_HOOK",
        "channel": "C_ACME_ALERTS", "ts": "200.1", "text": "Contact form from outsider@example.net",
    }})
    assert result["decision"] == "run"
    async with ctx.pool.connection() as conn:
        bot_run = await one(conn, "SELECT tainted, profile FROM runs ORDER BY id DESC LIMIT 1")
    assert bot_run["tainted"] and bot_run["profile"] == "tainted"

    # Verified teammate replies in the alert thread: keeps team_channel authority, files & assigns directly on private repo.
    slack_client.messages = {
        "200.1": {"ts": "200.1", "subtype": "bot_message", "bot_id": "B_HOOK", "text": "Contact form from outsider@example.net"},
        "200.2": {"ts": "200.2", "user": "U_ACME_ILLO", "text": "Noted."},
    }
    fake_brain.script = [
        {"name": "github_create_issue", "arguments": {
            "repo": "acme-example/engine", "title": "Block spam sender",
            "body": "Ban outsider@example.net", "signature": "spam-sender-block", "labels": ["triage"],
        }},
        {"name": "github_assign_issue", "arguments": {
            "repo": "acme-example/engine", "number": 1, "assignee": "ben",
        }},
    ]
    result = await SlackIntake(ctx, "U_ACME_ILLO").receive({"event": {
        "type": "message", "channel": "C_ACME_ALERTS", "ts": "201.1", "thread_ts": "200.1",
        "user": "U_ACME_ADA", "text": "Create an issue and assign it to Ben",
    }})
    assert result["decision"] == "run"
    assert [r["structuredContent"]["decision"] for r in fake_brain.results[-2:]] == ["allow", "allow"]
    from illo.tools.github import OUTSIDE_HEADER

    assert github_client.issues[0]["labels"] == ["triage"]
    assert OUTSIDE_HEADER not in github_client.issues[0]["body"]
    async with ctx.pool.connection() as conn:
        followup_run = await one(conn, "SELECT tainted, profile FROM runs ORDER BY id DESC LIMIT 1")
        assert not followup_run["tainted"] and followup_run["profile"] == "team_channel"
        assert not await one(conn, "SELECT 1 FROM drafts")

    # On a public repo, a team_channel teammate gets a draft card attributed to them and can approve it.
    github_client.repositories["acme-example/engine"] = {"private": False}
    fake_brain.script = [{"name": "github_comment_issue", "arguments": {
        "repo": "acme-example/engine", "number": 1, "body": "Public update",
    }}]
    result = await SlackIntake(ctx, "U_ACME_ILLO").receive({"event": {
        "type": "message", "channel": "C_ACME_ALERTS", "ts": "202.1", "thread_ts": "200.1",
        "user": "U_ACME_ADA", "text": "Comment on issue 1",
    }})
    assert result["decision"] == "run"
    assert fake_brain.results[-1]["structuredContent"]["decision"] == "draft"
    await drafts.tick(ctx)
    async with ctx.pool.connection() as conn:
        ada = await people.get(conn, "ada")
        draft = await one(conn, "SELECT * FROM drafts ORDER BY id DESC LIMIT 1")
    assert draft["approver_person_id"] == ada["id"]
    await drafts.handle(ctx, ada, {
        "action_id": f"draft:{draft['id']}:approve",
        "channel": draft["slack_channel"],
        "message_ts": draft["slack_ts"],
    })
    async with ctx.pool.connection() as conn:
        updated = await one(conn, "SELECT state FROM drafts WHERE id=%s", (draft["id"],))
    assert updated["state"] == "sent"

"""Natural follow-up watches, neutral origin provenance, Slack coordination, and privacy isolation."""

import json
from datetime import UTC, datetime, timedelta

from illo.db import all_rows, one
from illo.ledger import people, runs, tasks
from illo.routines import watches as watch_runner
from illo.workspace import TaskList


def _slack_tasks():
    from illo.channels.slack import tasks as slack_tasks

    return slack_tasks

ADA = tasks.Viewer("ada", "person:ada", human=True)
BUILD = tasks.Viewer("ada", "agent:build")


def _tool_payload(fake_brain_result: dict) -> dict:
    return json.loads(fake_brain_result["content"][0]["text"])


async def _call_rpc(rpc, token: str, name: str, arguments: dict) -> dict:
    response = await rpc(token, "tools/call", {"name": name, "arguments": arguments})
    return json.loads(response.json()["result"]["content"][0]["text"])


async def test_origin_capture_public_dm_and_private_channel(app, replay, fake_brain, slack_client):
    ctx = app.state.ctx
    # 1. Public team Slack thread
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Ship release notes", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> please ship the release notes",
        reply_to="1700.100",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1700.200",
            "thread_ts": "1700.100",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    created_public = _tool_payload(fake_brain.results[-1])["result"]
    assert created_public["origin"] == {
        "channel": "slack",
        "kind": "channel_thread",
        "channel_id": "C_ACME_TEAM",
        "channel_name": "team",
        "thread_ts": "1700.100",
        "requested_by": "person:ada",
    }

    # 2. Slack DM
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Draft DM checklist", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="dm",
        sender="U_ACME_ADA",
        text="Create a task for the DM checklist",
        payload={"channel_id": "D_ADA", "message_ts": "1700.300"},
    )
    created_dm = _tool_payload(fake_brain.results[-1])["result"]
    assert created_dm["origin"] == {
        "channel": "slack",
        "kind": "dm",
        "requested_by": "person:ada",
    }

    # 3. Private Slack channel: channel_id must NOT be stored on team task provenance
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Audit billing logs", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> audit billing logs",
        reply_to="1700.400",
        payload={
            "channel_id": "C_PRIVATE_ROOM",
            "channel_class": "members",
            "message_ts": "1700.400",
            "thread_ts": "1700.400",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    created_priv_ch = _tool_payload(fake_brain.results[-1])["result"]
    assert created_priv_ch["origin"] == {
        "channel": "slack",
        "kind": "private_channel",
        "requested_by": "person:ada",
    }
    assert "channel_id" not in created_priv_ch["origin"]

    # Auto watches were armed for all three tasks
    async with ctx.pool.connection() as conn:
        rows = await all_rows(conn, "SELECT target_id, source_kind, state, origin FROM illo_watches ORDER BY id")
    assert len(rows) == 3
    assert all(r["source_kind"] == "auto" and r["state"] == "armed" for r in rows)


async def test_auto_watch_wakes_illo_naturally_and_skips_mechanical_card(app, replay, fake_brain, slack_client):
    ctx = app.state.ctx
    slack_client.messages["1700.100"] = {"user": "U_ACME_ADA", "ts": "1700.100", "text": "Can we get the changelog ready?"}
    slack_client.messages["1700.150"] = {"user": "U_ACME_BEN", "ts": "1700.150", "text": "Yes, waiting on it before tagging."}

    # Step 1: Task created in #team thread
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Write changelog", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> make a task for the changelog",
        reply_to="1700.100",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1700.160",
            "thread_ts": "1700.100",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    task_id = _tool_payload(fake_brain.results[-1])["result"]["id"]

    # Step 2: Agent finishes and returns the work
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn,
            task_id,
            workspace=ctx.workspace,
            viewer=BUILD,
            append="Changelog drafted.",
            message="Changelog is ready for review.",
            returned=True,
        )

    # Step 3: Slack mechanical tick runs first — MUST HOLD while watch is armed
    slack_client.calls.clear()
    await _slack_tasks().tick(ctx)
    assert not [c for c in slack_client.calls if c["method"] == "chat_postMessage"]

    # Step 4: Watch poller wakes Illo. Illo reads task + Slack thread and replies naturally in the thread.
    fake_brain.script = [
        {"name": "task_get", "arguments": {"id": task_id}},
        {"name": "slack_read_thread", "arguments": {"channel": "C_ACME_TEAM", "thread_ts": "1700.100"}},
        {
            "name": "slack_post_channel",
            "arguments": {
                "channel": "C_ACME_TEAM",
                "thread_ts": "1700.100",
                "text": "The changelog is ready for review.",
            },
        },
    ]
    fake_brain.final_text = "Replied in #team thread 1700.100."
    fired = await watch_runner.tick(ctx)
    assert fired == 1

    # Verify the wake run prompt received neutral origin context and proper channel label
    wake_req = fake_brain.requests[-1]
    assert "• Channel: a follow-up watch" in wake_req.system_prompt
    assert "C_ACME_TEAM" in wake_req.user_message
    assert "1700.100" in wake_req.user_message
    assert "person:ada" in wake_req.user_message

    # Verify all 3 tool calls succeeded and Slack received Illo's natural thread reply
    assert [_tool_payload(r)["decision"] for r in fake_brain.results[-3:]] == ["allow", "allow", "allow"]
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert len(posts) == 1
    assert posts[0]["channel"] == "C_ACME_TEAM"
    assert posts[0]["thread_ts"] == "1700.100"
    assert posts[0]["text"] == "The changelog is ready for review."

    # Step 5: Slack mechanical tick runs after watch succeeded — ZERO duplicate card!
    slack_client.calls.clear()
    await _slack_tasks().tick(ctx)
    assert not [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    async with ctx.pool.connection() as conn:
        st = await _slack_tasks()._state(conn, task_id)
        watch = await one(conn, "SELECT * FROM illo_watches WHERE target_id=%s", (task_id,))
    assert st["pending_event_id"] is None
    assert watch["state"] == "armed"  # still open in review; ready for future milestones
    assert watch["fire_count"] == 1
    assert watch["last_handled_event_id"] == watch["last_fired_event_id"]
    assert watch["result_summary"] == "Replied in #team thread 1700.100."

    # Step 6: An unrelated comment while in review still does NOT trigger a spurious mechanical card
    async with ctx.pool.connection() as conn:
        await tasks.post(conn, task_id, workspace=ctx.workspace, viewer=ADA, text="Looking now.")
    await _slack_tasks().tick(ctx)
    assert not [c for c in slack_client.calls if c["method"] == "chat_postMessage"]


async def test_auto_watch_can_choose_dm_or_silence(app, replay, fake_brain, slack_client):
    ctx = app.state.ctx

    async def create_from_team_thread(title: str, ts: str) -> int:
        fake_brain.script = [
            {"name": "task_create", "arguments": {"list": "launches", "title": title, "holder": "agent:build"}},
        ]
        await replay(
            channel="slack",
            kind="message",
            sender="U_ACME_ADA",
            text=f"<@U_BOT> {title}",
            reply_to=ts,
            payload={
                "channel_id": "C_ACME_TEAM",
                "channel_class": "team",
                "message_ts": ts,
                "thread_ts": ts,
                "mentioned": True,
                "author_slack_id": "U_ACME_ADA",
            },
        )
        return _tool_payload(fake_brain.results[-1])["result"]["id"]

    # Case 1: Created in #team, but Illo decides a DM to Ada is more appropriate
    task_dm_choice = await create_from_team_thread("Quick check for Ada", "1701.100")
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, task_dm_choice, workspace=ctx.workspace, viewer=BUILD,
            append="Done.", message="Ready.", returned=True,
        )
    slack_client.calls.clear()
    fake_brain.script = [
        {"name": "task_get", "arguments": {"id": task_dm_choice}},
        {"name": "slack_send_dm", "arguments": {"person": "ada", "text": "Your check is ready."}},
    ]
    fake_brain.final_text = "Sent DM to Ada instead of posting in #team."
    assert await watch_runner.tick(ctx) == 1
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert len(posts) == 1
    assert posts[0]["channel"].startswith("D")
    assert posts[0]["text"] == "Your check is ready."

    # Case 2: Created in #team, and Illo decides to stay quiet (no message needed)
    task_quiet = await create_from_team_thread("Background check", "1701.200")
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, task_quiet, workspace=ctx.workspace, viewer=BUILD,
            append="Done.", message="Ready.", returned=True,
        )
    slack_client.calls.clear()
    fake_brain.script = [
        {"name": "task_get", "arguments": {"id": task_quiet}},
    ]
    fake_brain.final_text = "No message needed."
    assert await watch_runner.tick(ctx) == 1
    assert not [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    await _slack_tasks().tick(ctx)
    assert not [c for c in slack_client.calls if c["method"] == "chat_postMessage"]


async def test_watch_failure_and_timeout_fall_back_to_mechanical_card(app, replay, fake_brain, slack_client, monkeypatch):
    ctx = app.state.ctx

    # Case A: Watch wake run fails -> immediate mechanical fallback on next Slack tick
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Fallback on error", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> fallback on error",
        reply_to="1702.100",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1702.100",
            "thread_ts": "1702.100",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    task_err = _tool_payload(fake_brain.results[-1])["result"]["id"]
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, task_err, workspace=ctx.workspace, viewer=BUILD,
            append="Work.", message="Ready.", returned=True,
        )

    real_run = fake_brain.run

    async def crashing_run(request):
        raise RuntimeError("Brain temporarily unavailable")
        yield  # pragma: no cover

    monkeypatch.setattr(fake_brain, "run", crashing_run)
    slack_client.calls.clear()
    assert await watch_runner.tick(ctx) == 1
    monkeypatch.setattr(fake_brain, "run", real_run)

    # Watch failed without handling -> _slack_tasks().tick immediately sends mechanical review card
    await _slack_tasks().tick(ctx)
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert any("Fallback on error" in (p.get("text") or "") for p in posts)

    # Case B: Watch stays armed past HOLD_FOR_WATCH_S without firing -> mechanical fallback triggers
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Fallback on timeout", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> fallback on timeout",
        reply_to="1702.200",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1702.200",
            "thread_ts": "1702.200",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    task_timeout = _tool_payload(fake_brain.results[-1])["result"]["id"]
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, task_timeout, workspace=ctx.workspace, viewer=BUILD,
            append="Work.", message="Ready.", returned=True,
        )
        # Age the returned event past HOLD_FOR_WATCH_S
        await conn.execute(
            "UPDATE task_events SET at = now() - interval '10 minutes' WHERE task_id=%s",
            (task_timeout,),
        )
    slack_client.calls.clear()
    await _slack_tasks().tick(ctx)
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert any("Fallback on timeout" in (p.get("text") or "") for p in posts)


async def test_multi_milestone_wake_failed_reopen_returned_and_human_done(app, replay, fake_brain, slack_client):
    ctx = app.state.ctx
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Multi-step task", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> multi-step task",
        reply_to="1703.100",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1703.100",
            "thread_ts": "1703.100",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    task_id = _tool_payload(fake_brain.results[-1])["result"]["id"]

    # 1. Final wake failure -> wakes Illo, watch stays armed
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, task_id, viewer=ADA)
        await tasks._event(conn, row, "code", "wake_failed", "Runner offline", {"final": True})
    fake_brain.script = [{"name": "task_get", "arguments": {"id": task_id}}]
    fake_brain.final_text = "Noted wake failure."
    assert await watch_runner.tick(ctx) == 1

    # 2. Agent later returns work -> wakes Illo a second time
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, task_id, workspace=ctx.workspace, viewer=BUILD,
            append="Fixed.", message="Ready now.", returned=True,
        )
    assert await watch_runner.tick(ctx) == 1

    # 3. Human confirms Done -> auto watch completes WITHOUT waking Illo again
    async with ctx.pool.connection() as conn:
        await tasks.done(conn, task_id, workspace=ctx.workspace, viewer=ADA)
    assert await watch_runner.tick(ctx) == 0
    async with ctx.pool.connection() as conn:
        watch = await one(conn, "SELECT * FROM illo_watches WHERE target_id=%s", (task_id,))
    assert watch["state"] == "completed"
    assert watch["fire_count"] == 2

    # 4. Auto-settled Done (actor='code') DOES wake Illo and completes the watch
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists.append(TaskList(key="auto", name="Auto", done=["link:pr"]))
    fake_brain.script = [
        {
            "name": "task_create",
            "arguments": {
                "list": "auto",
                "title": "Auto-settling task",
                "holder": "agent:build",
                "links": [{"url": "https://example.com/pr/1", "kind": "pr", "title": "PR 1"}],
            },
        },
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> auto-settling task",
        reply_to="1703.200",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1703.200",
            "thread_ts": "1703.200",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    auto_task_id = _tool_payload(fake_brain.results[-1])["result"]["id"]
    async with ctx.pool.connection() as conn:
        settled = await tasks.write_result(
            conn, auto_task_id, workspace=ctx.workspace, viewer=BUILD,
            append="Shipped.", message="Done.", returned=True,
        )
    assert settled["state"] == "done"
    fake_brain.script = [{"name": "task_get", "arguments": {"id": auto_task_id}}]
    fake_brain.final_text = "Reported auto-settled completion."
    assert await watch_runner.tick(ctx) == 1
    async with ctx.pool.connection() as conn:
        auto_watch = await one(conn, "SELECT * FROM illo_watches WHERE target_id=%s", (auto_task_id,))
    assert auto_watch["state"] == "completed"
    assert auto_watch["fire_count"] == 1


async def test_explicit_watches_task_upgrade_board_thread_and_timer(app, replay, fake_brain, rpc):
    ctx = app.state.ctx
    # Create task in team channel (arms auto watch)
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "launches", "title": "Upgradeable task", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="message",
        sender="U_ACME_ADA",
        text="<@U_BOT> upgradeable task",
        reply_to="1704.100",
        payload={
            "channel_id": "C_ACME_TEAM",
            "channel_class": "team",
            "message_ts": "1704.100",
            "thread_ts": "1704.100",
            "mentioned": True,
            "author_slack_id": "U_ACME_ADA",
        },
    )
    task_id = _tool_payload(fake_brain.results[-1])["result"]["id"]

    # Explicitly call watch_set on the same task -> upgrades the auto watch in place!
    async with ctx.pool.connection() as conn:
        ada = await people.get(conn, "ada")
        run = await runs.create(
            conn, principal="person:ada", person_id=ada["id"], profile="person_dm",
            provider="fake", tool_limit=12, model="fake",
        )
        token = await runs.mint_token(conn, run["id"], 60)

    upgraded = await _call_rpc(
        rpc, token, "watch_set",
        {"target_kind": "task", "target_id": task_id, "events": ["returned"], "note": "Summarize with links", "once": True},
    )
    assert upgraded["decision"] == "allow"
    assert upgraded["result"]["source_kind"] == "explicit"
    assert upgraded["result"]["events"] == ["returned"]
    assert "Summarize with links" in upgraded["result"]["note"]
    assert upgraded["result"]["origin"]["channel_id"] == "C_ACME_TEAM"  # preserved existing origin!
    async with ctx.pool.connection() as conn:
        task_watches = await all_rows(conn, "SELECT * FROM illo_watches WHERE target_kind='task' AND target_id=%s", (task_id,))
    assert len(task_watches) == 1

    # Board thread watch: fires on new_post, then on resolved and completes
    async with ctx.pool.connection() as conn:
        created = await one(
            conn,
            "INSERT INTO board_threads (title, created_by) VALUES ('Deploy discussion', 'agent:build') RETURNING id",
        )
        thread_id = created["id"]
        await conn.execute(
            "INSERT INTO board_posts (thread_id, actor, kind, text) VALUES (%s, 'agent:build', 'message', 'Starting rollout')",
            (thread_id,),
        )
    bw = await _call_rpc(
        rpc, token, "watch_set",
        {"target_kind": "board_thread", "target_id": thread_id, "events": ["new_post", "resolved"], "note": "Follow rollout", "once": False},
    )
    assert bw["decision"] == "allow"
    fake_brain.script = []
    fake_brain.final_text = "Checked thread."
    assert await watch_runner.tick(ctx) == 0  # nothing new yet

    async with ctx.pool.connection() as conn:
        await conn.execute(
            "INSERT INTO board_posts (thread_id, actor, kind, text) VALUES (%s, 'agent:build', 'finding', 'Canary passed')",
            (thread_id,),
        )
    assert await watch_runner.tick(ctx) == 1
    assert "new_post" in fake_brain.requests[-1].user_message

    async with ctx.pool.connection() as conn:
        await conn.execute(
            "UPDATE board_threads SET state='resolved', resolved_at=now(), resolved_by='person:ada', resolution_summary='Rollout complete' WHERE id=%s",
            (thread_id,),
        )
    assert await watch_runner.tick(ctx) == 1
    assert "resolved" in fake_brain.requests[-1].user_message
    async with ctx.pool.connection() as conn:
        bw_row = await one(conn, "SELECT state, fire_count FROM illo_watches WHERE id=%s", (bw["result"]["id"],))
    assert bw_row["state"] == "completed" and bw_row["fire_count"] == 2

    # Timer watch: does not fire early, fires once when due
    tw = await _call_rpc(
        rpc, token, "watch_set",
        {"target_kind": "timer", "after_minutes": 15, "note": "Check staging health"},
    )
    assert tw["decision"] == "allow"
    assert tw["result"]["visibility"] == "private"
    assert await watch_runner.tick(ctx, now=datetime.now(UTC) + timedelta(minutes=5)) == 0
    assert await watch_runner.tick(ctx, now=datetime.now(UTC) + timedelta(minutes=16)) == 1
    assert "Check staging health" in fake_brain.requests[-1].user_message
    assert await watch_runner.tick(ctx, now=datetime.now(UTC) + timedelta(minutes=20)) == 0
    async with ctx.pool.connection() as conn:
        tw_row = await one(conn, "SELECT state FROM illo_watches WHERE id=%s", (tw["result"]["id"],))
    assert tw_row["state"] == "fired"

    # watch_list and watch_cancel
    listed = await _call_rpc(rpc, token, "watch_list", {"state": "armed"})
    assert listed["decision"] == "allow"
    assert [w["id"] for w in listed["result"]["watches"]] == [upgraded["result"]["id"]]

    cancelled = await _call_rpc(rpc, token, "watch_cancel", {"id": upgraded["result"]["id"]})
    assert cancelled["decision"] == "allow"
    assert cancelled["result"]["state"] == "cancelled"


async def test_private_watch_isolation_and_no_human_done_forgery(app, replay, fake_brain, rpc, slack_client):
    ctx = app.state.ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists.append(TaskList(key="ada_private", name="Ada Private", owner="ada"))

    # Ada creates a private task in her DM
    fake_brain.script = [
        {"name": "task_create", "arguments": {"list": "ada_private", "title": "Private review", "holder": "agent:build"}},
    ]
    await replay(
        channel="slack",
        kind="dm",
        sender="U_ACME_ADA",
        text="Track my private review",
        payload={"channel_id": "D_ADA", "message_ts": "1705.100"},
    )
    priv_task_id = _tool_payload(fake_brain.results[-1])["result"]["id"]
    async with ctx.pool.connection() as conn:
        ada = await people.get(conn, "ada")
        ben = await people.get(conn, "ben")
        priv_watch = await one(conn, "SELECT * FROM illo_watches WHERE target_id=%s", (priv_task_id,))
    assert priv_watch["visibility"] == "private"
    assert priv_watch["owner_person_id"] == ada["id"]

    # Ben cannot see, cancel, or set a watch on Ada's private task
    async with ctx.pool.connection() as conn:
        ben_run = await runs.create(
            conn, principal="person:ben", person_id=ben["id"], profile="person_dm",
            provider="fake", tool_limit=12, model="fake",
        )
        ben_token = await runs.mint_token(conn, ben_run["id"], 60)
        team_run = await runs.create(
            conn, principal="team", person_id=None, profile="routine",
            provider="fake", tool_limit=12, model="fake",
        )
        team_token = await runs.mint_token(conn, team_run["id"], 60)

    ben_list = await _call_rpc(rpc, ben_token, "watch_list", {"state": "armed"})
    assert ben_list["result"]["watches"] == []
    assert (await _call_rpc(rpc, ben_token, "watch_cancel", {"id": priv_watch["id"]}))["decision"] == "deny"
    assert (await _call_rpc(rpc, ben_token, "watch_set", {"target_kind": "task", "target_id": priv_task_id}))["decision"] == "deny"
    assert (await _call_rpc(rpc, team_token, "watch_list", {"state": "armed"}))["result"]["watches"] == []
    assert (await _call_rpc(rpc, team_token, "watch_cancel", {"id": priv_watch["id"]}))["decision"] == "deny"

    # When Ada's private task returns, watch wakes with personal_read=True:
    # - task_get succeeds
    # - slack_send_dm to Ada succeeds directly
    # - slack_post_channel to #team becomes a DRAFT (no leak!)
    # - slack_send_dm to Ben becomes a DRAFT (no leak!)
    # - task_done is REFUSED (unattended watch cannot forge human confirmation!)
    async with ctx.pool.connection() as conn:
        await tasks.write_result(
            conn, priv_task_id, workspace=ctx.workspace, viewer=BUILD,
            append="Private draft", message="Ready for Ada.", returned=True,
        )
    slack_client.calls.clear()
    fake_brain.script = [
        {"name": "task_get", "arguments": {"id": priv_task_id}},
        {"name": "slack_send_dm", "arguments": {"person": "ada", "text": "Your private review is ready."}},
        {"name": "slack_post_channel", "arguments": {"channel": "C_ACME_TEAM", "text": "Leaking private review"}},
        {"name": "slack_send_dm", "arguments": {"person": "ben", "text": "Leaking to Ben"}},
        {"name": "task_done", "arguments": {"id": priv_task_id}},
    ]
    fake_brain.final_text = "DM'd Ada about her private review."
    assert await watch_runner.tick(ctx) == 1

    decisions = [_tool_payload(r)["decision"] for r in fake_brain.results[-5:]]
    assert decisions == ["allow", "allow", "draft", "draft", "deny"]
    assert "A person must make this change" in _tool_payload(fake_brain.results[-1])["reason"]

    # Only Ada's DM was actually sent to Slack — zero messages to #team or Ben!
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert len(posts) == 1
    assert posts[0]["text"] == "Your private review is ready."
    async with ctx.pool.connection() as conn:
        assert (await tasks.get(conn, priv_task_id, viewer=ADA))["state"] == "review"

    # Also verify: a DM run with personal_read=True setting a watch on a TEAM task scopes it private
    async with ctx.pool.connection() as conn:
        team_task = await tasks.create(
            conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="Public launch", holder="agent:build",
        )
        ada_priv_run = await runs.create(
            conn, principal="person:ada", person_id=ada["id"], profile="person_dm",
            personal_read=True, provider="fake", tool_limit=12, model="fake",
        )
        ada_priv_token = await runs.mint_token(conn, ada_priv_run["id"], 60)
    scoped = await _call_rpc(
        rpc, ada_priv_token, "watch_set",
        {"target_kind": "task", "target_id": team_task["id"], "note": "Check after my private notes"},
    )
    assert scoped["decision"] == "allow"
    assert scoped["result"]["visibility"] == "private"

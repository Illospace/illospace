"""Task changes survive Slack failures. Cards accept only their reviewer."""


from illo.channels.slack import tasks as surface
from illo.db import all_rows, one
from illo.gateway import InboundEvent
from illo.ledger import people, tasks
from illo.workspace import TaskList

ADA = tasks.Viewer("ada", "person:ada", human=True)
BUILD = tasks.Viewer("ada", "agent:build")


async def returned(ctx, **values):
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A launch <test>", holder="agent:build", **values)
        row = await tasks.write_result(conn, row["id"], workspace=ctx.workspace, viewer=BUILD,
                                      append="A result", message="Please confirm the result.", returned=True)
    return row


async def test_lazy_thread_card_and_done(app, slack_client):
    ctx = app.state.ctx
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A video", holder="agent:build")
    await surface.tick(ctx)
    assert not any(call["method"] == "chat_postMessage" for call in slack_client.calls)
    async with ctx.pool.connection() as conn:
        await tasks.write_result(conn, row["id"], workspace=ctx.workspace, viewer=BUILD,
                                 append="A result", message="Please confirm <the result>.", returned=True)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
        card = (await surface._state(conn, row["id"]))["card"]
        ada = await people.get(conn, "ada")
        ben = await people.get(conn, "ben")
    assert row["slack_channel"].startswith("D") and row["slack_ts"] and card
    posts = [call for call in slack_client.calls if call["method"] == "chat_postMessage"]
    assert posts[0]["text"].startswith("Task: A video")
    assert "<@U_ACME_ADA>" in posts[-1]["text"]
    buttons = posts[-1]["blocks"][-1]["elements"]
    assert [button["text"]["text"] for button in buttons] == ["Done", "Send back"]
    action = {"action_id": f"task:{row['id']}:done", "channel": row["slack_channel"], "message_ts": card["ts"]}
    await surface.handle(ctx, ben, action)
    async with ctx.pool.connection() as conn:
        assert (await tasks.get(conn, row["id"], viewer=ADA))["state"] == "review"
    await surface.handle(ctx, ada, {**action, "message_ts": "wrong"})
    await surface.handle(ctx, ada, action)
    async with ctx.pool.connection() as conn:
        assert (await tasks.get(conn, row["id"], viewer=ADA))["state"] == "done"
    assert any(call["method"] == "chat_update" and call.get("blocks") and call["blocks"][-1]["text"]["text"] == "Done." for call in slack_client.calls)


async def test_send_back_asks_for_reason(app):
    ctx = app.state.ctx
    row = await returned(ctx)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
        card = (await surface._state(conn, row["id"]))["card"]
        ada = await people.get(conn, "ada")
    await surface.handle(ctx, ada, {"action_id": f"task:{row['id']}:back", "channel": row["slack_channel"], "message_ts": card["ts"]})
    event = InboundEvent(channel="slack", external_id="task-back-1", kind="dm", sender=ada["slack_id"], text="Use the shorter version.", reply_to=row["slack_ts"], payload={"channel_id": row["slack_channel"], "thread_ts": row["slack_ts"]})
    from illo.gateway.principal import Authority
    assert await surface.claim_back(ctx, event, Authority("person:ada", "person_dm", ada["id"]))
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
        assert row["state"] == "todo" and row["waits_for"] == "agent:build"
        assert (await tasks.events(conn, row["id"], viewer=ADA))[-1]["text"] == "Use the shorter version."


async def test_slack_failure_keeps_change_and_retry(app, slack_client, monkeypatch):
    ctx = app.state.ctx
    row = await returned(ctx)
    real = slack_client.chat_postMessage
    async def failed(**kwargs):
        raise RuntimeError("A Slack failure")
    monkeypatch.setattr(slack_client, "chat_postMessage", failed)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        assert (await tasks.get(conn, row["id"], viewer=ADA))["state"] == "review"
        assert (await surface._state(conn, row["id"]))["pending_event_id"] is not None
        assert (await one(conn, "SELECT * FROM sensors WHERE key='tasks:slack'"))["last_error_at"]
    monkeypatch.setattr(slack_client, "chat_postMessage", real)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        assert (await surface._state(conn, row["id"]))["pending_event_id"] is None
        assert (await tasks.get(conn, row["id"], viewer=ADA))["slack_ts"]


async def test_question_and_thread_reply_add_context(app, slack_client):
    ctx = app.state.ctx
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A launch", holder="agent:build")
        await tasks.post(conn, row["id"], workspace=ctx.workspace, viewer=BUILD, text="Which title?", question=True)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
    event = InboundEvent(channel="slack", external_id="task-message-1", kind="dm", sender="U_ACME_ADA", text="Use the search phrase.", reply_to=row["slack_ts"], payload={"channel_id": row["slack_channel"], "thread_ts": row["slack_ts"]})
    context = await surface.context(ctx, event)
    assert 'source="task-context"' in context and "Which title?" in context
    await surface.context(ctx, event)
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
        assert row["waits_for"] == "agent:build"
        assert len(await all_rows(conn, "SELECT * FROM task_events WHERE task_id=%s AND actor='person:ada' AND kind='message'", (row["id"],))) == 1
    event.payload["bot"] = True
    assert await surface.context(ctx, event) is None


async def test_private_list_uses_owner_dm(app, slack_client):
    ctx = app.state.ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists.append(TaskList(key="private", name="Private", owner="ada", slack_channel="software"))
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="private", title="A private task", holder="agent:build")
        await tasks.write_result(conn, row["id"], workspace=ctx.workspace, viewer=BUILD, append="A result", message="Please confirm.", returned=True)
    await surface.tick(ctx)
    posts = [call for call in slack_client.calls if call["method"] == "chat_postMessage"]
    assert posts and all(call["channel"].startswith("D") for call in posts)
    assert any(call.get("users") == "U_ACME_ADA" for call in slack_client.calls)


async def test_new_event_during_delivery_keeps_pending_key(app, slack_client, monkeypatch):
    ctx = app.state.ctx
    row = await returned(ctx)
    # Simulate a new committed marker after the sender reads its snapshot.
    original = surface._thread
    async def changed_marker(app_ctx, conn, task, entry, person):
        task = await original(app_ctx, conn, task, entry, person)
        await conn.execute(
            "UPDATE task_slack_state SET pending_event_id=%s WHERE task_id=%s",
            (999999, task["id"]),
        )
        return task
    monkeypatch.setattr(surface, "_thread", changed_marker)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        assert (await surface._state(conn, row["id"]))["pending_event_id"] == 999999


async def test_task_thread_starts_a_run_with_task_context(app, slack_client, fake_brain):
    from illo.channels.slack.intake import SlackIntake

    ctx = app.state.ctx
    row = await returned(ctx)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        row = await tasks.get(conn, row["id"], viewer=ADA)
    intake = SlackIntake(ctx, "U_ACME_ILLO", bot_identity="B_ILLO")
    result = await intake.receive({"type": "event_callback", "event": {
        "type": "message", "channel": row["slack_channel"], "channel_type": "im",
        "user": "U_ACME_ADA", "ts": "1700000100", "thread_ts": row["slack_ts"],
        "text": "Did they finish?"}})
    assert "error" not in result
    request = fake_brain.requests[-1]
    assert "task-context" in request.user_message and '"list_key":"launches"' in request.user_message
    assert request.user_message.endswith("Request:\nDid they finish?")


async def test_other_person_gets_question_and_review_in_their_dm(app, slack_client, monkeypatch):
    ctx = app.state.ctx
    async def distinct_dm(**kwargs):
        await slack_client._record("conversations_open", **kwargs)
        return {"channel": {"id": "D_" + kwargs["users"]}}
    monkeypatch.setattr(slack_client, "conversations_open", distinct_dm)
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A launch", holder="agent:build")
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        await tasks.post(conn, row["id"], workspace=ctx.workspace, viewer=BUILD, text="Which version?", question=True, to="person:ben")
    await surface.tick(ctx)
    assert any(call.get("channel") == "D_U_ACME_BEN" and "Which version?" in call.get("text", "") for call in slack_client.calls)
    # A first question in Ben's DM still sends the later review card to Ada.
    async with ctx.pool.connection() as conn:
        other = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="Another launch", holder="agent:build")
        await tasks.post(conn, other["id"], workspace=ctx.workspace, viewer=BUILD, text="Which format?", question=True, to="person:ben")
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        await tasks.write_result(conn, other["id"], workspace=ctx.workspace, viewer=BUILD, append="A result", message="Please confirm.", returned=True)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        card = (await surface._state(conn, other["id"]))["card"]
        task = await tasks.get(conn, other["id"], viewer=ADA)
        ada = await people.get(conn, "ada")
    assert task["slack_channel"] == "D_U_ACME_BEN"
    assert card["channel"] == "D_U_ACME_ADA"
    await surface.handle(ctx, ada, {"action_id": f"task:{other['id']}:done", "channel": card["channel"], "message_ts": card["ts"]})
    async with ctx.pool.connection() as conn:
        assert (await tasks.get(conn, other["id"], viewer=ADA))["state"] == "done"


def test_agent_comment_uses_slack_markdown_and_bounded_text():
    body = "## Progress\n**The checks pass.** [Proof](https://example.com/proof)\n" + "More detail. " * 100
    event = {"text": body, "data": {"url": "https://github.com/acme/app/issues/1#issuecomment-2"}}
    text = surface.agent_message(event)
    assert text.startswith("*Progress*\n*The checks pass.* <https://example.com/proof|Proof>")
    assert "**" not in text and "##" not in text
    prefix, rest = text.split("… ")
    assert len(prefix) <= 600
    assert rest == "<https://github.com/acme/app/issues/1#issuecomment-2|Read the rest>"
    assert surface.agent_message({"text": "**Ready.** <@U_ACME_ADA>", "data": {}}) == "*Ready.* &lt;@U_ACME_ADA&gt;"
    assert surface.agent_message({"text": "Ready.\n<!-- worker thread=1 -->", "data": {}}) == "Ready."
    assert surface.agent_message({"text": "<!-- worker thread=1 -->", "data": {}}) == ""
    # An open marker with no end stays as text, and many of them cost one pass.
    assert surface.agent_message({"text": "<!--" * 20000, "data": {}}).startswith("&lt;!--")


async def test_agent_comment_with_only_a_marker_sends_no_message(app, slack_client):
    ctx = app.state.ctx
    row = await returned(ctx)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        await tasks.reopen(conn, row["id"], workspace=ctx.workspace, viewer=ADA, reason="More work.")
        async with conn.transaction():
            await tasks._event(conn, row, "agent:build", "message", "<!-- worker thread=1 -->", {})
    before = len(slack_client.calls)
    await surface.tick(ctx)
    assert not any(call["method"] == "chat_postMessage" and not call.get("text") for call in slack_client.calls[before:])
    async with ctx.pool.connection() as conn:
        assert (await surface._state(conn, row["id"]))["pending_event_id"] is None


async def test_closed_card_shows_the_newer_return(app, slack_client):
    ctx = app.state.ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    row = await returned(ctx)
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        await tasks.reopen(conn, row["id"], workspace=ctx.workspace, viewer=ADA, reason="More work.")
        row = await tasks.write_result(conn, row["id"], workspace=ctx.workspace, viewer=BUILD,
                                      append="A second result", message="The second result is ready.", returned=True)
        # The task closes before Slack sends the second return.
        await tasks.done(conn, row["id"], workspace=ctx.workspace, viewer=ADA)
    await surface.tick(ctx)
    final = [call for call in slack_client.calls if call["method"] == "chat_update" and call.get("blocks")][-1]
    texts = [block["text"]["text"] for block in final["blocks"] if block["type"] == "section"]
    assert "> The second result is ready." in texts and texts[-1] == "Done."


async def test_review_card_shows_what_the_holder_returned(app, slack_client):
    ctx = app.state.ctx
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A report", holder="agent:build")
        async with conn.transaction():
            await tasks._event(conn, row, "agent:build", "message", "**The report is ready.** It has four results.",
                               {"url": "https://github.com/acme/app/issues/1#issuecomment-2"})
        await tasks.returned_by_signal(conn, row["id"], "github", "The ticket is closed as completed.", workspace=ctx.workspace)
    await surface.tick(ctx)
    card = [call for call in slack_client.calls if call["method"] == "chat_postMessage"][-1]
    texts = [block["text"]["text"] for block in card["blocks"] if block["type"] == "section"]
    assert "> The ticket is closed as completed." in texts
    assert "*The report is ready.* It has four results." in texts
    async with ctx.pool.connection() as conn:
        ada = await people.get(conn, "ada")
        saved = (await surface._state(conn, row["id"]))["card"]
    await surface.handle(ctx, ada, {"action_id": f"task:{row['id']}:done", "channel": saved["channel"], "message_ts": saved["ts"]})
    final = [call for call in slack_client.calls if call["method"] == "chat_update" and call.get("blocks")][-1]
    # The closed card keeps the holder's words.
    assert any(block["text"]["text"].startswith("*The report is ready.*") for block in final["blocks"] if block["type"] == "section")


async def test_task_root_uses_plain_state_words(app, slack_client):
    ctx = app.state.ctx
    async with ctx.pool.connection() as conn:
        row = await tasks.create(conn, workspace=ctx.workspace, viewer=ADA, list_key="launches", title="A task", holder="person:ben")
    await surface.tick(ctx)
    assert any(c["text"].endswith(" · to do") for c in slack_client.calls if c["method"] == "chat_postMessage")
    assert [surface.state_label(s) for s in ("todo", "working", "review", "done", "cancelled")] == [
        "to do", "in work", "in review", "done", "cancelled"]
    assert row["state"] == "todo"


async def test_auto_completed_task_does_not_open_channel_root(app, slack_client, github_client):
    ctx = app.state.ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists.append(TaskList(key="code_ch", name="Code", slack_channel="team", done=["ticket_closed"]))
    issue = await github_client.create_issue("acme-example/engine", "Auto closed bug", "Body")
    await github_client.close_issue("acme-example/engine", issue["number"], state_reason="completed")
    async with ctx.pool.connection() as conn:
        row = await tasks.create(
            conn, workspace=ctx.workspace, viewer=ADA, list_key="code_ch",
            title="Auto closed bug", holder="agent:build",
            links=[{"kind": "ticket", "url": issue["html_url"]}],
        )
        await tasks.returned_by_signal(
            conn, row["id"], "github", "The ticket is closed as completed.",
            workspace=ctx.workspace, ctx=ctx,
        )
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        updated = await tasks.get(conn, row["id"], viewer=ADA)
    assert updated["state"] == "done"
    assert updated["slack_ts"] is None
    assert not any(c["method"] == "chat_postMessage" for c in slack_client.calls)


async def test_personal_reminder_on_channel_list_uses_dm_without_opening_channel_root(app, slack_client, monkeypatch):
    ctx = app.state.ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists.append(TaskList(key="code_ch", name="Code", slack_channel="team"))
    monkeypatch.setattr(surface, "in_window", lambda *_: True)
    async with ctx.pool.connection() as conn:
        row = await tasks.create(
            conn, workspace=ctx.workspace, viewer=ADA, list_key="code_ch",
            title="Stale alert", holder=None, use_default=False,
        )
        await conn.execute("UPDATE tasks SET waits_for='person:ada' WHERE id=%s", (row["id"],))
        await tasks._event(conn, row, "code", "reminded", "Please confirm closing this.",
                           {"to": "person:ada", "source": "wait_check"})
    await surface.tick(ctx)
    async with ctx.pool.connection() as conn:
        updated = await tasks.get(conn, row["id"], viewer=ADA)
    assert updated["slack_ts"] is None
    posts = [c for c in slack_client.calls if c["method"] == "chat_postMessage"]
    assert len(posts) == 1
    assert posts[0]["channel"].startswith("D")
    assert "Please confirm closing this." in posts[0]["text"]
    assert "Stale alert" in posts[0]["text"]
    assert not any(c.get("channel") == "C_ACME_TEAM" for c in posts)


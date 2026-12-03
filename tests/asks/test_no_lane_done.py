"""No-lane ask completion evidence, 7-day reminder, and agent cancel with evidence."""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from html import unescape

import httpx
import pytest

from illo import asks as asks_pkg
from illo.asks import actions, evidence, service
from illo.db import all_rows, one
from illo.ledger import ask_workflow as ledger
from illo.ledger import asks, items, lanes, people
from illo.ledger import github as github_ledger
from illo.ledger.tokens import digest
from illo.routines import reminders
from illo.tasks.pages import signin
from illo.tools._format import ask as format_ask
from illo.workspace import PagesConfig
from tests.fakes import FakeGitHubClient
from tests.mcp.client import AgentClient
from tests.tasks.test_pages import BASE, Browser, fields

ASK_BASE = {
    "question": "Can you confirm the Acme rollout check?",
    "kind": "action",
    "owner": "ben",
    "options": [
        {"id": "done", "label": "Confirm rollout"},
        {"id": "wait", "label": "Hold rollout"},
    ],
    "recommended": "done",
}


@pytest.fixture
async def ctx(app, slack_client):
    ctx = app.state.ctx
    await ctx.scheduler.close()
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.config.pages = PagesConfig(enabled=True, url=BASE)
    ctx.workspace.config.board.coordinator.enabled = False
    ctx.workspace.config.github.repositories = ["acme/widget"]
    ctx.github_client = FakeGitHubClient()
    return ctx


@pytest.fixture
async def browser(ctx, app, slack_client):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as http:
        yield Browser(app, http, slack_client)


async def login(ctx, http, person_key="ben"):
    token = f"test-browser-{person_key}"
    async with ctx.pool.connection() as conn:
        who = await people.get(conn, person_key)
        await conn.execute(
            "INSERT INTO web_sessions(token_hash,person_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (digest(token), who["id"]),
        )
    http.cookies.set(signin.SESSION_COOKIE, token)


async def read_ask(ctx, ask_id: int) -> dict:
    async with ctx.pool.connection() as conn:
        return await ledger.lock_ask(conn, ask_id)


async def member(ctx, key: str) -> dict:
    async with ctx.pool.connection() as conn:
        return await people.get(conn, key)


def click(row: dict, operation: str, *, value: str | None = None, **extra) -> dict:
    resolved_value = (
        value
        if value is not None
        else (evidence.mark_token(row) or "" if operation in {"done", "still_open"} else "")
    )
    return {
        "action_id": f"ask:{row['id']}:{operation}",
        "value": resolved_value,
        "channel": row["slack_channel"],
        "message_ts": row["slack_ts"],
        **extra,
    }


def _block_action_ids(blocks: list[dict]) -> list[str]:
    return [
        el["action_id"]
        for block in blocks
        if block.get("type") == "actions"
        for el in block.get("elements", [])
        if "action_id" in el
    ]


def _block_buttons(blocks: list[dict]) -> dict[str, dict]:
    return {
        el["action_id"]: el
        for block in blocks
        if block.get("type") == "actions"
        for el in block.get("elements", [])
        if "action_id" in el
    }


def _latest_card_blocks(slack_client, ts: str) -> list[dict]:
    updates = [c for c in slack_client.calls if c["method"] == "chat_update" and c.get("ts") == ts]
    if updates:
        return updates[-1]["blocks"]
    return slack_client.messages[ts]["blocks"]


def _evidence_key_field(response) -> str:
    match = re.search(r'name="evidence_key" value="([^"]*)"', response.text)
    return unescape(match.group(1)) if match else ""


async def test_github_completed_issue_and_merged_pr_mark_looks_done(
    ctx, app, http, browser, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    closed_issue_at = "2026-11-10T14:30:00Z"
    merged_pr_at = "2026-11-10T16:45:00Z"

    # Sync issue #42 locally into lanes so evidence reads local state without extra API calls.
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 42,
                "title": "Fix Acme billing export",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": closed_issue_at,
                "html_url": "https://github.com/acme/widget/issues/42",
                "labels": [],
                "assignees": [],
            },
            {},
        )
    # Put PR #99 only in FakeGitHubClient with a realistic get_issue payload (pull_request.merged_at only).
    ctx.github_client.pulls.append(
        {
            "repo": "acme/widget",
            "number": 99,
            "title": "Merge Acme rollout guard",
            "state": "closed",
            "closed_at": merged_pr_at,
            "html_url": "https://github.com/acme/widget/pull/99",
            "pull_request": {"merged_at": merged_pr_at},
            "labels": [],
            "assignees": [],
        }
    )

    ask_issue = await agent.call(
        "ask_create",
        {**ASK_BASE, "source_ref": "acme-check:acme/widget#42"},
    )
    ask_pr = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "question": "Can you verify the Acme rollout PR?",
            "proof": {"text": "See https://github.com/acme/widget/pull/99 for details."},
            "source_ref": "acme-check-pr-99",
        },
    )

    # 2-second service.tick must NOT run evidence detection itself (F9).
    await service.tick(ctx)
    assert (await read_ask(ctx, ask_issue["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, ask_pr["ask_id"]))["looks_done_at"] is None

    # 60-second periodic evidence pass marks both; next tick refreshes Slack cards.
    assert await evidence.check_done_evidence(ctx) == 2
    await service.tick(ctx)

    row_issue = await read_ask(ctx, ask_issue["ask_id"])
    row_pr = await read_ask(ctx, ask_pr["ask_id"])
    # No silent auto-answer: both stay open with looks_done evidence.
    assert row_issue["state"] == "open"
    assert row_issue["looks_done_at"] is not None
    assert row_issue["looks_done_evidence"]["key"] == "github:acme/widget#42"
    assert row_issue["looks_done_evidence"]["url"] == "https://github.com/acme/widget/issues/42"
    assert row_issue["looks_done_evidence"]["closed_at"] is not None

    assert row_pr["state"] == "open"
    assert row_pr["looks_done_at"] is not None
    assert row_pr["looks_done_evidence"]["kind"] == "github_pr"
    assert row_pr["looks_done_evidence"]["url"] == "https://github.com/acme/widget/pull/99"
    assert row_pr["looks_done_evidence"]["closed_at"] is not None

    # Issue #42 was already in lanes -> never fetched from GitHub API.
    assert not any(
        c.get("method") in {"get_issue", "get_pull"} and c.get("number") == 42
        for c in ctx.github_client.calls
    )
    # R3: PR #99 fetched with ONE get_issue call and zero get_pull calls.
    assert [c for c in ctx.github_client.calls if c.get("number") == 99] == [
        {"method": "get_issue", "repo": "acme/widget", "number": 99}
    ]
    assert not any(c.get("method") == "get_pull" for c in ctx.github_client.calls)

    # Slack cards show evidence link, close time, and Done / Still open buttons bound to key+version.
    expected_token = evidence.mark_token(row_issue)
    assert expected_token and expected_token.startswith("github:acme/widget#42@")
    issue_blocks = _latest_card_blocks(slack_client, row_issue["slack_ts"])
    issue_text = " ".join(b.get("text", {}).get("text", "") for b in issue_blocks)
    assert "https://github.com/acme/widget/issues/42" in issue_text
    assert "2026-11-10 14:30 UTC" in issue_text
    buttons = _block_buttons(issue_blocks)
    assert buttons[f"ask:{row_issue['id']}:done"]["value"] == expected_token
    assert buttons[f"ask:{row_issue['id']}:still_open"]["value"] == expected_token

    # Web ask page shows Looks done, evidence link, close time, and Done / Still open buttons.
    await login(ctx, browser.http, "ben")
    page = await browser.http.get(f"/web/a/{row_issue['id']}")
    assert page.status_code == 200
    assert "Looks done" in page.text
    assert "https://github.com/acme/widget/issues/42" in page.text
    assert 'name="action" value="done"' in page.text
    assert 'name="action" value="still_open"' in page.text
    assert _evidence_key_field(page) == expected_token

    # MCP ask_list and compact formatter surface the mark.
    listed = await agent.call("ask_list", {"state": "open", "owner": "ben"})
    by_id = {entry["ask_id"]: entry for entry in listed["asks"]}
    assert by_id[row_issue["id"]]["looks_done"] is True
    assert by_id[row_issue["id"]]["looks_done_evidence"]["ref"] == "acme/widget#42"
    assert by_id[row_pr["id"]]["looks_done"] is True
    assert "looks done" in format_ask({**row_issue, "owner": "ben"})


async def test_lane_backed_ask_keeps_close_stale_rule(ctx, app, http):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 55,
                "title": "Acme lane issue",
                "state": "open",
                "html_url": "https://github.com/acme/widget/issues/55",
                "labels": [],
                "assignees": [],
            },
            {},
        )
    created = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "lane": {"source": "github", "external_id": "acme/widget#55"},
            "source_ref": "lane-ask-55",
        },
    )
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 55,
                "title": "Acme lane issue",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T15:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/55",
                "labels": [],
                "assignees": [],
            },
            {},
        )
    await service.tick(ctx)
    row = await read_ask(ctx, created["ask_id"])
    assert row["state"] == "cancelled"
    assert row["looks_done_at"] is None


async def test_saved_item_reference_marks_looks_done_respecting_visibility(
    ctx, app, http, browser, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    t0 = datetime.now(UTC) - timedelta(hours=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:501",
            title="Acme control checklist",
            body="Checklist pending verification.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )
    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:501"})
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    # A newer PRIVATE saved item by Ada (requester) is NOT visible to Ben (owner) -> no mark.
    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:502",
            title="Private draft citing saved:501",
            body="Follow-up to saved:501 — control done.",
            owner_person_id=ada["id"],
            visibility="private",
            source_at=after_ask,
        )
    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    # A newer TEAM-VISIBLE saved item naming saved:501 marks the ask; external links are NOT used as evidence URL (R7).
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:503",
            title="Acme control verification complete",
            body="Source: saved:501. Verified all Acme controls as complete.",
            owner_person_id=ada["id"],
            visibility="team",
            links=[{"url": "https://acme.example/unrelated-resource"}],
            source_at=after_ask + timedelta(minutes=5),
        )
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row = await read_ask(ctx, created["ask_id"])
    assert row["state"] == "open"
    assert row["looks_done_at"] is not None
    assert row["looks_done_evidence"]["kind"] == "saved_item"
    assert row["looks_done_evidence"]["ref"] == "saved:503"
    assert row["looks_done_evidence"]["source_ref"] == "saved:501"
    assert row["looks_done_evidence"]["title"] == "Acme control verification complete"
    assert "url" not in row["looks_done_evidence"]

    updates = [c for c in slack_client.calls if c["method"] == "chat_update"]
    assert updates
    card_text = " ".join(b.get("text", {}).get("text", "") for b in updates[-1]["blocks"])
    assert "saved:503" in card_text
    assert "Acme control verification complete" in card_text
    assert "https://acme.example/unrelated-resource" not in card_text
    assert f"ask:{row['id']}:done" in _block_action_ids(updates[-1]["blocks"])

    await login(ctx, browser.http, "ben")
    page = await browser.http.get(f"/web/a/{row['id']}")
    assert "saved:503" in page.text
    assert "Acme control verification complete" in page.text
    assert "https://acme.example/unrelated-resource" not in page.text
    assert "Verified all Acme controls as complete." in page.text

    # Clicking Done records saved:<id> and the title, never the external link (R7).
    ben = await member(ctx, "ben")
    await actions.handle(ctx, ben, click(row, "done"))
    answered_saved = await read_ask(ctx, row["id"])
    assert answered_saved["state"] == "answered"
    assert answered_saved["answer_text"] == "Done — evidence: saved:503 — Acme control verification complete"
    assert "https://acme.example/unrelated-resource" not in answered_saved["answer_text"]


async def test_done_button_closes_as_person_answer_with_evidence_and_board_decision(
    ctx, app, http, browser, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 71,
                "title": "Acme deploy step",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/71",
                "labels": [],
                "assignees": [],
            },
            {},
        )

    # 1. Slack one-tap "Done" on an ask linked to a board thread.
    ask_slack = await agent.call(
        "ask_create",
        {**ASK_BASE, "source_ref": "acme-slack:acme/widget#71"},
    )
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_slack = await read_ask(ctx, ask_slack["ask_id"])
    assert row_slack["looks_done_at"] is not None

    ben = await member(ctx, "ben")
    # Attach a board thread using doors.attach_ask_to_board so service.answer posts the official decision.
    from illo.board import doors

    ctx.workspace.config.board.coordinator.enabled = True
    try:
        async with ctx.pool.connection() as conn:
            req_token = await one(conn, "SELECT * FROM tokens WHERE id=%s", (row_slack["requester_token_id"],))
            attached = await doors.attach_ask_to_board(
                conn, ctx.workspace, row_slack, token=req_token, lane=None, owner=ben
            )
            assert attached is not None
            thread_id = attached["thread_id"]
    finally:
        ctx.workspace.config.board.coordinator.enabled = False

    await actions.handle(ctx, ben, click(row_slack, "done"))
    answered_slack = await read_ask(ctx, row_slack["id"])
    assert answered_slack["state"] == "answered"
    assert answered_slack["answered_via"] == "person"
    assert answered_slack["answered_by_person_id"] == ben["id"]
    assert "https://github.com/acme/widget/issues/71" in answered_slack["answer_text"]

    async with ctx.pool.connection() as conn:
        posts = await all_rows(
            conn,
            "SELECT * FROM board_posts WHERE thread_id=%s AND kind='decision'",
            (thread_id,),
        )
        assert len(posts) == 1
        assert "https://github.com/acme/widget/issues/71" in posts[0]["text"]

    # 2. Web ask page one-tap "Done" (also refreshes Slack card to remove action buttons).
    ask_web = await agent.call(
        "ask_create",
        {**ASK_BASE, "source_ref": "acme-web:acme/widget#71"},
    )
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_web = await read_ask(ctx, ask_web["ask_id"])
    slack_client.calls.clear()
    await login(ctx, browser.http, "ben")
    page_resp = await browser.http.get(f"/web/a/{ask_web['ask_id']}")
    form = fields(page_resp)
    ev_key = _evidence_key_field(page_resp)
    assert ev_key == evidence.mark_token(row_web)
    post_resp = await browser.http.post(
        f"/web/a/{ask_web['ask_id']}/answer",
        data={"csrf": form["csrf"], "seen": form["seen"], "action": "done", "evidence_key": ev_key},
    )
    assert post_resp.status_code == 303
    answered_web = await read_ask(ctx, ask_web["ask_id"])
    assert answered_web["state"] == "answered"
    assert answered_web["answered_via"] == "person"
    assert "https://github.com/acme/widget/issues/71" in answered_web["answer_text"]
    updates = [c for c in slack_client.calls if c["method"] == "chat_update"]
    assert updates
    assert all(b["type"] != "actions" for b in updates[-1]["blocks"])


async def test_still_open_dismisses_and_never_remarks_same_evidence(
    ctx, app, http, browser
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")
    t0 = datetime.now(UTC) - timedelta(hours=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:601",
            title="Acme audit item",
            body="Open audit item.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    ask_slack = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:601"})
    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:602",
            title="First follow-up",
            body="References saved:601.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask,
        )

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row = await read_ask(ctx, ask_slack["ask_id"])
    assert row["looks_done_evidence"]["key"] == "saved:602"

    # Tap "Still open" in Slack.
    await actions.handle(ctx, ben, click(row, "still_open"))
    cleared = await read_ask(ctx, row["id"])
    assert cleared["state"] == "open"
    assert cleared["looks_done_at"] is None
    assert cleared["looks_done_evidence"] is None
    assert "saved:602" in cleared["looks_done_dismissed"]

    # Subsequent checks never re-mark with the dismissed key.
    await evidence.check_done_evidence(ctx)
    after_tick = await read_ask(ctx, row["id"])
    assert after_tick["looks_done_at"] is None

    # A genuinely newer saved item (different key) CAN still mark it; then dismiss via web page.
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:603",
            title="Second follow-up",
            body="Final report for saved:601.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask + timedelta(minutes=10),
        )
    await evidence.check_done_evidence(ctx)
    marked_again = await read_ask(ctx, row["id"])
    assert marked_again["looks_done_evidence"]["key"] == "saved:603"

    await login(ctx, browser.http, "ben")
    page_resp = await browser.http.get(f"/web/a/{row['id']}")
    form = fields(page_resp)
    ev_key = _evidence_key_field(page_resp)
    assert ev_key == evidence.mark_token(marked_again)
    resp = await browser.http.post(
        f"/web/a/{row['id']}/answer",
        data={
            "csrf": form["csrf"],
            "seen": form["seen"],
            "action": "still_open",
            "evidence_key": ev_key,
        },
    )
    assert resp.status_code == 303
    dismissed_again = await read_ask(ctx, row["id"])
    assert dismissed_again["looks_done_at"] is None
    assert set(dismissed_again["looks_done_dismissed"]) == {"saved:602", "saved:603"}

    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, row["id"]))["looks_done_at"] is None


async def test_seven_day_age_reminder_is_one_shot_and_buttons_work(
    ctx, app, http, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ben = await member(ctx, "ben")
    ada = await member(ctx, "ada")

    # 1. Eligible asks: no lane, no due_at, no evidence, 8 days old.
    eligible_done = await agent.call("ask_create", {**ASK_BASE, "source_ref": "age-done"})
    eligible_still = await agent.call("ask_create", {**ASK_BASE, "source_ref": "age-still"})
    eligible_cancel = await agent.call("ask_create", {**ASK_BASE, "source_ref": "age-cancel"})
    # 2. Ineligible asks: 6 days old, has due_at, has lane, already looks_done.
    too_young = await agent.call("ask_create", {**ASK_BASE, "source_ref": "age-young"})
    with_due = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "source_ref": "age-due",
            "due_at": (datetime.now(UTC) + timedelta(days=5)).isoformat(),
        },
    )
    with_evidence = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#1"})
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 1,
                "title": "Completed Acme issue 1",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/1",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        lane = await lanes.upsert(
            conn,
            source="t3",
            external_id="acme-lane-age",
            title="Acme work",
            owner_person_id=ada["id"],
            visibility="team",
        )
        with_lane = await asks.create(
            conn,
            owner_person_id=ben["id"],
            requester_person_id=ada["id"],
            lane_id=lane["id"],
            question="Lane ask open 8 days?",
            options=ASK_BASE["options"],
            recommended_option="done",
            source_ref="age-lane",
        )

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    old_time = datetime.now(UTC) - timedelta(days=8)
    young_time = datetime.now(UTC) - timedelta(days=6)
    async with ctx.pool.connection() as conn:
        for ask_id in (
            eligible_done["ask_id"],
            eligible_still["ask_id"],
            eligible_cancel["ask_id"],
            with_due["ask_id"],
            with_evidence["ask_id"],
            with_lane["id"],
        ):
            await conn.execute("UPDATE asks SET created_at=%s WHERE id=%s", (old_time, ask_id))
        await conn.execute(
            "UPDATE asks SET created_at=%s WHERE id=%s", (young_time, too_young["ask_id"])
        )

    slack_client.calls.clear()
    await asyncio.gather(reminders.remind(ctx), reminders.remind(ctx))
    await reminders.remind(ctx)

    reminder_posts = [
        m
        for m in slack_client.messages.values()
        if m.get("text") == reminders.AGE_REMINDER
    ]
    assert len(reminder_posts) == 3

    # Each eligible ask got one reminder with dedicated age_* action IDs.
    for ask_id, op, expected_state in (
        (eligible_done["ask_id"], "age_done", "answered"),
        (eligible_still["ask_id"], "age_still_open", "open"),
        (eligible_cancel["ask_id"], "age_cancel", "cancelled"),
    ):
        row = await read_ask(ctx, ask_id)
        assert row["reminded_at"] is not None
        post = next(p for p in reminder_posts if p.get("thread_ts") == row["slack_ts"])
        assert _block_action_ids(post["blocks"]) == [
            f"ask:{ask_id}:age_done",
            f"ask:{ask_id}:age_still_open",
            f"ask:{ask_id}:age_cancel",
        ]
        # Click the button on the thread reply reminder itself.
        await actions.handle(
            ctx,
            ben,
            {
                "action_id": f"ask:{ask_id}:{op}",
                "channel": row["slack_channel"],
                "message_ts": post["ts"],
                "thread_ts": row["slack_ts"],
            },
        )
        updated = await read_ask(ctx, ask_id)
        assert updated["state"] == expected_state
        if op == "age_done":
            assert updated["answer_text"] == "Done"
        if op == "age_cancel":
            card_blocks = _latest_card_blocks(slack_client, row["slack_ts"])
            card_text = " ".join(b.get("text", {}).get("text", "") for b in card_blocks)
            assert "This question is closed. No answer is needed." in card_text

    # Ineligible asks were never reminded.
    for ask_id in (too_young["ask_id"], with_due["ask_id"], with_evidence["ask_id"], with_lane["id"]):
        assert (await read_ask(ctx, ask_id))["reminded_at"] is None


async def test_agent_cancel_with_evidence_url_shows_reason_and_notifies_once(
    ctx, app, http, browser, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme helper")
    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme-cancel-ev"})
    await service.tick(ctx)
    row = await read_ask(ctx, created["ask_id"])
    slack_client.calls.clear()

    # Unsafe URL or secret in evidence_url is refused.
    bad = await agent.call(
        "ask_cancel",
        {"ask_id": row["id"], "evidence_url": "javascript:alert(1)"},
        error=True,
    )
    assert "http" in bad["error"]["message"].lower()

    evidence_url = "https://github.com/acme/widget/issues/77"
    res = await agent.call(
        "ask_cancel",
        {"ask_id": row["id"], "evidence_url": evidence_url},
    )
    assert res["state"] == "cancelled"
    assert res["closed_by_agent"] == "Acme helper"
    assert res["close_evidence_url"] == evidence_url

    # Retry sends NO second owner notice.
    res_again = await agent.call(
        "ask_cancel",
        {"ask_id": row["id"], "evidence_url": evidence_url},
    )
    assert res_again["state"] == "cancelled"

    notices = [
        c
        for c in slack_client.calls
        if c["method"] == "chat_postMessage" and "Closed ask #" in c.get("text", "")
    ]
    assert len(notices) == 1
    assert "Acme helper" in notices[0]["text"]
    assert evidence_url in notices[0]["text"]
    assert notices[0]["thread_ts"] == row["slack_ts"]

    updates = [c for c in slack_client.calls if c["method"] == "chat_update"]
    assert updates
    card_text = " ".join(b.get("text", {}).get("text", "") for b in updates[-1]["blocks"])
    assert "Closed by Acme helper, evidence:" in card_text
    assert evidence_url in card_text

    # Web ask page displays the closed-by-agent evidence notice.
    await login(ctx, browser.http, "ben")
    page = await browser.http.get(f"/web/a/{row['id']}")
    assert "Closed by Acme helper, evidence:" in page.text
    assert evidence_url in page.text

    # ask_list surfaces closed_by_agent and close_evidence_url.
    listed = await agent.call("ask_list", {"state": "cancelled", "owner": "ben"})
    entry = next(e for e in listed["asks"] if e["ask_id"] == row["id"])
    assert entry["closed_by_agent"] == "Acme helper"
    assert entry["close_evidence_url"] == evidence_url
    assert f"closed by Acme helper, evidence: {evidence_url}" in format_ask(
        await read_ask(ctx, row["id"])
    )

    # A new ask does NOT reuse/overwrite the evidence-closed card.
    follow_up = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme-after-ev"})
    follow_row = await read_ask(ctx, follow_up["ask_id"])
    assert follow_row["slack_ts"] is None


async def test_no_false_closes(ctx, app, http):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    t0 = datetime.now(UTC) - timedelta(hours=1)

    async with ctx.pool.connection() as conn:
        # 1. Open issue
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 101,
                "title": "Still open",
                "state": "open",
                "html_url": "https://github.com/acme/widget/issues/101",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        # 2. Issue closed as not_planned
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 102,
                "title": "Won't fix",
                "state": "closed",
                "state_reason": "not_planned",
                "closed_at": "2026-11-10T12:10:00Z",
                "html_url": "https://github.com/acme/widget/issues/102",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        # 3. PR closed without merge
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 103,
                "title": "Abandoned PR",
                "state": "closed",
                "merged": False,
                "closed_at": "2026-11-10T12:20:00Z",
                "html_url": "https://github.com/acme/widget/pull/103",
                "pull_request": {},
                "labels": [],
                "assignees": [],
            },
            {},
        )
        # 4. Closed issue in an UNCONFIGURED repo
        await github_ledger.sync_item(
            conn,
            "other/repo",
            {
                "number": 104,
                "title": "Other repo issue",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:30:00Z",
                "html_url": "https://github.com/other/repo/issues/104",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        # 5. Saved items: original saved:42, unrelated saved:420, older item mentioning saved:42
        await items.upsert(
            conn,
            source_ref="saved:42",
            title="Original Acme note",
            body="Waiting on review.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    created_ids = []
    for ref in (
        "acme/widget#101",
        "acme/widget#102",
        "https://github.com/acme/widget/pull/103",
        "other/repo#104",
        "saved:42",
    ):
        created = await agent.call("ask_create", {**ASK_BASE, "source_ref": ref})
        created_ids.append(created["ask_id"])

    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:421",
            title="Mentions saved:420 not 42",
            body="Follow-up to saved:420 and unrelated work.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask,
        )
        await items.upsert(
            conn,
            source_ref="saved:41",
            title="Older note mentioning saved:42",
            body="Precursor to saved:42.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0 - timedelta(minutes=10),
        )

    await evidence.check_done_evidence(ctx)

    for ask_id in created_ids:
        row = await read_ask(ctx, ask_id)
        assert row["state"] == "open"
        assert row["looks_done_at"] is None
        assert row["looks_done_evidence"] is None

    # Unconfigured repo never triggers a GitHub API fetch.
    assert not any(c.get("repo") == "other/repo" for c in ctx.github_client.calls)


async def test_f1_label_mapped_done_null_reason_and_reopen_clears_mark(
    ctx, app, http, slack_client
):
    """F1: open label-mapped done and null state_reason never mark; reopening clears an active mark."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ctx.workspace.config.github.label_map = {"acme:done": "done"}

    async with ctx.pool.connection() as conn:
        # 1. Open issue whose label maps lane state to 'done'
        lane_label = await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 201,
                "title": "Open issue with done label",
                "state": "open",
                "html_url": "https://github.com/acme/widget/issues/201",
                "labels": [{"name": "acme:done"}],
                "assignees": [],
            },
            {"acme:done": "done"},
        )
        assert lane_label["state"] == "done"

        # 2. Closed issue with state_reason=None
        lane_null = await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 202,
                "title": "Closed issue with null reason",
                "state": "closed",
                "state_reason": None,
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/202",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        assert lane_null["state"] == "done"

        # 3. Completed issue that will later reopen
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 203,
                "title": "Issue that reopens",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/203",
                "labels": [],
                "assignees": [],
            },
            {},
        )

    ask_label = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#201"})
    ask_null = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#202"})
    ask_reopen = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#203"})

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)

    assert (await read_ask(ctx, ask_label["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, ask_null["ask_id"]))["looks_done_at"] is None

    marked = await read_ask(ctx, ask_reopen["ask_id"])
    assert marked["looks_done_at"] is not None
    assert marked["looks_done_evidence"]["key"] == "github:acme/widget#203"
    assert f"ask:{marked['id']}:done" in _block_action_ids(
        slack_client.messages[marked["slack_ts"]]["blocks"]
    )

    # Reopen issue #203 and re-run evidence check + card tick.
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 203,
                "title": "Issue that reopens",
                "state": "open",
                "state_reason": "reopened",
                "closed_at": None,
                "html_url": "https://github.com/acme/widget/issues/203",
                "labels": [],
                "assignees": [],
            },
            {},
        )

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)

    cleared = await read_ask(ctx, ask_reopen["ask_id"])
    assert cleared["state"] == "open"
    assert cleared["looks_done_at"] is None
    assert cleared["looks_done_evidence"] is None
    assert cleared["looks_done_dismissed"] == []
    card_actions = _block_action_ids(_latest_card_blocks(slack_client, cleared["slack_ts"]))
    assert f"ask:{cleared['id']}:done" not in card_actions
    assert f"ask:{cleared['id']}:still_open" not in card_actions


async def test_f2_strict_github_url_and_token_boundaries_and_lane_item_type(ctx, app, http):
    """F2: reject non-github hosts and trailing word chars; take kind/reason from lane item_type."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")

    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 12,
                "title": "Completed issue 12",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/12",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 13,
                "title": "Merged PR 13",
                "state": "closed",
                "merged": True,
                "merged_at": "2026-11-10T13:00:00Z",
                "closed_at": "2026-11-10T13:00:00Z",
                "html_url": "https://github.com/acme/widget/pull/13",
                "pull_request": {"merged_at": "2026-11-10T13:00:00Z"},
                "labels": [],
                "assignees": [],
            },
            {},
        )

    bad_host = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "proof": {"text": "See https://example.org/acme/widget#12 and https://evil-github.com/acme/widget/issues/12"},
            "source_ref": "bad-host-ref",
        },
    )
    bad_suffix = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "proof": {"text": "Refs acme/widget#12abc and widget#12xyz and /path/acme/widget#12"},
            "source_ref": "acme/widget#12abc",
        },
    )
    # Cross-kind URLs: /pull/12 points to issue #12; /issues/13 points to merged PR #13.
    cross_issue = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "proof": {"text": "See https://github.com/acme/widget/pull/12"},
            "source_ref": "cross-issue-12",
        },
    )
    cross_pr = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "proof": {"text": "See https://github.com/acme/widget/issues/13"},
            "source_ref": "cross-pr-13",
        },
    )

    await evidence.check_done_evidence(ctx)

    assert (await read_ask(ctx, bad_host["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, bad_suffix["ask_id"]))["looks_done_at"] is None

    row_issue = await read_ask(ctx, cross_issue["ask_id"])
    assert row_issue["looks_done_evidence"]["kind"] == "github_issue"
    assert row_issue["looks_done_evidence"]["reason"] == "completed"
    assert row_issue["looks_done_evidence"]["url"] == "https://github.com/acme/widget/issues/12"

    row_pr = await read_ask(ctx, cross_pr["ask_id"])
    assert row_pr["looks_done_evidence"]["kind"] == "github_pr"
    assert row_pr["looks_done_evidence"]["reason"] == "merged"
    assert row_pr["looks_done_evidence"]["url"] == "https://github.com/acme/widget/pull/13"


async def test_f3_saved_item_time_bound_token_boundary_and_no_meta_match(ctx, app, http):
    """F3: follow-up older than ask, saved:12abc, and mention only in meta do not mark."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    t0 = datetime.now(UTC) - timedelta(hours=2)

    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:312",
            title="Original Acme spec",
            body="Initial spec.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )
        # Follow-up newer than saved:312, but OLDER than the ask's created_at!
        await items.upsert(
            conn,
            source_ref="saved:313",
            title="Pre-ask follow-up",
            body="Updates saved:312 before ask existed.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0 + timedelta(minutes=30),
        )

    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:312"})
    after_ask = datetime.now(UTC) + timedelta(minutes=1)

    async with ctx.pool.connection() as conn:
        # Newer item with trailing letters: saved:312abc
        await items.upsert(
            conn,
            source_ref="saved:314",
            title="Mentions saved:312abc",
            body="See saved:312abc for details.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask,
        )
        # Newer item naming saved:312 ONLY inside unrelated meta
        await items.upsert(
            conn,
            source_ref="saved:315",
            title="Unrelated Acme note",
            body="Nothing about that item here.",
            owner_person_id=ada["id"],
            visibility="team",
            meta={"correlation": {"note": "saved:312"}},
            source_at=after_ask + timedelta(minutes=1),
        )

    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None


async def test_f4_private_saved_item_visibility_web_no_fallback_and_reassignment_guard(
    ctx, app, http, browser
):
    """R1/F4: saved evidence requires team visibility; private owner-only follow-ups never mark."""
    agent_ada = await AgentClient.create(app, http, person="ada", label="Acme bot")
    agent_ben = await AgentClient.create(app, http, person="ben", label="Ben bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")
    t0 = datetime.now(UTC) - timedelta(hours=1)

    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:401",
            title="Shared Acme brief",
            body="Needs Ben's follow-up.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    # Both a cross-person ask (Ada -> Ben) and a self-owned ask (Ben -> Ben) on saved:401.
    created = await agent_ada.call("ask_create", {**ASK_BASE, "source_ref": "saved:401"})
    self_ask = await agent_ben.call("ask_create", {**ASK_BASE, "owner": "ben", "source_ref": "saved:401"})
    after_ask = datetime.now(UTC) + timedelta(minutes=1)

    # Ben (owner) saves a PRIVATE item citing saved:401 -> must NOT mark either ask (R1: team visibility required).
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:402",
            title="Ben secret private notes",
            body="Done with saved:401 (private draft).",
            owner_person_id=ben["id"],
            visibility="private",
            links=[{"url": "https://acme.example/secret-doc"}],
            source_at=after_ask,
        )

    await evidence.check_done_evidence(ctx)
    for ask_id in (created["ask_id"], self_ask["ask_id"]):
        row = await read_ask(ctx, ask_id)
        assert row["looks_done_at"] is None
        assert row["looks_done_evidence"] is None

    # Even if cached saved_item evidence existed in DB for a private item, web page shows nothing to either reader.
    async with ctx.pool.connection() as conn:
        await asks.mark_looks_done(
            conn,
            created["ask_id"],
            {
                "key": "saved:402",
                "kind": "saved_item",
                "ref": "saved:402",
                "title": "Ben secret private notes",
            },
            owner_person_id=ben["id"],
        )

    for viewer in ("ada", "ben"):
        await login(ctx, browser.http, viewer)
        page = await browser.http.get(f"/web/a/{created['ask_id']}")
        assert page.status_code == 200
        assert "Ben secret private notes" not in page.text
        assert "saved:402" not in page.text
        assert "Looks done" not in page.text

    # Re-running evidence check clears that invalid private mark.
    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    # Concurrent reassignment guard: mark_looks_done refuses to write if owner_person_id changed.
    async with ctx.pool.connection() as conn:
        await asks.reassign(conn, created["ask_id"], new_owner_id=ada["id"])
        stale_write = await asks.mark_looks_done(
            conn,
            created["ask_id"],
            {"key": "saved:402", "kind": "saved_item", "ref": "saved:402"},
            owner_person_id=ben["id"],
        )
    assert stale_write is None
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None


async def test_f6_stale_evidence_clicks_ignored_and_refresh_card(
    ctx, app, http, browser, slack_client
):
    """F6: delayed Done/Still open clicks for cleared evidence A do not affect evidence B."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")
    t0 = datetime.now(UTC) - timedelta(hours=1)

    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:650",
            title="Acme rollout check",
            body="Original check.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:650"})
    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:651",
            title="Evidence A",
            body="Mentions saved:650.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask,
        )

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_a = await read_ask(ctx, created["ask_id"])
    assert row_a["looks_done_evidence"]["key"] == "saved:651"
    token_a = evidence.mark_token(row_a)

    # Dismiss A -> ask is open with no evidence.
    await actions.handle(ctx, ben, click(row_a, "still_open", value=token_a))
    assert (await read_ask(ctx, row_a["id"]))["looks_done_at"] is None

    # Delayed "Done" click for A when no evidence is active -> ignored, card refreshed.
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_a, "done", value=token_a))
    still_open = await read_ask(ctx, row_a["id"])
    assert still_open["state"] == "open"
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # Now Evidence B marks the ask.
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:652",
            title="Evidence B",
            body="Final report for saved:650.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask + timedelta(minutes=5),
        )
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_b = await read_ask(ctx, row_a["id"])
    assert row_b["looks_done_evidence"]["key"] == "saved:652"

    # Delayed "Done" and "Still open" clicks for A do NOT answer with B or dismiss B.
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_b, "done", value=token_a))
    await actions.handle(ctx, ben, click(row_b, "still_open", value=token_a))
    after_stale = await read_ask(ctx, row_a["id"])
    assert after_stale["state"] == "open"
    assert after_stale["looks_done_evidence"]["key"] == "saved:652"
    assert "saved:652" not in after_stale["looks_done_dismissed"]
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # Web form with stale evidence_key is also rejected.
    await login(ctx, browser.http, "ben")
    page_resp = await browser.http.get(f"/web/a/{row_b['id']}")
    form = fields(page_resp)
    stale_web = await browser.http.post(
        f"/web/a/{row_b['id']}/answer",
        data={
            "csrf": form["csrf"],
            "seen": form["seen"],
            "action": "done",
            "evidence_key": token_a,
        },
    )
    assert stale_web.status_code == 200
    assert "changed after you opened the page" in stale_web.text
    assert (await read_ask(ctx, row_b["id"]))["state"] == "open"


async def test_f7_multi_owner_saved_source_ref_survives_reassignment(ctx, app, http):
    """T6/R6/F7: saved:<digits>:<any-suffix> normalizes to saved:<digits>, while saved:<digits>abc does not."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    t0 = datetime.now(UTC) - timedelta(hours=1)

    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:701",
            title="Acme team checklist",
            body="Checklist for both owners.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    multi_payload = {k: v for k, v in ASK_BASE.items() if k != "owner"}
    created = await agent.call(
        "ask_create",
        {**multi_payload, "owners": ["ada", "ben"], "source_ref": "saved:701"},
    )
    assert created["count"] == 2
    by_owner = {entry["owner"]: entry["ask_id"] for entry in created["asks"]}

    # Reassign Ben's ask (source_ref='saved:701:ben') to Ada so the suffix no longer equals the owner key.
    async with ctx.pool.connection() as conn:
        await asks.reassign(conn, by_owner["ben"], new_owner_id=ada["id"])

    # T6: any custom colon-separated suffix normalizes to base saved:701.
    custom_multi = await agent.call(
        "ask_create",
        {**ASK_BASE, "owner": "ben", "source_ref": "saved:701:follow-up:alice"},
    )
    custom_digits = await agent.call(
        "ask_create",
        {**ASK_BASE, "owner": "ben", "source_ref": "saved:701:123"},
    )
    # Non-colon suffixes or leading zeros are NOT saved references.
    bad_alpha = await agent.call(
        "ask_create",
        {**ASK_BASE, "owner": "ben", "source_ref": "saved:701abc"},
    )
    bad_zero = await agent.call(
        "ask_create",
        {**ASK_BASE, "owner": "ben", "source_ref": "saved:0701"},
    )

    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:702",
            title="Acme team checklist completed",
            body="Completed everything from saved:701.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=after_ask,
        )

    await evidence.check_done_evidence(ctx)

    for orig_owner in ("ada", "ben"):
        row = await read_ask(ctx, by_owner[orig_owner])
        assert row["source_ref"] == f"saved:701:{orig_owner}"
        assert row["owner_person_id"] == ada["id"]
        assert row["looks_done_at"] is not None
        assert row["looks_done_evidence"]["key"] == "saved:702"
        assert row["looks_done_evidence"]["source_ref"] == "saved:701"

    for ask_entry in (custom_multi, custom_digits):
        row = await read_ask(ctx, ask_entry["ask_id"])
        assert row["looks_done_at"] is not None
        assert row["looks_done_evidence"]["key"] == "saved:702"
        assert row["looks_done_evidence"]["source_ref"] == "saved:701"

    assert (await read_ask(ctx, bad_alpha["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, bad_zero["ask_id"]))["looks_done_at"] is None


async def test_f9_huge_number_ignored_per_ask_isolation_and_schedule(
    ctx, app, http, monkeypatch, caplog
):
    """F9: 4,301-digit numbers are ignored, one bad ask does not block others, and 60s schedule is registered."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")

    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 88,
                "title": "Healthy completed issue",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/88",
                "labels": [],
                "assignees": [],
            },
            {},
        )

    huge_digits = "9" * 4301
    ask_huge = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "question": "Huge number secret-question-phrase?",
            "proof": {
                "text": f"See acme/widget#{huge_digits} and https://github.com/acme/widget/issues/{huge_digits} and acme/widget#1000000001",
                "repo": "acme/widget",
                "issue": huge_digits,
            },
            "source_ref": f"saved:{huge_digits}",
        },
    )
    ask_bad = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "question": "Unique sensitive ask content should never be logged",
            "source_ref": "acme-bad-ask",
        },
    )
    ask_good = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "source_ref": "acme/widget#88",
        },
    )

    # Inject a failure for ask_bad only and ensure ask_good still gets marked without logging ask content.
    real_check = evidence._check_one_ask

    async def flaky_check(c, ask, refs, lanes_map):
        if ask["id"] == ask_bad["ask_id"]:
            raise RuntimeError("boom on bad ask")
        return await real_check(c, ask, refs, lanes_map)

    monkeypatch.setattr(evidence, "_check_one_ask", flaky_check)

    with caplog.at_level(logging.ERROR, logger="illo.asks.evidence"):
        marked = await evidence.check_done_evidence(ctx)

    assert marked == 1
    assert (await read_ask(ctx, ask_huge["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, ask_bad["ask_id"]))["looks_done_at"] is None
    good_row = await read_ask(ctx, ask_good["ask_id"])
    assert good_row["looks_done_at"] is not None
    assert good_row["looks_done_evidence"]["key"] == "github:acme/widget#88"

    # Logged error must reference only the ask id, never ask content.
    assert any(str(ask_bad["ask_id"]) in rec.getMessage() for rec in caplog.records)
    assert not any("Unique sensitive ask content" in rec.getMessage() for rec in caplog.records)

    # Verify asks.setup registers the 60-second evidence check job next to the 2-second check_asks job.
    scheduled: list[tuple[float, str]] = []

    class FakeRegistry:
        def register(self, *_args, **_kwargs):
            pass

        def register_claim(self, *_args, **_kwargs):
            pass

    class FakeCtx:
        slack_actions = FakeRegistry()
        gateway = FakeRegistry()

        def every(self, seconds, fn):
            scheduled.append((seconds, fn.__name__))

    await asks_pkg.setup(FakeCtx())
    assert (2, "check_asks") in scheduled
    assert (60, "check_evidence") in scheduled


async def test_f9_remote_fetch_cap_and_timeout(ctx, app, http, monkeypatch):
    """F9: remote GitHub fetches are capped per pass and timed out cleanly."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    monkeypatch.setattr(evidence, "_MAX_REMOTE_FETCHES_PER_PASS", 2)
    monkeypatch.setattr(evidence, "_REMOTE_FETCH_TIMEOUT_SECONDS", 0.05)

    for num in (901, 902, 903):
        ctx.github_client.issues.append(
            {
                "repo": "acme/widget",
                "number": num,
                "title": f"Acme remote issue {num}",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T12:00:00Z",
                "html_url": f"https://github.com/acme/widget/issues/{num}",
                "labels": [],
                "assignees": [],
            }
        )

    ask_slow = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#900"})
    ask_1 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#901"})
    ask_2 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#902"})
    ask_3 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#903"})

    real_get_issue = ctx.github_client.get_issue

    async def slow_on_900(repo, number):
        if number == 900:
            await asyncio.sleep(5)
        return await real_get_issue(repo, number)

    monkeypatch.setattr(ctx.github_client, "get_issue", slow_on_900)

    # Budget is 2: #900 times out (1), #901 fetches & marks (2), #902 and #903 wait for next pass.
    marked = await evidence.check_done_evidence(ctx)
    assert marked == 1
    assert (await read_ask(ctx, ask_slow["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, ask_1["ask_id"]))["looks_done_at"] is not None
    assert (await read_ask(ctx, ask_2["ask_id"]))["looks_done_at"] is None
    assert (await read_ask(ctx, ask_3["ask_id"]))["looks_done_at"] is None

    # Second pass: #900 is in miss cache (does not burn budget), so #902 and #903 both get fetched & marked.
    marked_second = await evidence.check_done_evidence(ctx)
    assert marked_second == 2
    assert (await read_ask(ctx, ask_2["ask_id"]))["looks_done_at"] is not None
    assert (await read_ask(ctx, ask_3["ask_id"]))["looks_done_at"] is not None


async def test_r2_legacy_lane_missing_item_type_triggers_fetch_and_resync(ctx, app, http):
    """R2: pre-existing GitHub lanes lacking item_type are fetched, re-synced, and evaluated."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")

    # Seed two legacy GitHub lanes (links have kind='github' but no item_type/closed_reason/merged).
    async with ctx.pool.connection() as conn:
        await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#250",
            title="Legacy completed issue",
            state="done",
            links=[{"url": "https://github.com/acme/widget/issues/250", "kind": "github"}],
            repo="acme/widget",
        )
        await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#251",
            title="Legacy not_planned issue",
            state="failed",
            links=[{"url": "https://github.com/acme/widget/issues/251", "kind": "github"}],
            repo="acme/widget",
        )
        # An older sync stored closed_at with the state, as sync_item always did.
        await conn.execute(
            "UPDATE lanes SET closed_at=%s WHERE source='github' AND external_id=%s",
            (datetime(2026, 11, 10, 14, 0, tzinfo=UTC), "acme/widget#250"),
        )
        await conn.execute(
            "UPDATE lanes SET closed_at=%s WHERE source='github' AND external_id=%s",
            (datetime(2026, 11, 10, 14, 5, tzinfo=UTC), "acme/widget#251"),
        )

    ctx.github_client.issues.extend(
        [
            {
                "repo": "acme/widget",
                "number": 250,
                "title": "Legacy completed issue",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T14:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/250",
                "labels": [],
                "assignees": [],
            },
            {
                "repo": "acme/widget",
                "number": 251,
                "title": "Legacy not_planned issue",
                "state": "closed",
                "state_reason": "not_planned",
                "closed_at": "2026-11-10T14:05:00Z",
                "html_url": "https://github.com/acme/widget/issues/251",
                "labels": [],
                "assignees": [],
            },
        ]
    )

    ask_done = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#250"})
    ask_not_planned = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#251"})

    marked = await evidence.check_done_evidence(ctx)
    assert marked == 1

    done_row = await read_ask(ctx, ask_done["ask_id"])
    assert done_row["looks_done_at"] is not None
    assert done_row["looks_done_evidence"]["key"] == "github:acme/widget#250"
    assert done_row["looks_done_evidence"]["kind"] == "github_issue"
    assert (await read_ask(ctx, ask_not_planned["ask_id"]))["looks_done_at"] is None

    # Second pass: both lanes now have item_type synced, so zero GitHub fetches are made.
    ctx.github_client.calls.clear()
    assert await evidence.check_done_evidence(ctx) == 0
    assert ctx.github_client.calls == []


async def test_r3_many_failing_refs_do_not_starve_valid_ref(ctx, app, http, monkeypatch):
    """R3: more failing refs than per-pass budget ahead of a valid ref cannot starve it."""
    from illo.connectors.github_client import GitHubError

    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    monkeypatch.setattr(evidence, "_MAX_REMOTE_FETCHES_PER_PASS", 3)
    # Disable miss cache TTL so failing refs remain eligible every pass, proving last_attempt prevents starvation.
    monkeypatch.setattr(evidence, "_MISS_TTL_SECONDS", 0.0)

    failing_nums = list(range(3001, 3009))  # 8 failing refs > budget of 3
    for num in failing_nums:
        await agent.call("ask_create", {**ASK_BASE, "source_ref": f"acme/widget#{num}"})

    merged_at = "2026-11-10T18:00:00Z"
    ctx.github_client.pulls.append(
        {
            "repo": "acme/widget",
            "number": 3099,
            "title": "Valid Acme merged PR",
            "state": "closed",
            "closed_at": merged_at,
            "html_url": "https://github.com/acme/widget/pull/3099",
            "pull_request": {"merged_at": merged_at},
            "labels": [],
            "assignees": [],
        }
    )
    ask_valid = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#3099"})

    real_get_issue = ctx.github_client.get_issue

    async def fail_first_eight(repo, number):
        if number in failing_nums:
            ctx.github_client.calls.append({"method": "get_issue", "repo": repo, "number": number})
            raise GitHubError(500)
        return await real_get_issue(repo, number)

    monkeypatch.setattr(ctx.github_client, "get_issue", fail_first_eight)

    # Pass 1 tries 3001..3003, pass 2 tries 3004..3006, pass 3 tries 3007, 3008, and 3099!
    assert await evidence.check_done_evidence(ctx) == 0
    assert await evidence.check_done_evidence(ctx) == 0
    assert await evidence.check_done_evidence(ctx) == 1

    valid_row = await read_ask(ctx, ask_valid["ask_id"])
    assert valid_row["looks_done_at"] is not None
    assert valid_row["looks_done_evidence"]["kind"] == "github_pr"
    assert valid_row["looks_done_evidence"]["key"] == "github:acme/widget#3099"
    assert not any(c["method"] == "get_pull" for c in ctx.github_client.calls)


async def test_r4_versioned_click_after_reopen_reclose_and_click_after_lane_reopened(
    ctx, app, http, browser, slack_client
):
    """R4: stale mark version clicks are ignored; clicks after lane reopens do nothing and refresh card."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ben = await member(ctx, "ben")

    async def set_issue_state(state: str, *, reason: str | None = None, closed_at: str | None = None):
        async with ctx.pool.connection() as conn:
            await github_ledger.sync_item(
                conn,
                "acme/widget",
                {
                    "number": 401,
                    "title": "Acme release gate",
                    "state": state,
                    "state_reason": reason,
                    "closed_at": closed_at,
                    "html_url": "https://github.com/acme/widget/issues/401",
                    "labels": [],
                    "assignees": [],
                },
                {},
            )

    await set_issue_state("closed", reason="completed", closed_at="2026-11-10T10:00:00Z")
    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#401"})

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_v1 = await read_ask(ctx, created["ask_id"])
    token_v1 = evidence.mark_token(row_v1)
    assert token_v1 is not None

    # Reopen issue -> mark clears; re-close issue -> re-marked with same key but new version timestamp.
    await set_issue_state("open", reason="reopened", closed_at=None)
    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    await set_issue_state("closed", reason="completed", closed_at="2026-11-10T11:00:00Z")
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_v2 = await read_ask(ctx, created["ask_id"])
    token_v2 = evidence.mark_token(row_v2)
    assert token_v2 is not None and token_v2 != token_v1

    # 1. Stale version click (same evidence key, old version) is ignored on Slack and refreshes card.
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_v2, "done", value=token_v1))
    await actions.handle(ctx, ben, click(row_v2, "still_open", value=token_v1))
    after_old = await read_ask(ctx, created["ask_id"])
    assert after_old["state"] == "open"
    assert evidence.mark_token(after_old) == token_v2
    assert after_old["looks_done_dismissed"] == []
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # Stale version token on web POST is also ignored even with fresh page seen stamp.
    await login(ctx, browser.http, "ben")
    page_v2 = await browser.http.get(f"/web/a/{created['ask_id']}")
    form_v2 = fields(page_v2)
    assert _evidence_key_field(page_v2) == token_v2
    stale_web = await browser.http.post(
        f"/web/a/{created['ask_id']}/answer",
        data={
            "csrf": form_v2["csrf"],
            "seen": form_v2["seen"],
            "action": "done",
            "evidence_key": token_v1,
        },
    )
    assert stale_web.status_code == 200
    assert "changed after you opened the page" in stale_web.text
    assert (await read_ask(ctx, created["ask_id"]))["state"] == "open"

    # 2. Lane reopens BEFORE 60s evidence pass runs: Slack click with CURRENT token_v2 is ignored.
    await set_issue_state("open", reason="reopened", closed_at=None)
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_v2, "done", value=token_v2))
    after_reopen_slack = await read_ask(ctx, created["ask_id"])
    assert after_reopen_slack["state"] == "open"
    assert after_reopen_slack["looks_done_at"] is None
    assert after_reopen_slack["looks_done_dismissed"] == []
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # 3. Re-close and re-mark (v3), load web page, then reopen lane BEFORE web POST -> ignored + refreshed.
    await set_issue_state("closed", reason="completed", closed_at="2026-11-10T12:00:00Z")
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_v3 = await read_ask(ctx, created["ask_id"])
    token_v3 = evidence.mark_token(row_v3)
    page_v3 = await browser.http.get(f"/web/a/{created['ask_id']}")
    form_v3 = fields(page_v3)
    assert _evidence_key_field(page_v3) == token_v3

    await set_issue_state("open", reason="reopened", closed_at=None)
    slack_client.calls.clear()
    reopen_web = await browser.http.post(
        f"/web/a/{created['ask_id']}/answer",
        data={
            "csrf": form_v3["csrf"],
            "seen": form_v3["seen"],
            "action": "done",
            "evidence_key": token_v3,
        },
    )
    assert reopen_web.status_code == 200
    assert "changed after you opened the page" in reopen_web.text
    assert "Looks done" not in reopen_web.text
    after_reopen_web = await read_ask(ctx, created["ask_id"])
    assert after_reopen_web["state"] == "open"
    assert after_reopen_web["looks_done_at"] is None
    assert after_reopen_web["looks_done_dismissed"] == []
    assert any(c["method"] == "chat_update" for c in slack_client.calls)


async def test_r5_full_url_span_masked_before_shorthand_regex(ctx, app, http):
    """R5: full scheme://... URL spans up to whitespace are masked before shorthand regexes."""
    assert (
        evidence.extract_github_refs(
            {
                "source_ref": "non-gh-url",
                "proof": {
                    "text": (
                        "See https://example.org/path(acme/widget#12) "
                        "and https://example.org/path[acme/widget#12] "
                        "and custom+scheme://host/x(widget#12)"
                    )
                },
            },
            ["acme/widget"],
        )
        == []
    )
    # Legitimate GitHub URLs in parens and separate shorthands after whitespace still extract cleanly.
    assert evidence.extract_github_refs(
        {
            "source_ref": "valid-urls",
            "proof": {
                "text": (
                    "Ignore https://example.org/path(acme/widget#12) "
                    "but keep (https://github.com/acme/widget/issues/13) and acme/widget#14"
                )
            },
        },
        ["acme/widget"],
    ) == [("acme/widget", 13), ("acme/widget", 14)]


async def test_r8_actions_handle_missing_ask_returns_cleanly(ctx):
    """R8: clicking an action for a missing ask returns cleanly without raising TypeError."""
    ben = await member(ctx, "ben")
    for op in ("done", "still_open", "age_done", "age_still_open", "age_cancel"):
        result = await actions.handle(
            ctx,
            ben,
            {
                "action_id": f"ask:99999999:{op}",
                "value": "github:acme/widget#1@2026-11-10T00:00:00+00:00",
                "channel": "D_MISSING",
                "message_ts": "1234.5678",
            },
        )
        assert result is None


async def test_t1_evidence_prefetch_never_overwrites_existing_github_lane(
    ctx, app, http, monkeypatch
):
    """T1: in-flight closed fetch cannot overwrite a reopened lane; legacy PR in review keeps review."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")

    # 1. Existing legacy lane (#510) in 'done' without item_type, with a lane-backed ask and a no-lane ask.
    #    While the evidence fetch for #510 is in flight (returning stale 'closed'), the poller reopens it.
    # 2. Missing lane (#511): while fetch returns stale 'closed', poller creates it as 'open'.
    # 3. Existing legacy PR lane (#512) in 'review' without item_type, with extra links/title/summary.
    # 4. Existing legacy lane (#513) in 'open' without item_type while fetch returns 'closed'.
    async with ctx.pool.connection() as conn:
        lane_510 = await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#510",
            title="Legacy Acme issue 510",
            state="done",
            links=[{"url": "https://github.com/acme/widget/issues/510", "kind": "github"}],
            repo="acme/widget",
        )
        lane_backed_ask = await asks.create(
            conn,
            owner_person_id=ben["id"],
            requester_person_id=ada["id"],
            lane_id=lane_510["id"],
            question="Confirm Acme lane 510 check?",
            options=ASK_BASE["options"],
            recommended_option="done",
            source_ref="lane-510-check",
        )
        await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#512",
            title="Legacy Acme PR 512",
            state="review",
            summary="Original Acme PR summary",
            links=[
                {
                    "url": "https://github.com/acme/widget/pull/512",
                    "kind": "github",
                    "author_login": "ada",
                },
                {
                    "kind": "closes",
                    "url": "https://github.com/acme/widget/issues/510",
                    "external_id": "acme/widget#510",
                    "lane_id": lane_510["id"],
                },
            ],
            repo="acme/widget",
        )
        await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#513",
            title="Legacy Acme open issue 513",
            state="open",
            links=[{"url": "https://github.com/acme/widget/issues/513", "kind": "github"}],
            repo="acme/widget",
        )

    ask_510 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#510"})
    ask_511 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#511"})
    ask_512 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#512"})
    ask_513 = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#513"})

    async def racing_get_issue(repo, number):
        ctx.github_client.calls.append({"method": "get_issue", "repo": repo, "number": number})
        if number == 510:
            # Poller reopens #510 while the closed fetch is in flight.
            async with ctx.pool.connection() as conn:
                await github_ledger.lock_repository(conn, repo.lower())
                await github_ledger.sync_item(
                    conn,
                    repo,
                    {
                        "number": 510,
                        "title": "Reopened Acme issue 510",
                        "state": "open",
                        "state_reason": "reopened",
                        "closed_at": None,
                        "html_url": "https://github.com/acme/widget/issues/510",
                        "labels": [],
                        "assignees": [],
                    },
                    {},
                )
            return {
                "number": 510,
                "title": "Stale closed Acme issue 510",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T10:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/510",
                "labels": [],
                "assignees": [],
            }
        if number == 511:
            # Poller creates missing lane #511 as open while closed fetch is in flight.
            async with ctx.pool.connection() as conn:
                await github_ledger.lock_repository(conn, repo.lower())
                await github_ledger.sync_item(
                    conn,
                    repo,
                    {
                        "number": 511,
                        "title": "Created open Acme issue 511",
                        "state": "open",
                        "closed_at": None,
                        "html_url": "https://github.com/acme/widget/issues/511",
                        "labels": [],
                        "assignees": [],
                    },
                    {},
                )
            return {
                "number": 511,
                "title": "Stale closed Acme issue 511",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T10:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/511",
                "labels": [],
                "assignees": [],
            }
        if number == 512:
            # Issues API response for PR lacks requested_reviewers and has different title/body.
            return {
                "number": 512,
                "title": "Overwritten title should not apply",
                "body": "Overwritten body should not apply",
                "state": "open",
                "html_url": "https://github.com/acme/widget/pull/512",
                "pull_request": {"merged_at": None},
                "labels": [],
                "assignees": [],
            }
        if number == 513:
            return {
                "number": 513,
                "title": "Stale closed Acme issue 513",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T10:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/513",
                "labels": [],
                "assignees": [],
            }
        return None

    monkeypatch.setattr(ctx.github_client, "get_issue", racing_get_issue)

    assert await evidence.check_done_evidence(ctx) == 0
    await service.tick(ctx)

    async with ctx.pool.connection() as conn:
        row_510 = await one(conn, "SELECT * FROM lanes WHERE external_id='acme/widget#510'")
        row_511 = await one(conn, "SELECT * FROM lanes WHERE external_id='acme/widget#511'")
        row_512 = await one(conn, "SELECT * FROM lanes WHERE external_id='acme/widget#512'")
        row_513 = await one(conn, "SELECT * FROM lanes WHERE external_id='acme/widget#513'")

    # #510 stayed open (poller's reopen won) and its lane-backed ask was NOT cancelled by close_stale.
    assert row_510["state"] == "open"
    assert row_510["closed_at"] is None
    assert row_510["title"] == "Reopened Acme issue 510"
    assert (await read_ask(ctx, lane_backed_ask["id"]))["state"] == "open"
    assert (await read_ask(ctx, ask_510["ask_id"]))["looks_done_at"] is None

    # #511 stayed open (poller's creation won).
    assert row_511["state"] == "open"
    assert row_511["closed_at"] is None
    assert (await read_ask(ctx, ask_511["ask_id"]))["looks_done_at"] is None

    # #512 is an open legacy lane: it cannot give evidence, so it is not fetched or changed.
    assert row_512["state"] == "review"
    assert row_512["closed_at"] is None
    assert row_512["title"] == "Legacy Acme PR 512"
    assert row_512["summary"] == "Original Acme PR summary"
    assert len(row_512["links"]) == 2
    assert row_512["links"][0]["kind"] == "github"
    assert row_512["links"][0]["author_login"] == "ada"
    assert "item_type" not in row_512["links"][0]
    assert row_512["links"][1]["kind"] == "closes"
    assert (await read_ask(ctx, ask_512["ask_id"]))["looks_done_at"] is None

    # #513 stayed 'open' with closed_at=None and gave no evidence despite closed backfill snapshot.
    assert row_513["state"] == "open"
    assert row_513["closed_at"] is None
    assert (await read_ask(ctx, ask_513["ask_id"]))["looks_done_at"] is None

    # Subsequent pass does not re-fetch any of the now-populated lanes.
    ctx.github_client.calls.clear()
    assert await evidence.check_done_evidence(ctx) == 0
    assert ctx.github_client.calls == []


async def test_t2_saved_item_becoming_private_rejected_by_done_and_cleared(
    ctx, app, http, browser, slack_client
):
    """T2: a saved-item mark whose item becomes private is rejected by Slack & web Done and cleared."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")
    t0 = datetime.now(UTC) - timedelta(hours=1)

    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:801",
            title="Acme release notes",
            body="Waiting for verification.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0,
        )

    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:801"})
    after_ask = datetime.now(UTC) + timedelta(minutes=1)
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:802",
            title="Acme verification report",
            body="Completed saved:801.",
            owner_person_id=ben["id"],
            visibility="team",
            source_at=after_ask,
        )

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row = await read_ask(ctx, created["ask_id"])
    assert row["looks_done_evidence"]["key"] == "saved:802"
    token_1 = evidence.mark_token(row)

    # 1. Item becomes private BEFORE Slack Done click (even though Ben owns the item): rejected & cleared.
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='private' WHERE source_ref='saved:802'")
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row, "done", value=token_1))
    after_slack = await read_ask(ctx, row["id"])
    assert after_slack["state"] == "open"
    assert after_slack["looks_done_at"] is None
    assert after_slack["looks_done_evidence"] is None
    assert after_slack["looks_done_dismissed"] == []
    assert any(c["method"] == "chat_update" for c in slack_client.calls)
    assert f"ask:{row['id']}:done" not in _block_action_ids(
        _latest_card_blocks(slack_client, row["slack_ts"])
    )

    # 2. Restore team visibility, re-mark, open web page, then make private BEFORE web Done POST.
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='team' WHERE source_ref='saved:802'")
    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_2 = await read_ask(ctx, row["id"])
    token_2 = evidence.mark_token(row_2)
    await login(ctx, browser.http, "ben")
    page_resp = await browser.http.get(f"/web/a/{row['id']}")
    form = fields(page_resp)
    assert _evidence_key_field(page_resp) == token_2

    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='private' WHERE source_ref='saved:802'")
    slack_client.calls.clear()
    web_resp = await browser.http.post(
        f"/web/a/{row['id']}/answer",
        data={
            "csrf": form["csrf"],
            "seen": form["seen"],
            "action": "done",
            "evidence_key": token_2,
        },
    )
    assert web_resp.status_code == 200
    assert "changed after you opened the page" in web_resp.text
    assert "Looks done" not in web_resp.text
    after_web = await read_ask(ctx, row["id"])
    assert after_web["state"] == "open"
    assert after_web["looks_done_at"] is None
    assert after_web["looks_done_evidence"] is None
    assert after_web["looks_done_dismissed"] == []
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # 3. 60-second evidence pass also clears an existing saved mark when its item becomes private.
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='team' WHERE source_ref='saved:802'")
    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, row["id"]))["looks_done_at"] is not None
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='private' WHERE source_ref='saved:802'")
    await evidence.check_done_evidence(ctx)
    assert (await read_ask(ctx, row["id"]))["looks_done_at"] is None


async def test_t3_reopen_reclose_between_passes_rotates_token_and_ignores_old_click(
    ctx, app, http, browser, slack_client
):
    """T3: reopen+reclose between passes produces a new token; clicks bound to the old close are ignored."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ben = await member(ctx, "ben")

    async def sync_520(state: str, *, reason: str | None = None, closed_at: str | None = None):
        async with ctx.pool.connection() as conn:
            await github_ledger.sync_item(
                conn,
                "acme/widget",
                {
                    "number": 520,
                    "title": "Acme reclose test",
                    "state": state,
                    "state_reason": reason,
                    "closed_at": closed_at,
                    "html_url": "https://github.com/acme/widget/issues/520",
                    "labels": [],
                    "assignees": [],
                },
                {},
            )

    await sync_520("closed", reason="completed", closed_at="2026-11-10T10:00:00Z")
    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "acme/widget#520"})

    await evidence.check_done_evidence(ctx)
    await service.tick(ctx)
    row_1 = await read_ask(ctx, created["ask_id"])
    token_1 = evidence.mark_token(row_1)
    assert token_1 is not None

    # 1. Reopen + reclose BETWEEN passes (no pass ran while open). Next pass rotates mark & token.
    await sync_520("open", reason="reopened", closed_at=None)
    await sync_520("closed", reason="completed", closed_at="2026-11-10T11:00:00Z")

    assert await evidence.check_done_evidence(ctx) == 1
    await service.tick(ctx)
    row_2 = await read_ask(ctx, created["ask_id"])
    token_2 = evidence.mark_token(row_2)
    assert token_2 is not None and token_2 != token_1
    assert evidence.parse_timestamp(row_2["looks_done_evidence"]["closed_at"]) == evidence.parse_timestamp(
        "2026-11-10T11:00:00Z"
    )

    # Old click (token_1) is ignored and refreshes card.
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_2, "done", value=token_1))
    after_old = await read_ask(ctx, created["ask_id"])
    assert after_old["state"] == "open"
    assert evidence.mark_token(after_old) == token_2
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # 2. Reopen + reclose BEFORE the next pass runs: click with token_2 is rejected under lock & refreshes.
    await sync_520("open", reason="reopened", closed_at=None)
    await sync_520("closed", reason="completed", closed_at="2026-11-10T12:00:00Z")
    slack_client.calls.clear()
    await actions.handle(ctx, ben, click(row_2, "done", value=token_2))
    after_stale_click = await read_ask(ctx, created["ask_id"])
    assert after_stale_click["state"] == "open"
    assert after_stale_click["looks_done_at"] is None
    assert any(c["method"] == "chat_update" for c in slack_client.calls)

    # 3. Same check on web POST: load page on T3, reopen+reclose to T4 before POST -> rejected & refreshed.
    assert await evidence.check_done_evidence(ctx) == 1
    await service.tick(ctx)
    row_3 = await read_ask(ctx, created["ask_id"])
    token_3 = evidence.mark_token(row_3)
    await login(ctx, browser.http, "ben")
    page_3 = await browser.http.get(f"/web/a/{created['ask_id']}")
    form_3 = fields(page_3)
    assert _evidence_key_field(page_3) == token_3

    await sync_520("open", reason="reopened", closed_at=None)
    await sync_520("closed", reason="completed", closed_at="2026-11-10T13:00:00Z")
    slack_client.calls.clear()
    web_stale = await browser.http.post(
        f"/web/a/{created['ask_id']}/answer",
        data={
            "csrf": form_3["csrf"],
            "seen": form_3["seen"],
            "action": "done",
            "evidence_key": token_3,
        },
    )
    assert web_stale.status_code == 200
    assert "changed after you opened the page" in web_stale.text
    assert (await read_ask(ctx, created["ask_id"]))["state"] == "open"
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None
    assert any(c["method"] == "chat_update" for c in slack_client.calls)


async def test_t4_age_reminder_waits_for_evidence_pass_and_age_done_uses_valid_evidence(
    ctx, app, http, slack_client
):
    """T4: 7-day age reminder waits for first evidence pass (due_at unchanged); age_done uses valid mark."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ada = await member(ctx, "ada")
    ben = await member(ctx, "ben")

    # Sync issue #530 as already closed before the first evidence pass.
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 530,
                "title": "Already closed Acme issue 530",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-10T10:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/530",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        await items.upsert(
            conn,
            source_ref="saved:830",
            title="Acme checklist 830",
            body="Checklist pending.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=datetime.now(UTC) - timedelta(days=9),
        )

    due_ask = await agent.call(
        "ask_create",
        {
            **ASK_BASE,
            "source_ref": "t4-due",
            "due_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        },
    )
    old_with_closed_issue = await agent.call(
        "ask_create", {**ASK_BASE, "source_ref": "acme/widget#530"}
    )
    old_for_valid_mark = await agent.call(
        "ask_create", {**ASK_BASE, "source_ref": "acme/widget#531"}
    )
    old_for_invalid_mark = await agent.call(
        "ask_create", {**ASK_BASE, "source_ref": "saved:830"}
    )
    old_no_mark = await agent.call("ask_create", {**ASK_BASE, "source_ref": "t4-plain"})

    await service.tick(ctx)
    old_time = datetime.now(UTC) - timedelta(days=8)
    async with ctx.pool.connection() as conn:
        for ask_id in (
            old_with_closed_issue["ask_id"],
            old_for_valid_mark["ask_id"],
            old_for_invalid_mark["ask_id"],
            old_no_mark["ask_id"],
        ):
            await conn.execute("UPDATE asks SET created_at=%s WHERE id=%s", (old_time, ask_id))

    # 1. Before evidence pass runs: due_at reminder fires, but 7-day age reminders are skipped.
    slack_client.calls.clear()
    await reminders.remind(ctx)
    assert (await read_ask(ctx, due_ask["ask_id"]))["reminded_at"] is not None
    assert any(c.get("text") == reminders.REMINDER for c in slack_client.calls)
    assert not any(c.get("text") == reminders.AGE_REMINDER for c in slack_client.calls)
    for ask_id in (
        old_with_closed_issue["ask_id"],
        old_for_valid_mark["ask_id"],
        old_for_invalid_mark["ask_id"],
        old_no_mark["ask_id"],
    ):
        assert (await read_ask(ctx, ask_id))["reminded_at"] is None

    # 2. First evidence pass marks old_with_closed_issue and unlocks 7-day age reminders.
    assert await evidence.check_done_evidence(ctx) == 1
    assert (await read_ask(ctx, old_with_closed_issue["ask_id"]))["looks_done_at"] is not None

    await reminders.remind(ctx)
    assert (await read_ask(ctx, old_with_closed_issue["ask_id"]))["reminded_at"] is None
    for ask_id in (
        old_for_valid_mark["ask_id"],
        old_for_invalid_mark["ask_id"],
        old_no_mark["ask_id"],
    ):
        assert (await read_ask(ctx, ask_id))["reminded_at"] is not None

    reminder_posts = {
        m["thread_ts"]: m
        for m in slack_client.messages.values()
        if m.get("text") == reminders.AGE_REMINDER
    }

    # 3. Evidence arrives AFTER the 7-day reminder was posted.
    async with ctx.pool.connection() as conn:
        await github_ledger.sync_item(
            conn,
            "acme/widget",
            {
                "number": 531,
                "title": "Completed Acme issue 531",
                "state": "closed",
                "state_reason": "completed",
                "closed_at": "2026-11-11T10:00:00Z",
                "html_url": "https://github.com/acme/widget/issues/531",
                "labels": [],
                "assignees": [],
            },
            {},
        )
        await items.upsert(
            conn,
            source_ref="saved:831",
            title="Follow-up to 830",
            body="Done with saved:830.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=datetime.now(UTC) + timedelta(minutes=1),
        )
    assert await evidence.check_done_evidence(ctx) == 2

    # Make saved:831 private before clicking age_done on old_for_invalid_mark.
    async with ctx.pool.connection() as conn:
        await conn.execute("UPDATE items SET visibility='private' WHERE source_ref='saved:831'")

    # Click age_done on all three reminded asks:
    # - old_for_valid_mark has valid GitHub mark -> records done_answer_text(ask)
    # - old_for_invalid_mark has private saved mark -> falls back to plain "Done"
    # - old_no_mark has no mark -> plain "Done"
    for ask_id, expected_text in (
        (old_for_valid_mark["ask_id"], "Done — evidence: https://github.com/acme/widget/issues/531"),
        (old_for_invalid_mark["ask_id"], "Done"),
        (old_no_mark["ask_id"], "Done"),
    ):
        row = await read_ask(ctx, ask_id)
        post = reminder_posts[row["slack_ts"]]
        await actions.handle(
            ctx,
            ben,
            {
                "action_id": f"ask:{ask_id}:age_done",
                "channel": row["slack_channel"],
                "message_ts": post["ts"],
                "thread_ts": row["slack_ts"],
            },
        )
        answered = await read_ask(ctx, ask_id)
        assert answered["state"] == "answered"
        assert answered["answer_text"] == expected_text


async def test_t5_schemeless_urls_masked_before_shorthand_regex():
    """T5: network-path URLs (//host/...) and www.-prefixed tokens produce no GitHub refs."""
    for text in (
        "//example.invalid/?q=acme/widget#12",
        "www.example.invalid/acme/widget#12",
        "See (//example.invalid/?q=acme/widget#12) and (www.example.invalid/acme/widget#12)",
        "Check WWW.EXAMPLE.INVALID/path(widget#12) and url=//example.invalid/path(acme/widget#12)",
    ):
        assert (
            evidence.extract_github_refs(
                {"source_ref": "schemeless-url", "proof": {"text": text}},
                ["acme/widget"],
            )
            == []
        )

    assert evidence.extract_github_refs(
        {
            "source_ref": "schemeless-plus-real",
            "proof": {
                "text": (
                    "Ignore //example.invalid/?q=acme/widget#12 and www.example.invalid/acme/widget#12 "
                    "but keep // comment acme/widget#14 and widget#15"
                )
            },
        },
        ["acme/widget"],
    ) == [("acme/widget", 14), ("acme/widget", 15)]


def test_schemeless_url_with_nested_github_url_gives_no_reference():
    """A GitHub URL inside the query of a scheme-less URL is not a reference."""
    for text in (
        "//example.invalid/?next=https://github.com/acme/widget/issues/12",
        "www.example.invalid/?next=https://github.com/acme/widget/issues/12",
        "URL:www.example.invalid/?issue=widget#12",
    ):
        assert (
            evidence.extract_github_refs({"source_ref": "nested", "proof": {"text": text}}, ["acme/widget"])
            == []
        )
    assert evidence.extract_github_refs(
        {"source_ref": "https://github.com/acme/widget/issues/16"}, ["acme/widget"]
    ) == [("acme/widget", 16)]
    assert evidence.extract_github_refs(
        {"source_ref": "https://www.github.com/acme/widget/issues/17"}, ["acme/widget"]
    ) == []


async def test_backfill_skips_when_fetched_item_disagrees_with_lane(ctx):
    """A legacy lane is not backfilled from a snapshot with another state or close time."""
    async with ctx.pool.connection() as conn:
        await lanes.upsert(
            conn,
            source="github",
            external_id="acme/widget#260",
            title="Legacy issue closed twice",
            state="done",
            links=[{"url": "https://github.com/acme/widget/issues/260", "kind": "github"}],
            repo="acme/widget",
        )
        await conn.execute(
            "UPDATE lanes SET closed_at=%s WHERE source='github' AND external_id=%s",
            (datetime(2026, 11, 1, 9, 0, tzinfo=UTC), "acme/widget#260"),
        )
        item = {
            "number": 260,
            "title": "Legacy issue closed twice",
            "state": "closed",
            "state_reason": "completed",
            "closed_at": "2026-12-02T09:00:00Z",
            "labels": [],
            "assignees": [],
        }
        await github_ledger.lock_repository(conn, "acme/widget")
        lane = await github_ledger.backfill_or_sync_item(conn, "acme/widget", item, {})
        assert "item_type" not in lane["links"][0]
        assert evidence.github_evidence_from_lane(lane, "acme/widget", 260) is None

        lane = await github_ledger.backfill_or_sync_item(
            conn, "acme/widget", {**item, "closed_at": "2026-11-01T09:00:00Z"}, {}
        )
        assert lane["links"][0]["item_type"] == "issue"
        assert evidence.github_evidence_from_lane(lane, "acme/widget", 260) is not None


async def test_closed_ask_hides_its_old_mark_in_ask_list(ctx, app, http):
    """ask_list shows a looks-done mark only while the ask is open."""
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    created = await agent.call("ask_create", {**ASK_BASE, "source_ref": "closed-ask-mark"})
    async with ctx.pool.connection() as conn:
        row = await read_ask(ctx, created["ask_id"])
        evidence_row = {
            "key": "github:acme/widget#270",
            "kind": "github_issue",
            "ref": "acme/widget#270",
            "url": "https://github.com/acme/widget/issues/270",
            "title": "Acme rollout",
            "closed_at": "2026-12-01T09:00:00+00:00",
            "reason": "completed",
        }
        assert await asks.mark_looks_done(
            conn, row["id"], evidence_row, owner_person_id=row["owner_person_id"]
        )
    listed = await agent.call("ask_list", {"ask_id": created["ask_id"]})
    assert listed["asks"][0]["looks_done"] is True
    await agent.call("ask_cancel", {"ask_id": created["ask_id"]})
    listed = await agent.call("ask_list", {"ask_id": created["ask_id"], "state": "all"})
    assert listed["asks"][0]["state"] == "cancelled"
    assert listed["asks"][0]["looks_done"] is False
    assert listed["asks"][0]["looks_done_evidence"] is None

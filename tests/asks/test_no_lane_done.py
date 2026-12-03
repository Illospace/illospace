"""No-lane ask completion evidence, 7-day reminder, and agent cancel with evidence."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from illo.asks import actions, service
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


def click(row: dict, operation: str, **extra) -> dict:
    return {
        "action_id": f"ask:{row['id']}:{operation}",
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
    # Put PR #99 only in FakeGitHubClient to exercise fallback sync into lanes.
    ctx.github_client.pulls.append(
        {
            "repo": "acme/widget",
            "number": 99,
            "title": "Merge Acme rollout guard",
            "state": "closed",
            "merged": True,
            "merged_at": merged_pr_at,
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

    # Slack cards show evidence link, close time, and Done / Still open buttons.
    issue_post = slack_client.messages[row_issue["slack_ts"]]
    issue_text = " ".join(b.get("text", {}).get("text", "") for b in issue_post["blocks"])
    assert "https://github.com/acme/widget/issues/42" in issue_text
    assert "2026-11-10 14:30 UTC" in issue_text
    assert f"ask:{row_issue['id']}:done" in _block_action_ids(issue_post["blocks"])
    assert f"ask:{row_issue['id']}:still_open" in _block_action_ids(issue_post["blocks"])

    # Web ask page shows Looks done, evidence link, close time, and Done / Still open buttons.
    await login(ctx, browser.http, "ben")
    page = await browser.http.get(f"/web/a/{row_issue['id']}")
    assert page.status_code == 200
    assert "Looks done" in page.text
    assert "https://github.com/acme/widget/issues/42" in page.text
    assert 'name="action" value="done"' in page.text
    assert 'name="action" value="still_open"' in page.text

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
    t0 = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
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
    await service.tick(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    # A newer PRIVATE saved item by another person must NOT be visible to Ben or mark the ask.
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:502",
            title="Private draft citing saved:501",
            body="Follow-up to saved:501 — control done.",
            owner_person_id=ada["id"],
            visibility="private",
            source_at=t0 + timedelta(minutes=10),
        )
    await service.tick(ctx)
    assert (await read_ask(ctx, created["ask_id"]))["looks_done_at"] is None

    # A newer TEAM-VISIBLE saved item naming saved:501 marks the ask and links saved:503.
    async with ctx.pool.connection() as conn:
        await items.upsert(
            conn,
            source_ref="saved:503",
            title="Acme control verification complete",
            body="Source: saved:501. Verified all Acme controls as complete.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0 + timedelta(minutes=15),
        )
    await service.tick(ctx)
    row = await read_ask(ctx, created["ask_id"])
    assert row["state"] == "open"
    assert row["looks_done_at"] is not None
    assert row["looks_done_evidence"]["kind"] == "saved_item"
    assert row["looks_done_evidence"]["ref"] == "saved:503"
    assert row["looks_done_evidence"]["source_ref"] == "saved:501"

    updates = [c for c in slack_client.calls if c["method"] == "chat_update"]
    assert updates
    card_text = " ".join(b.get("text", {}).get("text", "") for b in updates[-1]["blocks"])
    assert "saved:503" in card_text
    assert f"ask:{row['id']}:done" in _block_action_ids(updates[-1]["blocks"])

    await login(ctx, browser.http, "ben")
    page = await browser.http.get(f"/web/a/{row['id']}")
    assert "saved:503" in page.text
    assert "Verified all Acme controls as complete." in page.text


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
    await service.tick(ctx)
    slack_client.calls.clear()
    await login(ctx, browser.http, "ben")
    page_resp = await browser.http.get(f"/web/a/{ask_web['ask_id']}")
    form = fields(page_resp)
    post_resp = await browser.http.post(
        f"/web/a/{ask_web['ask_id']}/answer",
        data={"csrf": form["csrf"], "seen": form["seen"], "action": "done"},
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
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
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
        await items.upsert(
            conn,
            source_ref="saved:602",
            title="First follow-up",
            body="References saved:601.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0 + timedelta(minutes=10),
        )

    ask_slack = await agent.call("ask_create", {**ASK_BASE, "source_ref": "saved:601"})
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

    # Subsequent ticks never re-mark with the dismissed key.
    await service.tick(ctx)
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
            source_at=t0 + timedelta(minutes=20),
        )
    await service.tick(ctx)
    marked_again = await read_ask(ctx, row["id"])
    assert marked_again["looks_done_evidence"]["key"] == "saved:603"

    await login(ctx, browser.http, "ben")
    form = fields(await browser.http.get(f"/web/a/{row['id']}"))
    resp = await browser.http.post(
        f"/web/a/{row['id']}/answer",
        data={"csrf": form["csrf"], "seen": form["seen"], "action": "still_open"},
    )
    assert resp.status_code == 303
    dismissed_again = await read_ask(ctx, row["id"])
    assert dismissed_again["looks_done_at"] is None
    assert set(dismissed_again["looks_done_dismissed"]) == {"saved:602", "saved:603"}

    await service.tick(ctx)
    assert (await read_ask(ctx, row["id"]))["looks_done_at"] is None


async def test_seven_day_age_reminder_is_one_shot_and_buttons_work(
    ctx, app, http, slack_client
):
    agent = await AgentClient.create(app, http, person="ada", label="Acme bot")
    ben = await member(ctx, "ben")
    ada = await member(ctx, "ada")

    # 1. Eligible ask: no lane, no due_at, no evidence, 8 days old.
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
    with_evidence = await agent.call("ask_create", {**ASK_BASE, "source_ref": "age-ev"})
    async with ctx.pool.connection() as conn:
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
        await asks.mark_looks_done(
            conn,
            with_evidence["ask_id"],
            {"key": "github:acme/widget#1", "kind": "github_issue", "ref": "acme/widget#1"},
        )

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

    # Each eligible ask got exactly one reminder with Done, Still open, Cancel buttons.
    for ask_id, op, expected_state in (
        (eligible_done["ask_id"], "done", "answered"),
        (eligible_still["ask_id"], "still_open", "open"),
        (eligible_cancel["ask_id"], "cancel", "cancelled"),
    ):
        row = await read_ask(ctx, ask_id)
        assert row["reminded_at"] is not None
        post = next(p for p in reminder_posts if p.get("thread_ts") == row["slack_ts"])
        assert _block_action_ids(post["blocks"]) == [
            f"ask:{ask_id}:done",
            f"ask:{ask_id}:still_open",
            f"ask:{ask_id}:cancel",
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
    t0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)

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
        await items.upsert(
            conn,
            source_ref="saved:421",
            title="Mentions saved:420 not 42",
            body="Follow-up to saved:420 and unrelated work.",
            owner_person_id=ada["id"],
            visibility="team",
            source_at=t0 + timedelta(minutes=10),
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

    await service.tick(ctx)

    for ask_id in created_ids:
        row = await read_ask(ctx, ask_id)
        assert row["state"] == "open"
        assert row["looks_done_at"] is None
        assert row["looks_done_evidence"] is None

    # Unconfigured repo never triggers a GitHub API fetch.
    assert not any(c.get("repo") == "other/repo" for c in ctx.github_client.calls)

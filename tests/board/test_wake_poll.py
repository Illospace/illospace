"""Pull-based board wakes: opaque leases, live rechecks, and live-gated wakeability."""

from datetime import UTC, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from illo.board import packet, wake
from illo.db import all_rows, one
from illo.ledger import digest_snapshot, tokens
from illo.workspace import BoardWakeConfig
from tests.board.test_wake import manual_wakes, outbox, wake_ctx  # noqa: F401

BUILD = "agent:build"
ENVELOPE = {"wake_id", "event", "target", "thread_id", "post_id", "kind", "at"}


def poll_agent(ctx, key="build"):
    agent = next(a for a in ctx.workspace.agents if a.key == key)
    agent.board_wake = BoardWakeConfig(type="poll")
    return agent


@pytest.fixture
def poll(wake_ctx, client):  # noqa: F811
    """Ada's build agent pulls board wakes; Ben's studio agent writes to it."""

    async def setup():
        poll_agent(wake_ctx)
        build_agent = await client("ada", agent="build")
        collector = await client("ada", agent="build", scope="wake")
        studio = await client("ben", agent="studio")
        return build_agent, collector, studio

    return setup


async def test_wake_token_only_reaches_wake_tools(wake_ctx, client):  # noqa: F811
    poll_agent(wake_ctx)
    collector = await client("ada", agent="build", scope="wake")
    listed = (await collector.rpc("tools/list")).json()["result"]["tools"]
    assert {t["name"] for t in listed} == {"board_wake_pull", "board_wake_ack"}
    for name, args in (
        ("board_read", {"thread_id": 1}),
        ("board_post", {"title": "Hi", "text": "Hi"}),
        ("board_inbox", {}),
        ("illo_submit", {"message": "Hi"}),
        ("ask_pull", {}),
        ("lane_search", {}),
    ):
        result = await collector.call(name, args, error=True)
        assert "scope" in result["error"]["message"]

    bound_agent = await client("ada", agent="build")
    agent_names = {t["name"] for t in (await bound_agent.rpc("tools/list")).json()["result"]["tools"]}
    assert {"board_wake_pull", "board_wake_ack", "board_read"} <= agent_names
    unbound = await client("ada")
    unbound_names = {t["name"] for t in (await unbound.rpc("tools/list")).json()["result"]["tools"]}
    assert not unbound_names & {"board_wake_pull", "board_wake_ack"}

    async with wake_ctx.pool.connection() as conn:
        ada = await one(conn, "SELECT id FROM people WHERE key='ada'")
        ben = await one(conn, "SELECT id FROM people WHERE key='ben'")
        for person, scope, key, message in (
            (ada, "wake", None, "needs an agent"),
            (ben, "wake", "build", "belong to the token's person"),
            # A collector stays unbound: a rollback must never widen a wake credential.
            (ada, "collector", "build", "agent or wake scope"),
        ):
            with pytest.raises(ValueError, match=message):
                await tokens.create(conn, person["id"], "Bad", scopes=[scope],
                                    agent_key=key, workspace=wake_ctx.workspace)
        # The database also refuses an unbound wake token.
        with pytest.raises(Exception, match="tokens_wake_agent"):
            await conn.execute("""
                INSERT INTO tokens (person_id,label,token_hash,scopes) VALUES (%s,'x','x',ARRAY['wake'])
            """, (ada["id"],))


async def test_pull_is_opaque_ack_is_separate_from_read_state_and_push_ignores_poll(
    wake_ctx, poll,  # noqa: F811
):
    _, collector, studio = await poll()
    post = await studio.call("board_post", {
        "title": "Private poll title", "text": "Private poll body", "mentions": [BUILD],
    })
    [row] = await outbox(wake_ctx)
    assert row["target_kind"] == "poll" and row["target_ref"] == BUILD

    # The push worker never claims poll rows.
    await wake.drain(wake_ctx)
    [row] = await outbox(wake_ctx)
    assert row["finished_at"] is None and row["attempts"] == 0

    pulled = await collector.call("board_wake_pull")
    [notice] = pulled["wakes"]
    assert set(notice) == ENVELOPE
    assert notice["event"] == "board.wake" and notice["target"] == BUILD
    assert notice["thread_id"] == post["thread_id"] and notice["post_id"] == post["post_id"]
    assert notice["kind"] == "message"
    assert datetime.fromisoformat(notice["at"]).tzinfo is not None
    assert "Private poll" not in str(pulled)

    # Leased rows are not handed out twice while the lease holds.
    assert await collector.call("board_wake_pull") == {"wakes": []}

    # An unacked lease becomes due again after it expires.
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()-interval '1 second'")
    again = await collector.call("board_wake_pull")
    assert [w["wake_id"] for w in again["wakes"]] == [notice["wake_id"]]

    assert await collector.call("board_wake_ack", {"wake_ids": [notice["wake_id"]]}) == {"acked": 1}
    assert await collector.call("board_wake_ack", {"wake_ids": [notice["wake_id"]]}) == {"acked": 0}
    [row] = await outbox(wake_ctx)
    assert row["finished_at"] and row["last_error"] is None and row["attempts"] == 2
    async with wake_ctx.pool.connection() as conn:
        assert await all_rows(conn, "SELECT * FROM board_mention_acks") == []
    assert await collector.call("board_wake_pull") == {"wakes": []}


async def test_pull_coalesces_each_thread_to_its_newest_post(wake_ctx, poll):  # noqa: F811
    _, collector, studio = await poll()
    first = await studio.call("board_post", {"title": "One", "text": "a", "mentions": [BUILD]})
    # A leased row is skipped by enqueue coalescing, so the next post gets its own row.
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()+interval '1 hour'")
    second = await studio.call("board_post", {
        "thread_id": first["thread_id"], "text": "b", "mentions": [BUILD],
    })
    other = await studio.call("board_post", {"title": "Two", "text": "c", "mentions": [BUILD]})
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=NULL")
    assert len([r for r in await outbox(wake_ctx) if r["finished_at"] is None]) == 3
    pulled = await collector.call("board_wake_pull")
    by_thread = {w["thread_id"]: w["post_id"] for w in pulled["wakes"]}
    assert by_thread == {first["thread_id"]: second["post_id"], other["thread_id"]: other["post_id"]}
    rows = await outbox(wake_ctx)
    open_rows = [r for r in rows if r["finished_at"] is None]
    assert len(open_rows) == 2
    assert all(r["lease_until"] for r in open_rows)
    assert {r["last_error"] for r in rows if r["finished_at"]} == {wake.SUPERSEDED}


async def test_pull_limit_leaves_other_threads_due(wake_ctx, poll):  # noqa: F811
    _, collector, studio = await poll()
    for title in ("One", "Two", "Three"):
        await studio.call("board_post", {"title": title, "text": "x", "mentions": [BUILD]})
    first = await collector.call("board_wake_pull", {"limit": 2})
    assert len(first["wakes"]) == 2
    rest = await collector.call("board_wake_pull")
    assert len(rest["wakes"]) == 1
    assert not {w["wake_id"] for w in first["wakes"]} & {w["wake_id"] for w in rest["wakes"]}


@pytest.mark.parametrize("change", ["closed", "private_task", "revoked", "stale", "read"])
async def test_pull_rechecks_live_state(wake_ctx, poll, task, change):  # noqa: F811
    build_agent, collector, studio = await poll()
    post = await studio.call("board_post", {"title": "Check", "text": "Hi", "mentions": [BUILD]})
    async with wake_ctx.pool.connection() as conn:
        if change == "closed":
            await studio.call("board_resolve", {"thread_id": post["thread_id"]})
        elif change == "private_task":
            private = await task(title="Ben private", owner=studio.person_id)
            await conn.execute("UPDATE board_threads SET task_id=%s WHERE id=%s",
                               (private, post["thread_id"]))
        elif change == "revoked":
            await conn.execute("UPDATE tokens SET revoked_at=now() WHERE id=%s", (build_agent.token_id,))
        elif change == "stale":
            await conn.execute("UPDATE board_posts SET at=now()-interval '25 hours' WHERE id=%s",
                               (post["post_id"],))
    if change == "read":
        await build_agent.call("board_ack", {"post_ids": [post["post_id"]]})
    assert await collector.call("board_wake_pull") == {"wakes": []}
    [row] = await outbox(wake_ctx)
    assert row["finished_at"] is not None
    expected = {"stale": wake.STALE_WAKE, "read": wake.ALREADY_ACKED}.get(change, wake.THREAD_UNAVAILABLE)
    assert row["last_error"] == expected


async def test_pull_delivers_live_headstart_and_drops_expired_one(wake_ctx, poll):  # noqa: F811
    build_agent, collector, studio = await poll()
    question = await studio.call("board_post", {"title": "Headstart", "kind": "question", "text": "Who?"})
    async with wake_ctx.pool.connection() as conn:
        episode = await one(conn, """
            INSERT INTO board_episodes (thread_id,reason,post_id,state,headstart_target,headstart_until)
            VALUES (%s,'question',%s,'headstart',%s,clock_timestamp()+interval '10 minutes') RETURNING id
        """, (question["thread_id"], question["post_id"], BUILD))
        hint = await one(conn, """
            INSERT INTO board_posts (thread_id,actor,kind,text,mentions,reply_to_post_id,provenance)
            VALUES (%s,'illo','message','Headstart',%s,%s,%s) RETURNING id
        """, (question["thread_id"], [BUILD], question["post_id"],
              Jsonb({"via": "coordinator", "purpose": "headstart", "episode_id": episode["id"]})))
        await conn.execute("""
            INSERT INTO board_mentions (thread_id,post_id,target,recipient_person_id)
            VALUES (%s,%s,%s,%s)
        """, (question["thread_id"], hint["id"], BUILD, build_agent.person_id))
        await conn.execute("""
            INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,payload)
            VALUES (%s,%s,'poll',%s,%s)
        """, (question["thread_id"], hint["id"], BUILD, Jsonb({"headstart": True})))
    [notice] = (await collector.call("board_wake_pull"))["wakes"]
    assert notice["post_id"] == hint["id"]

    async with wake_ctx.pool.connection() as conn:
        await conn.execute("""
            UPDATE board_episodes SET headstart_until=clock_timestamp()-interval '1 minute' WHERE id=%s
        """, (episode["id"],))
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()-interval '1 second'")
    assert await collector.call("board_wake_pull") == {"wakes": []}
    row = await one_row(wake_ctx, notice["wake_id"])
    assert row["finished_at"] and row["last_error"] == wake.THREAD_UNAVAILABLE


async def one_row(ctx, wake_id):
    async with ctx.pool.connection() as conn:
        return await one(conn, "SELECT * FROM board_wakes WHERE id=%s", (wake_id,))


async def test_owner_transfer_rejects_old_owner_credentials(wake_ctx, poll, client):  # noqa: F811
    _, collector, studio = await poll()
    await studio.call("board_post", {"title": "Transfer", "text": "Hi", "mentions": [BUILD]})
    build = next(a for a in wake_ctx.workspace.agents if a.key == "build")
    build.owner = "ben"
    for name, args in (("board_wake_pull", {}), ("board_wake_ack", {"wake_ids": [1]})):
        result = await collector.call(name, args, error=True)
        assert "different owner" in result["error"]["message"]
    # Ben's new credential does not inherit a mention addressed to Ada's agent.
    ben_collector = await client("ben", agent="build", scope="wake")
    await client("ben", agent="build")
    assert await ben_collector.call("board_wake_pull") == {"wakes": []}


async def test_cross_agent_and_cross_token_isolation(wake_ctx, poll, client):  # noqa: F811
    _, collector, studio = await poll()
    poll_agent(wake_ctx, "studio")
    second = await client("ada", agent="build", scope="wake")
    studio_collector = await client("ben", agent="studio", scope="wake")
    await studio.call("board_post", {"title": "Isolation", "text": "For build", "mentions": [BUILD]})

    assert await studio_collector.call("board_wake_pull") == {"wakes": []}
    [notice] = (await collector.call("board_wake_pull"))["wakes"]
    wake_id = notice["wake_id"]
    assert await studio_collector.call("board_wake_ack", {"wake_ids": [wake_id]}) == {"acked": 0}
    assert await second.call("board_wake_ack", {"wake_ids": [wake_id]}) == {"acked": 0}
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()-interval '1 second'")
    assert await collector.call("board_wake_ack", {"wake_ids": [wake_id]}) == {"acked": 0}
    [again] = (await second.call("board_wake_pull"))["wakes"]
    assert again["wake_id"] == wake_id
    assert await second.call("board_wake_ack", {"wake_ids": [wake_id]}) == {"acked": 1}


async def test_poll_agent_is_wakeable_only_while_pulling(wake_ctx, poll, client):  # noqa: F811
    _, collector, _ = await poll()
    async with wake_ctx.pool.connection() as conn:
        assert await packet.is_wakeable(conn, wake_ctx.workspace, BUILD) is False

    assert await collector.call("board_wake_pull") == {"wakes": []}
    async with wake_ctx.pool.connection() as conn:
        sensor = await one(conn, "SELECT * FROM sensors WHERE key='board_wake:build'")
        assert sensor and sensor["expected_every_s"] is None
        assert await packet.is_wakeable(conn, wake_ctx.workspace, BUILD) is True
        await conn.execute("""
            UPDATE sensors SET last_ok_at=clock_timestamp()-interval '120 seconds'
            WHERE key='board_wake:build'
        """)
        assert await packet.is_wakeable(conn, wake_ctx.workspace, BUILD) is False
        stale = await one(conn, "SELECT * FROM sensors WHERE key='board_wake:build'")
        # A laptop that goes offline is not a broken sensor.
        assert digest_snapshot.sensor_fault(stale, datetime.now(UTC) + timedelta(hours=2)) is None

    assert await collector.call("board_wake_pull") == {"wakes": []}
    build = next(a for a in wake_ctx.workspace.agents if a.key == "build")
    build.owner = "ben"
    async with wake_ctx.pool.connection() as conn:
        assert await packet.is_wakeable(conn, wake_ctx.workspace, BUILD) is False
    build.owner = "ada"

    wake_ctx.workspace.config.board.wake_poll = False
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("DELETE FROM sensors WHERE key='board_wake:build'")
    studio = await client("ben", agent="studio")
    await studio.call("board_post", {"title": "Disabled", "text": "No poll", "mentions": [BUILD]})
    assert await outbox(wake_ctx) == []
    assert await collector.call("board_wake_pull") == {"wakes": []}
    async with wake_ctx.pool.connection() as conn:
        assert await one(conn, "SELECT * FROM sensors WHERE key='board_wake:build'") is None
        assert await packet.is_wakeable(conn, wake_ctx.workspace, BUILD) is False


async def test_agent_token_pull_and_ack_return_exact_shapes(wake_ctx, poll):  # noqa: F811
    build_agent, _, studio = await poll()
    post = await studio.call("board_post", {"title": "Shape", "text": "Hi", "mentions": [BUILD]})
    pulled = await build_agent.call("board_wake_pull")
    # The dispatcher adds no unread summary to wake tool results.
    assert list(pulled) == ["wakes"] and len(pulled["wakes"]) == 1
    assert set(pulled["wakes"][0]) == ENVELOPE and pulled["wakes"][0]["post_id"] == post["post_id"]
    assert await build_agent.call("board_wake_ack", {"wake_ids": [pulled["wakes"][0]["wake_id"]]}) == {"acked": 1}


async def test_reading_one_mention_keeps_the_wake_for_an_older_unread_one(wake_ctx, poll):  # noqa: F811
    build_agent, collector, studio = await poll()
    first = await studio.call("board_post", {"title": "Two", "text": "a", "mentions": [BUILD]})
    second = await studio.call("board_post", {"thread_id": first["thread_id"], "text": "b", "mentions": [BUILD]})
    await build_agent.call("board_ack", {"post_ids": [second["post_id"]]})
    [notice] = (await collector.call("board_wake_pull"))["wakes"]
    assert notice["post_id"] == first["post_id"]


async def test_newest_deliverable_post_wins_and_each_wake_id_names_one_post(wake_ctx, poll):  # noqa: F811
    build_agent, collector, studio = await poll()
    posts = [await studio.call("board_post", {"title": "Many", "text": "1", "mentions": [BUILD]})]
    for text in ("2", "3"):
        posts.append(await studio.call("board_post", {
            "thread_id": posts[0]["thread_id"], "text": text, "mentions": [BUILD],
        }))
    [first] = (await collector.call("board_wake_pull"))["wakes"]
    assert first["post_id"] == posts[2]["post_id"]
    rows = await outbox(wake_ctx)
    assert len([r for r in rows if r["finished_at"] is None]) == 1

    # The newest post is read before the ack arrives; the retry names the next post with a new ID.
    await build_agent.call("board_ack", {"post_ids": [posts[2]["post_id"]]})
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()-interval '1 second'")
    [second] = (await collector.call("board_wake_pull"))["wakes"]
    assert second["post_id"] == posts[1]["post_id"] and second["wake_id"] != first["wake_id"]
    # A late ack for the first delivery cannot acknowledge the second one.
    assert await collector.call("board_wake_ack", {"wake_ids": [first["wake_id"]]}) == {"acked": 0}

    # The oldest post's fallback survives both pulls.
    await build_agent.call("board_ack", {"post_ids": [posts[1]["post_id"]]})
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE board_wakes SET lease_until=clock_timestamp()-interval '1 second'")
    [third] = (await collector.call("board_wake_pull"))["wakes"]
    assert third["post_id"] == posts[0]["post_id"]
    assert await collector.call("board_wake_ack", {"wake_ids": [third["wake_id"]]}) == {"acked": 1}
    assert await collector.call("board_wake_pull") == {"wakes": []}


async def test_pull_serves_the_oldest_waiting_threads_first(wake_ctx, poll, monkeypatch):  # noqa: F811
    _, collector, studio = await poll()
    posts = [await studio.call("board_post", {"title": t, "text": "x", "mentions": [BUILD]})
             for t in ("Old", "Mid", "New")]
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("""
            UPDATE board_wakes SET due_at=clock_timestamp()-interval '1 hour' WHERE post_id=%s
        """, (posts[0]["post_id"],))
    monkeypatch.setattr(wake, "POLL_THREADS", 2)
    [notice] = (await collector.call("board_wake_pull", {"limit": 1}))["wakes"]
    assert notice["thread_id"] == posts[0]["thread_id"]


async def test_owner_mention_read_by_the_agent_does_not_wake_it(wake_ctx, poll, task):  # noqa: F811
    build_agent, collector, studio = await poll()
    task_id = await task()
    async with wake_ctx.pool.connection() as conn:
        await conn.execute("UPDATE tasks SET holder=%s WHERE id=%s", (BUILD, task_id))
    post = await studio.call("board_post", {
        "task_id": task_id, "kind": "handoff", "text": "For Ada", "mentions": ["person:ada"],
    })
    assert [r["target_kind"] for r in await outbox(wake_ctx)] == ["poll"]
    assert (await build_agent.call("board_ack", {"post_ids": [post["post_id"]]}))["acked"] == 1
    assert await collector.call("board_wake_pull") == {"wakes": []}
    [row] = await outbox(wake_ctx)
    assert row["last_error"] == wake.ALREADY_ACKED


async def test_coordinator_presence_for_a_poll_agent_needs_the_heartbeat(wake_ctx, poll):  # noqa: F811
    from illo.board import acl

    _, collector, studio = await poll()
    question = await studio.call("board_post", {"title": "Q", "kind": "question", "text": "Who?"})

    async def build_row():
        async with wake_ctx.pool.connection() as conn:
            thread = await acl.thread_access(conn, question["thread_id"])
            author = await one(conn, "SELECT * FROM board_posts WHERE id=%s", (question["post_id"],))
            ada = await one(conn, "SELECT * FROM people WHERE key='ada'")
            await conn.execute("UPDATE tokens SET last_used_at=clock_timestamp() WHERE person_id=%s",
                               (ada["id"],))
            now = (await one(conn, "SELECT clock_timestamp() AS now"))["now"]
            live = await packet.live_poll_agents(conn, wake_ctx.workspace, now=now)
            rows = await packet._agents(conn, wake_ctx.workspace, thread, ada, author, now, set(),
                                        poll_live=live)
            return next(r for r in rows if r["target"] == BUILD)

    # A recently used token alone does not make a poll agent present.
    assert (await build_row())["online"] is False
    assert await collector.call("board_wake_pull") == {"wakes": []}
    row = await build_row()
    assert row["online"] is True and row["wakeable"] is True

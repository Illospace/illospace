"""End-to-end tests for team media library, gallery blocks, board previews, and Illo board_show."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from illo.db import all_rows, one
from illo.ledger import people, runs, tasks
from illo.tasks import pages
from illo.workspace import TaskList
from tests.asks.test_request_pages import login
from tests.tasks.test_media import PNG, VIDEO, VIDEO_TYPE, uploaded


async def _run_token(app, *, principal, profile, person_key=None, tainted=False):
    async with app.state.ctx.pool.connection() as conn:
        person = await people.get(conn, person_key) if person_key else None
        run = await runs.create(
            conn,
            principal=principal,
            person_id=person["id"] if person else None,
            profile=profile,
            tainted=tainted,
            provider="fake",
            tool_limit=20,
            model="fake",
        )
        return await runs.mint_token(conn, run["id"], 120), run["id"]


async def _brain_call(rpc, token, name, arguments):
    resp = await rpc(token, "tools/call", {"name": name, "arguments": arguments})
    return json.loads(resp.json()["result"]["content"][0]["text"])


async def _upload_with_meta(client, data=PNG, media_type="image/png", **extra):
    created = await client.call(
        "media_upload",
        {
            "media_type": media_type,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            **extra,
        },
    )
    response = await client.http.put(
        created["upload_url"],
        content=data,
        headers={"Content-Type": media_type},
    )
    assert response.status_code == 200, response.text
    return {"upload": created["upload_id"]}, created


async def test_team_media_library_retention_metadata_and_acl(coordinator_ctx, client, http):
    ctx = coordinator_ctx
    ctx.workspace = ctx.workspace.model_copy(deep=True)
    ctx.workspace.lists += [TaskList(key="private", name="Private", owner="ada")]
    writer = await client("ada")

    # Create a private task for Ada and a team task.
    async with ctx.pool.connection() as conn:
        ada_viewer = tasks.Viewer("ada", "person:ada", human=True)
        team_list = ctx.workspace.lists[0].key
        team_task = await tasks.create(conn, workspace=ctx.workspace, viewer=ada_viewer, title="Checkout flow", list_key=team_list)
        private_task = await tasks.create(
            conn, workspace=ctx.workspace, viewer=ada_viewer, title="Private notes", list_key="private"
        )

    bad = await writer.call(
        "media_upload",
        {
            "media_type": "image/png",
            "size": len(PNG),
            "sha256": hashlib.sha256(PNG).hexdigest(),
            "visibility": "team",
            "task_id": private_task["id"],
        },
        error=True,
    )
    assert "private task" in bad["error"]["message"].lower()

    # Unsafe source_url is refused.
    bad_url = await writer.call(
        "media_upload",
        {
            "media_type": "image/png",
            "size": len(PNG),
            "sha256": hashlib.sha256(PNG).hexdigest(),
            "source_url": "javascript:alert(1)",
        },
        error=True,
    )
    assert bad_url["error"]

    # Valid team upload with metadata gets extended retention and is viewable by teammate Ben.
    team_ref, meta = await _upload_with_meta(
        writer,
        visibility="team",
        title="Checkout mobile view",
        caption="After spacing fix",
        tags=["mobile", "checkout"],
        task_id=team_task["id"],
        source_url="https://github.com/acme/app/pull/42",
    )
    assert meta["visibility"] == "team"

    # Private unreferenced upload of Ada is NOT viewable by Ben.
    private_ref, _ = await _upload_with_meta(writer, title="Ada private scratch")

    async with ctx.pool.connection() as conn:
        row = await one(
            conn,
            "SELECT visibility, title, caption, tags, task_id, source_url, expires_at FROM media_uploads WHERE public_id=%s",
            (team_ref["upload"],),
        )
        assert row["visibility"] == "team"
        assert row["title"] == "Checkout mobile view"
        assert row["tags"] == ["mobile", "checkout"]
        assert row["task_id"] == team_task["id"]
        assert row["expires_at"] > datetime.now(UTC) + timedelta(days=1)

    await login(ctx, http, "ben")
    assert (await http.get(f"/web/media/{team_ref['upload']}")).content == PNG
    assert (await http.get(f"/web/media/{private_ref['upload']}")).status_code == 404


async def test_gallery_block_layouts_ranges_and_board_card_preview(coordinator_ctx, client, http):
    ctx = coordinator_ctx
    writer = await client("ada")
    reader = await client("ben")

    img1 = await uploaded(writer)
    img2 = await uploaded(writer)
    vid = await uploaded(writer, VIDEO, VIDEO_TYPE)
    poster = await uploaded(writer)

    gallery_blocks = [
        {
            "kind": "gallery",
            "title": "Feature walkthrough",
            "layout": "hero",
            "items": [
                {"kind": "video", "media": vid, "poster": poster, "label": "Demo", "description": "End-to-end clip"},
                {"kind": "image", "media": img1, "label": "Desktop", "caption": "Wide layout"},
                {"kind": "image", "media": img2, "label": "Mobile", "caption": "Narrow layout"},
            ],
        },
        {
            "kind": "gallery",
            "title": "Before vs After",
            "layout": "compare",
            "items": [
                {"kind": "image", "media": img1, "label": "Before"},
                {"kind": "image", "media": img2, "label": "After"},
            ],
        },
    ]

    posted = await writer.call(
        "board_post",
        {"title": "Visual rollout check", "text": "Here are the captures.", "blocks": gallery_blocks},
    )
    thread_id = posted["thread_id"]
    post_id = posted["post_id"]

    # board_read returns gallery structure and thread media_count.
    read = await reader.call("board_read", {"thread_id": thread_id})
    assert read["thread"]["media_count"] == 5
    first_block = read["posts"][0]["blocks"][0]
    assert first_block["kind"] == "gallery"
    assert first_block["layout"] == "hero"
    assert [i["kind"] for i in first_block["items"]] == ["video", "image", "image"]
    assert first_block["items"][0]["media_id"] == vid["upload"]
    assert first_block["items"][0]["poster"] is True
    assert first_block["items"][1]["media_id"] == img1["upload"]

    # Thread HTML renders gallery classes, labels, lightbox hooks, and strict CSP.
    await login(ctx, http, "ben")
    prefix = f"/web/board/t/{thread_id}"
    page = await http.get(prefix)
    assert page.status_code == 200
    assert "media-src 'self'" in page.headers["Content-Security-Policy"]
    assert "script-src 'self'" in page.headers["Content-Security-Policy"]
    assert 'class="block gallery gallery-hero"' in page.text
    assert 'class="block gallery gallery-compare"' in page.text
    assert '<span class="g-label">Demo</span>' in page.text
    assert '<span class="g-label">Desktop</span>' in page.text
    assert f'data-lightbox-src="{prefix}/file/{post_id}/0?item=1"' in page.text
    assert f'poster="{prefix}/file/{post_id}/0?item=0&amp;part=poster"' in page.text

    # Each ?item=N serves its exact bytes and supports Range requests on gallery videos.
    assert (await http.get(f"{prefix}/file/{post_id}/0?item=0")).content == VIDEO
    assert (await http.get(f"{prefix}/file/{post_id}/0?item=0&part=poster")).content == PNG
    assert (await http.get(f"{prefix}/file/{post_id}/0?item=1")).content == PNG
    assert (await http.get(f"{prefix}/file/{post_id}/0?item=2")).content == PNG
    ranged = await http.get(f"{prefix}/file/{post_id}/0?item=0", headers={"Range": "bytes=0-3"})
    assert ranged.status_code == 206 and ranged.content == VIDEO[:4]

    # Board overview card renders visual thumbnail strip (.card-media) and media count.
    board_page = await http.get("/web/board")
    assert board_page.status_code == 200
    assert 'class="card-media"' in board_page.text
    assert "5 media" in board_page.text
    assert "+1</span>" in board_page.text


async def test_brain_media_list_board_read_and_board_show_end_to_end(app, rpc, client, http):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    ctx.workspace.config.board.enabled = True
    writer = await client("ada")

    # 1. Agent uploads a team library video + poster, and posts a team thread screenshot.
    team_vid, _ = await _upload_with_meta(
        writer,
        VIDEO,
        VIDEO_TYPE,
        visibility="team",
        title="Checkout walkthrough video",
        caption="Full purchase flow",
        tags=["checkout", "walkthrough"],
    )
    team_poster, _ = await _upload_with_meta(
        writer,
        PNG,
        "image/png",
        visibility="team",
        title="Checkout poster frame",
        tags=["checkout"],
    )
    thread_shot, _ = await _upload_with_meta(writer, PNG, "image/png", title="Mobile checkout shot")
    agent_post = await writer.call(
        "board_post",
        {
            "title": "Checkout captures",
            "text": "Uploaded mobile shot.",
            "blocks": [{"kind": "image", "image": thread_shot, "caption": "Mobile cart"}],
        },
    )

    # 2. Illo in person_dm discovers media via media_list and board_read.
    ada_token, _ = await _run_token(app, principal="person:ada", profile="person_dm", person_key="ada")
    listed = await _brain_call(rpc, ada_token, "media_list", {"query": "checkout"})
    assert listed["decision"] == "allow", listed
    media_items = listed["result"]["media"]
    found_ids = {m["media_id"] for m in media_items}
    assert team_vid["upload"] in found_ids
    assert team_poster["upload"] in found_ids
    assert thread_shot["upload"] in found_ids

    read_threads = await _brain_call(rpc, ada_token, "board_read", {"query": "Checkout"})
    assert read_threads["decision"] == "allow", read_threads
    threads_payload = read_threads["result"]["threads"]
    assert any(t["id"] == agent_post["thread_id"] and t["media_count"] == 1 for t in threads_payload)

    # 3. Illo composes a showcase on the board with hero layout and mentions Ada.
    show_resp = await _brain_call(
        rpc,
        ada_token,
        "board_show",
        {
            "title": "Checkout feature showcase",
            "text": "Here is the checkout video alongside the mobile screenshot.",
            "mentions": ["person:ada"],
            "blocks": [
                {
                    "kind": "gallery",
                    "title": "Checkout walkthrough",
                    "layout": "hero",
                    "items": [
                        {
                            "kind": "video",
                            "media": team_vid,
                            "poster": team_poster,
                            "label": "Demo",
                            "description": "Full purchase flow",
                        },
                        {
                            "kind": "image",
                            "media": thread_shot,
                            "label": "Mobile",
                            "caption": "Mobile cart",
                        },
                    ],
                }
            ],
        },
    )
    assert show_resp["decision"] == "allow", show_resp
    shown = show_resp["result"]
    assert shown["visibility"] == "team"
    assert shown["media_count"] == 2
    assert shown["url"].endswith(f"/web/board/t/{shown['thread_id']}")
    assert shown["board_url"].endswith(f"/web/board#b{shown['thread_id']}")

    # Showcase post did NOT consume agent turn budget.
    async with ctx.pool.connection() as conn:
        trow = await one(conn, "SELECT consecutive_agent_posts FROM board_threads WHERE id=%s", (shown["thread_id"],))
        assert trow["consecutive_agent_posts"] == 0

    # Thread page renders showcase styling + gallery; board page surfaces it in Needs you.
    await login(ctx, http, "ada")
    thread_html = (await http.get(f"/web/board/t/{shown['thread_id']}")).text
    assert 'class="post message showcase illo"' in thread_html
    assert '<span class="kind showcase">Showcase</span>' in thread_html
    assert 'class="block gallery gallery-hero"' in thread_html

    board_html = (await http.get("/web/board")).text
    assert f'id="b{shown["thread_id"]}"' in board_html
    assert "Illo shared this for you." in board_html


async def test_brain_media_and_board_show_enforce_strict_privacy_isolation(app, rpc, client):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    ctx.workspace.config.board.enabled = True
    ada_agent = await client("ada")

    # 1. Ada uploads an UNREFERENCED private screenshot and a REFERENCED private board screenshot.
    unreferenced_private, _ = await _upload_with_meta(ada_agent, PNG, "image/png", title="Unreferenced secret")
    referenced_private, _ = await _upload_with_meta(ada_agent, PNG, "image/png", title="Private thread secret")
    private_post = await ada_agent.call(
        "board_post",
        {
            "title": "Ada private review",
            "visibility": "private",
            "text": "Private capture.",
            "blocks": [{"kind": "image", "image": referenced_private, "caption": "Private shot"}],
        },
    )

    # 2. Team channel run cannot see private thread or private media.
    team_token, _ = await _run_token(app, principal="team", profile="team_channel")
    team_media = await _brain_call(rpc, team_token, "media_list", {})
    assert team_media["decision"] == "allow", team_media
    team_ids = {m["media_id"] for m in team_media["result"]["media"]}
    assert unreferenced_private["upload"] not in team_ids
    assert referenced_private["upload"] not in team_ids

    team_board = await _brain_call(rpc, team_token, "board_read", {"thread_id": private_post["thread_id"]})
    assert team_board["decision"] == "deny"

    # Team channel cannot bind private media into a team showcase.
    leak_team = await _brain_call(
        rpc,
        team_token,
        "board_show",
        {
            "title": "Attempted leak",
            "text": "Trying to show private media",
            "blocks": [{"kind": "image", "image": referenced_private}],
        },
    )
    assert leak_team["decision"] == "deny"

    # 3. Ben in DM cannot see or bind Ada's private media.
    ben_token, _ = await _run_token(app, principal="person:ben", profile="person_dm", person_key="ben")
    ben_media = await _brain_call(rpc, ben_token, "media_list", {})
    assert ben_media["decision"] == "allow", ben_media
    ben_ids = {m["media_id"] for m in ben_media["result"]["media"]}
    assert unreferenced_private["upload"] not in ben_ids
    assert referenced_private["upload"] not in ben_ids

    # 4. Ada in DM sees referenced_private (NOT unreferenced_private).
    ada_token, _ = await _run_token(app, principal="person:ada", profile="person_dm", person_key="ada")
    ada_media = await _brain_call(rpc, ada_token, "media_list", {})
    assert ada_media["decision"] == "allow", ada_media
    ada_ids = {m["media_id"] for m in ada_media["result"]["media"]}
    assert referenced_private["upload"] in ada_ids
    assert unreferenced_private["upload"] not in ada_ids

    # Ada's DM run read private data -> team board_show is denied!
    blocked_team = await _brain_call(
        rpc,
        ada_token,
        "board_show",
        {
            "title": "Team showcase after private read",
            "text": "Should be blocked",
            "visibility": "team",
            "blocks": [{"kind": "image", "image": referenced_private}],
        },
    )
    assert blocked_team["decision"] == "deny"

    # Ada's DM CAN create a private showcase with her referenced_private media.
    private_show = await _brain_call(
        rpc,
        ada_token,
        "board_show",
        {
            "title": "Ada private showcase",
            "text": "Private layout",
            "visibility": "private",
            "blocks": [{"kind": "gallery", "layout": "stack", "items": [{"kind": "image", "media": referenced_private}]}],
        },
    )
    assert private_show["decision"] == "allow", private_show

    # Even in a private showcase, unreferenced private upload is NEVER bindable by brain.
    blocked_unref = await _brain_call(
        rpc,
        ada_token,
        "board_show",
        {
            "title": "Unreferenced test",
            "text": "Should fail",
            "visibility": "private",
            "blocks": [{"kind": "image", "image": unreferenced_private}],
        },
    )
    assert blocked_unref["decision"] == "deny"

    # Outside URL image is rejected on board_show (no SSRF from brain).
    blocked_url = await _brain_call(
        rpc,
        team_token,
        "board_show",
        {
            "title": "URL test",
            "text": "Should fail",
            "blocks": [{"kind": "image", "image": {"url": "https://example.com/pic.png"}}],
        },
    )
    assert blocked_url["decision"] == "deny"


async def test_page_write_can_embed_team_media_upload(app, client):
    ctx = app.state.ctx
    ctx.workspace.config.pages.enabled = True
    writer = await client("ada")
    team_img, _ = await _upload_with_meta(writer, PNG, "image/png", visibility="team", title="Architecture diagram")

    async with ctx.pool.connection() as conn:
        viewer = tasks.Viewer("ada", "person:ada", human=True)
        team_list = ctx.workspace.lists[0].key
        task = await tasks.create(conn, workspace=ctx.workspace, viewer=viewer, title="Design review", list_key=team_list)
        result = await pages.write(
            conn,
            ctx,
            viewer,
            {
                "task": task["id"],
                "blocks": [
                    {
                        "kind": "gallery",
                        "title": "Diagrams",
                        "layout": "stack",
                        "items": [{"kind": "image", "media": team_img, "label": "Overview"}],
                    }
                ],
            },
        )
        assert result["task"] == task["id"]
        rows = await all_rows(conn, "SELECT position, item_index FROM page_files WHERE task_id=%s", (task["id"],))
        assert rows == [{"position": 0, "item_index": 0}]

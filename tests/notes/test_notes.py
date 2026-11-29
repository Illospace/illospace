"""Only the saver or an owner can keep or remove a pending note card in its DM."""

import asyncio
import json
import subprocess

import pytest
import yaml

from illo import notes
from illo.cli import execute, parser
from illo.config import Config
from illo.db import one
from illo.ledger import items, people
from illo.notes import gitstore
from illo.workspace import WorkspaceError, load_workspace
from tests.tool_results import read_result


async def click(ctx, row, choice, person="ada", **changes):
    async with ctx.pool.connection() as conn:
        owner = await people.get(conn, person)
    await ctx.slack_actions.dispatch(
        ctx,
        owner,
        {
            "action_id": f"memory:{row['id']}:{choice}",
            "channel": row["slack_channel"],
            "message_ts": row["slack_ts"],
            **changes,
        },
    )


async def test_pending_note_card_keep_indexes_file(note_ctx, proposal, slack_client, rpc, rpc_token):
    row = proposal
    assert row["state"] == "pending"
    assert not list(note_ctx.workspace.root.glob("notes/*launch*"))
    card = next(c for c in slack_client.calls if c["method"] == "chat_postMessage")
    assert card["text"] == "I noted: Acme ships on Tuesday."
    buttons = card["blocks"][1]["elements"]
    assert [b["text"]["text"] for b in buttons] == ["Keep", "Remove"]
    await click(note_ctx, row, "keep")
    path = note_ctx.workspace.root / "notes" / row["target"]
    text = path.read_text()
    front = yaml.safe_load(text.split("---")[1])
    assert front["visibility"] == "team" and front["author"] == "ada"
    assert front["about"] == "Launch" and front["created"]
    assert "Acme ships on Tuesday." in text
    async with note_ctx.pool.connection() as conn:
        item = await items.get(conn, "note:" + path.name)
        assert item["kind"] == "note" and item["body"] == "Acme ships on Tuesday."
        assert (await one(conn, "SELECT state FROM memory_changes WHERE id=%s", (row["id"],)))[
            "state"
        ] == "saved"
    _, token = rpc_token
    response = await rpc(
        token, "tools/call", {"name": "notes_search", "arguments": {"query": "Tuesday"}}
    )
    assert "Acme ships on Tuesday." in read_result(response.json()["result"])["result"]
    await click(note_ctx, row, "keep")
    assert len(list(note_ctx.workspace.root.glob("notes/*launch*"))) == 1


async def test_remove_and_wrong_owner_or_channel(note_ctx, proposal):
    await click(note_ctx, proposal, "keep", person="ben")
    await click(note_ctx, proposal, "discard", channel="C_ACME_TEAM")
    await click(note_ctx, proposal, "keep", message_ts="wrong")
    assert not list(note_ctx.workspace.root.glob("notes/*launch*"))
    async with note_ctx.pool.connection() as conn:
        assert (await one(conn, "SELECT state FROM memory_changes WHERE id=%s", (proposal["id"],)))[
            "state"
        ] == "pending"
    await click(note_ctx, proposal, "discard")
    async with note_ctx.pool.connection() as conn:
        assert (await one(conn, "SELECT state FROM memory_changes WHERE id=%s", (proposal["id"],)))[
            "state"
        ] == "forgotten"
    assert not list(note_ctx.workspace.root.glob("notes/*launch*"))


async def test_sync_folder_changes_and_deletions(note_ctx):
    folder = note_ctx.workspace.root / "notes"
    path = folder / "decision.md"
    path.write_text(
        "---\ntitle: A decision\nabout: Release\nauthor: ada\ncreated: 2026-01-01\nvisibility: team\n---\n\nKeep the release small.\n"
    )
    await notes.sync(note_ctx)
    async with note_ctx.pool.connection() as conn:
        assert (await items.get(conn, "note:decision.md"))["body"] == "Keep the release small."
    path.write_text(path.read_text().replace("small", "simple"))
    await note_ctx.reload()
    await notes.sync(note_ctx)
    async with note_ctx.pool.connection() as conn:
        assert (await items.get(conn, "note:decision.md"))["body"] == "Keep the release simple."
    path.unlink()
    await notes.sync(note_ctx)
    async with note_ctx.pool.connection() as conn:
        assert await items.get(conn, "note:decision.md") is None


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


async def test_git_store_local_remote_and_other_staged_file(note_ctx, proposal, tmp_path):
    root = note_ctx.workspace.root
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", str(remote))
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Acme")
    git(root, "config", "user.email", "acme@example.invalid")
    git(root, "add", ".")
    git(root, "commit", "-m", "Initial workspace")
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-u", "origin", "main")
    (root / "unrelated.txt").write_text("Do not commit this.")
    git(root, "add", "unrelated.txt")
    note_ctx.workspace.config.workspace.git_push = True
    await click(note_ctx, proposal, "keep")
    assert git(root, "log", "-1", "--format=%s") == "memory: note Launch decision"
    assert git(root, "diff", "--cached", "--name-only") == "unrelated.txt"
    assert git(remote, "rev-parse", "refs/heads/main") == git(root, "rev-parse", "HEAD")
    assert git(root, "show", "--format=", "--name-only", "HEAD") == f"notes/{proposal['target']}"


async def test_failed_push_leaves_note_and_sensor(note_ctx, proposal, tmp_path):
    root = note_ctx.workspace.root
    git(root, "init", "-b", "main")
    git(root, "remote", "add", "origin", str(tmp_path / "absent.git"))
    note_ctx.workspace.config.workspace.git_push = True
    await click(note_ctx, proposal, "keep")
    assert list(root.glob("notes/*launch*"))
    async with note_ctx.pool.connection() as conn:
        row = await one(conn, "SELECT * FROM sensors WHERE key='workspace'")
        assert row["last_error_at"]
        assert "failed" in row["detail"]
        assert (await one(conn, "SELECT state FROM memory_changes WHERE id=%s", (proposal["id"],)))[
            "state"
        ] == "saved"


async def test_no_git_push_by_default(note_ctx, monkeypatch, tmp_path):
    async def forbidden(*args):
        pytest.fail("Git must not run")

    monkeypatch.setattr(gitstore, "_git", forbidden)
    async with note_ctx.pool.connection() as conn:
        assert await gitstore.store(note_ctx, conn, tmp_path / "note.md", "A title")


async def test_notes_reject_private_front_matter_and_symlinks(note_ctx, tmp_path):
    root = note_ctx.workspace.root
    path = root / "notes" / "private.md"
    path.write_text("---\ntitle: Private\nvisibility: private\n---\nDo not share.")
    with pytest.raises(WorkspaceError, match="visibility"):
        load_workspace(root)
    path.unlink()
    outside = tmp_path / "outside.md"
    outside.write_text("Outside the workspace")
    path.symlink_to(outside)
    with pytest.raises(WorkspaceError, match="regular file"):
        load_workspace(root)


async def test_cli_import_dry_run_counts(pool, note_ctx, tmp_path, capsys):
    path = tmp_path / "old.jsonl"
    path.write_text(json.dumps({"source_ref": "old:one", "title": "Old fact"}))
    config = Config(database_url=pool.conninfo, workspace_dir=note_ctx.workspace.root)
    assert (
        await execute(parser().parse_args(["import-archive", str(path), "--dry-run"]), config) == 0
    )
    assert "Dry run. Loaded: 1" in capsys.readouterr().out
    async with pool.connection() as conn:
        assert await items.get(conn, "old:one") is None
    assert await execute(parser().parse_args(["import-archive", str(path)]), config) == 0
    assert "Loaded: 1" in capsys.readouterr().out
    async with pool.connection() as conn:
        assert await items.get(conn, "old:one")


async def test_concurrent_keep_writes_once(note_ctx, proposal):
    await asyncio.gather(click(note_ctx, proposal, "keep"), click(note_ctx, proposal, "keep"))
    assert len(list(note_ctx.workspace.root.glob("notes/*launch*"))) == 1


async def test_failed_card_keeps_pending_change(note_ctx, rpc, rpc_token, monkeypatch):
    async def failed(*args, **kwargs):
        raise RuntimeError("Do not print service details")

    monkeypatch.setattr(note_ctx.slack_client, "chat_postMessage", failed)
    run, token = rpc_token
    async with note_ctx.pool.connection() as conn:
        await conn.execute("UPDATE runs SET personal_read=true WHERE id=%s", (run["id"],))
    response = await rpc(
        token,
        "tools/call",
        {
            "name": "note_save",
            "arguments": {"title": "A new note", "text": "Keep this pending.", "about": "A test"},
        },
    )
    result = read_result(response.json()["result"])
    assert result["decision"] == "draft" and not result["result"]["card_sent"]
    async with note_ctx.pool.connection() as conn:
        assert await one(conn, "SELECT id FROM memory_changes WHERE state='pending'")
        assert (await one(conn, "SELECT * FROM sensors WHERE key='memory'"))["last_error_at"]

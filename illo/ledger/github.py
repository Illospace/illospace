"""Keep GitHub run evidence in the ledger."""

import re
from datetime import UTC, datetime

from psycopg.types.json import Jsonb

from illo.db import Connection, one
from illo.ledger import lanes, people


async def lock_repository(conn: Connection, repo: str) -> None:
    """Serialize creation and polling for one repository across processes."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"github:{repo}",))


def completion_fields(item: dict) -> dict:
    """Compute canonical GitHub completion metadata stored inside the github link entry."""
    pr_info = item.get("pull_request")
    is_pr = pr_info is not None or "merged" in item or "merged_at" in item
    is_closed = item.get("state") == "closed"
    closed_reason = item.get("state_reason") if is_closed and not is_pr else None
    merged = bool(
        is_pr
        and is_closed
        and (
            item.get("merged")
            or item.get("merged_at")
            or (isinstance(pr_info, dict) and pr_info.get("merged_at"))
        )
    )
    return {
        "item_type": "pull" if is_pr else "issue",
        "closed_reason": closed_reason,
        "merged": merged,
    }


def _snapshot_matches_lane(lane: dict, item: dict, label_map: dict[str, str]) -> bool:
    """Backfill only when the fetched item has the same state and close time as the lane."""
    if item_state(item, label_map) != lane.get("state"):
        return False
    raw = item.get("closed_at") or item.get("merged_at")
    if not raw and isinstance(item.get("pull_request"), dict):
        raw = item["pull_request"].get("merged_at")
    fetched = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else None
    return fetched == lane.get("closed_at")


async def backfill_or_sync_item(
    conn: Connection, repo: str, item: dict, label_map: dict[str, str]
) -> dict:
    """Create a missing GitHub lane, or backfill only completion fields on a legacy lane.

    Caller must hold `lock_repository(conn, repo.lower())`. Never overwrites an existing
    lane's state, closed_at, title, summary, or other links.
    """
    ext_lower = f"{repo.lower()}#{item['number']}"
    existing = await one(
        conn,
        "SELECT * FROM lanes WHERE source='github' AND lower(external_id)=%s FOR UPDATE",
        (ext_lower,),
    )
    if existing is None:
        return await sync_item(conn, repo, item, label_map)

    existing_links = list(existing.get("links") or [])
    gh_index = next(
        (
            idx
            for idx, entry in enumerate(existing_links)
            if isinstance(entry, dict) and entry.get("kind") == "github"
        ),
        None,
    )
    if gh_index is not None and existing_links[gh_index].get("item_type"):
        return existing
    if not _snapshot_matches_lane(existing, item, label_map):
        # The lane and the fetched item disagree (a newer or older change). The poller owns
        # the lane, so leave it unchanged until it syncs the item.
        return existing

    completion = completion_fields(item)
    if gh_index is not None:
        updated_links = list(existing_links)
        updated_links[gh_index] = {**existing_links[gh_index], **completion}
    else:
        default_kind = "pull" if completion["item_type"] == "pull" else "issues"
        updated_links = [
            *existing_links,
            {
                "url": item.get(
                    "html_url", f"https://github.com/{repo}/{default_kind}/{item['number']}"
                ),
                "kind": "github",
                **completion,
            },
        ]
    await conn.execute(
        "UPDATE lanes SET links=%s WHERE id=%s",
        (Jsonb(updated_links), existing["id"]),
    )
    return await one(conn, "SELECT * FROM lanes WHERE id=%s", (existing["id"],))


async def sync_item(conn: Connection, repo: str, item: dict, label_map: dict[str, str]) -> dict:
    external_id = f"{repo}#{item['number']}"
    old = await one(
        conn,
        "SELECT * FROM lanes WHERE source='github' AND external_id=%s FOR UPDATE",
        (external_id,),
    )
    owner = None
    for candidate in [*item.get("assignees", []), item.get("user", {})]:
        if isinstance(candidate, dict) and candidate.get("login"):
            owner = await people.by_github_login(conn, candidate["login"])
            if owner:
                break
    state = item_state(item, label_map)
    comments = item.get("comments_data", [])
    last_line = ""
    if comments:
        lines = (comments[-1].get("body") or "").strip().splitlines()
        last_line = lines[-1] if lines else ""
    summary = "\n".join((item.get("body") or "").splitlines()[:4])
    if last_line:
        summary += "\n" + last_line
    author_login = (item.get("user") or {}).get("login") if isinstance(item.get("user"), dict) else None
    completion = completion_fields(item)
    is_pr = completion["item_type"] == "pull"
    default_kind = "pull" if is_pr else "issues"
    links = [
        {
            "url": item.get("html_url", f"https://github.com/{repo}/{default_kind}/{item['number']}"),
            "kind": "github",
            **completion,
            **({"author_login": author_login} if author_login else {}),
        }
    ]
    if is_pr:
        patterns = {
            "closes": r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b",
            "refs": r"\b(?:refs?|related to)\s+#(\d+)\b",
        }
        for kind, pattern in patterns.items():
            for number in dict.fromkeys(re.findall(pattern, item.get("body") or "", re.I)):
                linked = await one(conn, "SELECT id FROM lanes WHERE source='github' AND external_id=%s",
                                   (f"{repo}#{number}",))
                links.append({"kind": kind, "url": f"https://github.com/{repo}/issues/{number}",
                              "external_id": f"{repo}#{number}", "lane_id": linked["id"] if linked else None})
    row = await lanes.upsert(
        conn,
        source="github",
        external_id=external_id,
        title=item["title"],
        state=state,
        owner_person_id=owner["id"] if owner else None,
        summary=summary.strip(),
        links=links,
        repo=repo,
    )
    closed_ts = item.get("closed_at") or item.get("merged_at")
    if not closed_ts and isinstance(item.get("pull_request"), dict):
        closed_ts = item["pull_request"].get("merged_at")
    if closed_ts:
        closed_at = datetime.fromisoformat(closed_ts.replace("Z", "+00:00"))
        await conn.execute("UPDATE lanes SET closed_at=%s WHERE id=%s", (closed_at, row["id"]))
    elif old and state in {"done", "failed"} and old["closed_at"]:
        await conn.execute(
            "UPDATE lanes SET closed_at=%s WHERE id=%s", (old["closed_at"], row["id"])
        )
    if old is None or old["state"] != state:
        await lanes.add_event(
            conn,
            row["id"],
            "state",
            f"State: {state}",
            {"from": old["state"] if old else None, "to": state},
        )
    if old and owner and old["owner_person_id"] != owner["id"]:
        # Keep the owner change as source evidence.
        await lanes.add_event(conn, row["id"], "owner", f"Owner: {owner['key']}")
    # Resolve links even when the pull request arrived before its issue.
    await conn.execute(
        """UPDATE lanes l SET links=(SELECT jsonb_agg(
        CASE WHEN v->>'external_id'=%s THEN v || %s::jsonb ELSE v END)
        FROM jsonb_array_elements(l.links) v) WHERE l.source='github'
        AND EXISTS (SELECT 1 FROM jsonb_array_elements(l.links) v WHERE v->>'external_id'=%s)""",
        (external_id, Jsonb({"lane_id": row["id"]}), external_id),
    )
    return await one(conn, "SELECT * FROM lanes WHERE id=%s", (row["id"],))


def item_state(item: dict, label_map: dict[str, str]) -> str:
    if item.get("state") == "closed":
        if item.get("state_reason") == "not_planned":
            return "failed"
        pr_info = item.get("pull_request")
        is_pr = pr_info is not None or "merged" in item or "merged_at" in item
        if is_pr:
            merged = bool(
                item.get("merged")
                or item.get("merged_at")
                or (isinstance(pr_info, dict) and pr_info.get("merged_at"))
            )
            if not merged:
                return "failed"
        return "done"
    labels = {v["name"] if isinstance(v, dict) else v for v in item.get("labels", [])}
    for label, state in label_map.items():
        if label in labels:
            return state
    if item.get("requested_reviewers") or item.get("requested_teams"):
        return "review"
    return "open" if item.get("state") == "open" else "unknown"


async def latest_run(conn: Connection) -> dict | None:
    return await one(conn, "SELECT id FROM runs ORDER BY id DESC LIMIT 1")


async def slack_healthy(conn: Connection, max_age: float) -> bool:
    row = await one(conn, "SELECT * FROM sensors WHERE key='slack'")
    return bool(
        row
        and row["last_ok_at"]
        and (not row["last_error_at"] or row["last_ok_at"] > row["last_error_at"])
        and (datetime.now(UTC) - row["last_ok_at"]).total_seconds() < max_age
    )

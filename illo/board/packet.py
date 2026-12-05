"""Build the bounded data packet and its text-free validation snapshot."""

import json
import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from illo.board import acl
from illo.board.labels import actor_label
from illo.db import all_rows, one
from illo.ledger import board
from illo.tasks.release import in_window
from illo.tools._format import data_text


async def group_counts(conn, thread):
    return await all_rows(conn, f"""SELECT b.group_key AS key,
        count(*) FILTER (WHERE b.state='open') AS open_threads
        FROM board_threads b WHERE b.group_key IS NOT NULL
        AND (b.state='open' OR b.closed_at>now()-interval '30 days')
        AND ((b.visibility='team' AND NOT EXISTS ({board.PRIVATE_TASKS}))
            OR (%(owner)s::bigint IS NOT NULL AND {board.visible_to('%(owner)s')}))
        GROUP BY b.group_key ORDER BY open_threads DESC,b.group_key""",
        {"owner": thread["effective_owner"]})


async def asker_post(conn, episode):
    if episode["post_id"] is not None:
        return await one(conn, "SELECT * FROM board_posts WHERE id=%s", (episode["post_id"],))
    return await one(conn, """SELECT * FROM board_posts WHERE thread_id=%s
        AND NOT is_human AND actor<>'illo' ORDER BY id LIMIT 1""", (episode["thread_id"],))


def age_minutes(now, at):
    return max(0, int((now - at).total_seconds() / 60)) if at else None


_GITHUB_ISSUE = re.compile(r"^https://github\.com/([a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)/issues/([0-9]+)$")


def parse_ticket_external_id(ticket_url: str | None) -> str | None:
    if not ticket_url:
        return None
    match = _GITHUB_ISSUE.fullmatch(ticket_url.strip())
    if not match:
        return None
    repo, number = match.groups()
    return f"{repo}#{number}"


async def ticket_requester(conn, thread, people: dict) -> str | None:
    """Resolve who originated the thread's task or GitHub issue (`person:<key>`)."""
    task = thread.get("task") or {}
    created_by = task.get("created_by") or ""
    if created_by.startswith("person:"):
        return created_by
    external_id = parse_ticket_external_id(thread.get("ticket_url"))
    if not external_id:
        return None
    lane = await one(
        conn,
        "SELECT links FROM lanes WHERE source='github' AND lower(external_id)=%s LIMIT 1",
        (external_id.lower(),),
    )
    if not lane:
        return None
    by_login = {
        (p.get("github_login") or "").lower(): p["key"]
        for p in people.values()
        if p.get("github_login")
    }
    for link in lane.get("links") or []:
        if not isinstance(link, dict):
            continue
        login = (link.get("author_login") or "").lower()
        if login and login in by_login:
            return f"person:{by_login[login]}"
    return None


def _people_keys(workspace, thread, author, people, *, decision_owner_id=None, requester=None):
    if decision_owner_id is not None:
        return [p["key"] for p in people.values() if p["id"] == decision_owner_id]
    if thread["effective_owner"] is not None:
        return [p["key"] for p in people.values() if p["id"] == thread["effective_owner"]]
    if thread["visibility"] == "private":
        allowed_ids = {thread["owner_person_id"], *thread.get("guest_person_ids", ())}
        ordered = [thread["owner_person_id"], *thread.get("guest_person_ids", ())]
        by_id = {p["id"]: p["key"] for p in people.values() if p["id"] in allowed_ids}
        return [by_id[pid] for pid in dict.fromkeys(ordered) if pid in by_id]
    task = thread["task"] or {}
    owners = {f"agent:{a.key}": f"person:{a.owner}" for a in workspace.agents}
    author = author or {}
    mentions = [owners.get(key, key) for key in author.get("mentions", [])]
    asker = author.get("provenance", {}).get("person_key")
    list_entry = next((row for row in workspace.lists if row.key == task.get("list_key")), None)
    title = thread["title"] + " " + (list_entry.name if list_entry else "")
    words = set(re.findall(r"\w+", title.casefold()))
    areas = [f"person:{p['key']}" for p in people.values()
             if words.intersection(re.findall(r"\w+", " ".join(p["areas"]).casefold()))]
    return [key[7:] for key in dict.fromkeys([
        *mentions, requester, task.get("created_by"), task.get("holder"), f"person:{asker}",
        *areas, f"person:{workspace.config.default_owner}",
    ]) if key and key.startswith("person:")]


def is_poll_agent(workspace, target):
    return any(f"agent:{a.key}" == target and a.effective_board_wake().type == "poll"
               for a in workspace.agents)


def wakeable(workspace, target, *, poll_live=None):
    config = workspace.config.board
    for agent in workspace.agents:
        if f"agent:{agent.key}" != target:
            continue
        board_wake = agent.effective_board_wake()
        if board_wake.type == "webhook":
            return config.wake_webhooks
        if board_wake.type == "poll":
            return bool(config.wake_poll and poll_live and agent.key in poll_live)
        return False
    return False


async def live_poll_agents(conn, workspace, now=None):
    config = workspace.config.board
    if not config.enabled or not config.wake_poll:
        return frozenset()
    poll_agents = {a.key: a for a in workspace.agents if a.effective_board_wake().type == "poll"}
    if not poll_agents:
        return frozenset()
    sensor_keys = [f"board_wake:{key}" for key in poll_agents]
    if now is None:
        now = (await one(conn, "SELECT clock_timestamp() AS now"))["now"]
    cutoff = now - timedelta(seconds=config.poll_heartbeat_seconds)
    rows = await all_rows(conn, """
        SELECT key, detail FROM sensors
        WHERE key=ANY(%s) AND last_ok_at IS NOT NULL AND last_ok_at>=%s
    """, (sensor_keys, cutoff))
    live = set()
    for row in rows:
        agent_key = row["key"].removeprefix("board_wake:")
        agent = poll_agents.get(agent_key)
        if not agent:
            continue
        try:
            meta = json.loads(row["detail"]) if row.get("detail") else {}
        except (TypeError, ValueError):
            meta = {}
        if isinstance(meta, dict) and meta.get("owner") == agent.owner:
            live.add(agent_key)
    return frozenset(live)


async def is_wakeable(conn, workspace, target, now=None):
    if wakeable(workspace, target):
        return True
    if not target.startswith("agent:"):
        return False
    return wakeable(workspace, target, poll_live=await live_poll_agents(conn, workspace, now=now))


async def _agents(conn, workspace, thread, person, author, now, posted, *, poll_live=None):
    cfg = workspace.config.board.coordinator
    targets = [(f"agent:{a.key}", a.name) for a in workspace.agents if a.owner == person["key"]]
    targets.append((f"person:{person['key']}", f"{person['name'][:80]}'s agents"))
    result = []
    for target, name in targets:
        row = await acl.target_ok(conn, workspace, thread, target, author)
        if row:
            seen = age_minutes(now, row["last_used_at"])
            can_wake = wakeable(workspace, target, poll_live=poll_live)
            # A poll agent's own pulls touch its token, so only the wake heartbeat proves presence.
            online = can_wake if is_poll_agent(workspace, target) else bool(
                row["last_used_at"] and row["last_used_at"] >= now - timedelta(minutes=cfg.presence_minutes))
            result.append({"target": target, "label": name[:100], "online": online,
                           "last_seen_minutes": seen, "posted_here": target in posted,
                           "wakeable": can_wake})
    result.sort(key=lambda row: (not (row["online"] or row["wakeable"]), row["target"]))
    return result[:5]


async def _candidates(conn, workspace, thread, author, people, posts, now, *, decision_owner_id=None, requester=None):
    posted = {p["actor"] if p["provenance"].get("agent_key")
              else "person:" + p["provenance"].get("person_key", "") for p in posts if not p["is_human"]}
    poll_live = await live_poll_agents(conn, workspace, now=now)
    result = []
    for key in _people_keys(
        workspace, thread, author, people, decision_owner_id=decision_owner_id, requester=requester
    ):
        person = people.get(key)
        if not await acl.recipient_ok(conn, thread, person):
            continue
        n = await one(conn, """SELECT count(*) AS n FROM board_escalations
            WHERE person_id=%s AND created_at>now()-interval '24 hours'""", (person["id"],))
        result.append({"target": f"person:{key}", "name": person["name"][:100],
                       "areas": [area[:40] for area in person["areas"][:6]],
                       "local_time": now.astimezone(ZoneInfo(person["timezone"])).strftime("%H:%M"),
                       "in_hours": in_window(workspace, person, now), "escalations_today": n["n"],
                       "agents": await _agents(conn, workspace, thread, person, author, now, posted,
                                               poll_live=poll_live)})
        if len(result) == 5:
            break
    return result


def has_picture(post):
    return any(block["kind"] in {"image", "video", "gallery"} or block.get("image") for block in post["blocks"])


def _encode(packet, limit):
    def encode():
        return "Triage this board item and call one action tool.\n" + data_text(
            "board-thread", json.dumps(packet, ensure_ascii=True, separators=(",", ":")))

    text = encode()
    pending_id = packet["pending"][0]["post_id"]
    while len(text) > limit and packet["posts"]:
        if len(packet["posts"]) == 1 and packet["posts"][0]["id"] == pending_id:
            excess = len(text) - limit
            current = packet["posts"][0]["text"]
            packet["posts"][0]["text"] = current[: max(0, len(current) - excess - 16)] if current else ""
            text = encode()
            break
        index = int(packet["posts"][0]["id"] == pending_id)
        packet["posts"].pop(index)
        text = encode()
    while len(text := encode()) > limit and packet["groups"]:
        packet["groups"].pop()
    while len(text) > limit and packet["candidates"]:
        packet["candidates"].pop()
        text = encode()
    return text if len(text) <= limit else None


async def build(conn, workspace, thread, episode, *, requester=None):
    now = datetime.now(UTC)
    cfg = workspace.config.board.coordinator
    author = await asker_post(conn, episode)
    decision_ask = None
    if episode["reason"] == "decision_needed" and author and author.get("ask_id"):
        decision_ask = await one(conn, "SELECT * FROM asks WHERE id=%s", (author["ask_id"],))
    posts = await all_rows(conn, """SELECT * FROM (
        (SELECT * FROM board_posts WHERE thread_id=%s ORDER BY id DESC LIMIT 12)
        UNION SELECT * FROM board_posts WHERE id=%s
        ) p ORDER BY id""", (thread["id"], episode["post_id"]))
    people = {p["key"]: p for p in await all_rows(conn, "SELECT * FROM people ORDER BY key")}
    by_id = {p["id"]: p for p in people.values()}
    resolved_requester = requester or await ticket_requester(conn, thread, people)
    decision_owner_id = decision_ask["owner_person_id"] if decision_ask else None
    candidates = await _candidates(conn, workspace, thread, author, people, posts, now,
                                   decision_owner_id=decision_owner_id, requester=resolved_requester)
    is_decision = episode["reason"] == "decision_needed"
    is_turn_cap = episode["reason"] == "turn_cap"
    allowed = {
        "formats": ["card"] if is_decision else ["dm", "card", "link"],
        "answer": not is_decision and not is_turn_cap,
        "headstart": (not is_decision and not is_turn_cap and not episode["headstart_target"]
                      and any(a["online"] or a["wakeable"] for c in candidates for a in c["agents"])),
        "max_headstart_minutes": cfg.max_headstart_minutes,
    }
    groups = (await group_counts(conn, thread))[:30]
    task = thread["task"]
    n = await one(conn, "SELECT count(*) AS n,max(id) AS last FROM board_posts WHERE thread_id=%s",
                  (thread["id"],))
    pending_entry = {
        "item": episode["id"], "reason": episode["reason"], "post_id": episode["post_id"],
        "age_minutes": age_minutes(now, episode["stalled_at"] or (author or {}).get("at")),
        "from": actor_label(workspace, people, author).name[:100] if author else "Agent",
        "mentions": (author or {}).get("mentions", []), "attempt": episode["attempts"] + 1,
        "state": episode["state"],
    }
    if decision_ask:
        owner = by_id.get(decision_ask["owner_person_id"])
        pending_entry["decision"] = {
            "ask_id": decision_ask["id"],
            "owner": f"person:{owner['key']}" if owner else None,
            "question": decision_ask["question"],
            "options": decision_ask["options"],
            "recommended": decision_ask["recommended_option"],
            "allow_rule": bool(decision_ask["allow_rule"]),
        }
    packet = {
        "now_utc": now.isoformat(),
        "thread": {**{key: thread[key] for key in ("id", "title", "state", "stalled_reason")},
                   "visibility": "private" if thread["visibility"] == "private" else "team",
                   "group_key": thread["group_key"], "posts_total": n["n"],
                   "task": {"id": task["id"], "title": task["title"][:200]} if task else None,
                   "ticket": (thread["ticket_url"] or "").removeprefix("https://github.com/").replace("/issues/", "#"),
                   **({"requester": resolved_requester} if resolved_requester else {}),
                   "headstart_tried": [episode["headstart_target"]] if episode["headstart_target"] else []},
        "pending": [pending_entry],
        "posts": [{"id": p["id"], "from": label.name[:100], "from_kind": label.kind,
                   "kind": p["kind"], "reply_to": p["reply_to_post_id"],
                   "age_minutes": age_minutes(now, p["at"]), "text": p["text"][:1200],
                   "has_pictures": has_picture(p),
                   **({"decision_spec": p["decision_spec"]} if p.get("decision_spec") else {})}
                  for p in posts for label in (actor_label(workspace, people, p),)],
        "candidates": candidates, "allowed": allowed, "groups": groups,
    }
    text = _encode(packet, min(12000, workspace.config.run_limits.max_message_chars))
    targets = {a["target"]: {k: a[k] for k in ("online", "wakeable", "last_seen_minutes")}
               for c in candidates for a in c["agents"] if a["online"] or a["wakeable"]}
    snapshot = {
        "acl": acl.scope(thread), "episode_id": episode["id"], "version": episode["version"],
        "reason": episode["reason"], "candidates": [c["target"] for c in candidates],
        "targets": targets, "allowed": allowed, "groups": [g["key"] for g in groups],
        "max_post_id": n["last"],
    }
    if decision_ask:
        owner = by_id.get(decision_ask["owner_person_id"])
        snapshot["decision_ask_id"] = decision_ask["id"]
        snapshot["decision_owner"] = f"person:{owner['key']}" if owner else None
    return text, snapshot

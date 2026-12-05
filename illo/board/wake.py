"""Queue board wakes with posts and deliver opaque notices from the outbox."""

import asyncio
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

from illo.connectors import github_tasks
from illo.connectors.github_client import GitHubAppRequired, GitHubError
from illo.connectors.wake_http import load_wake_secret, post_webhook
from illo.db import all_rows, one
from illo.ledger import board, sensors

MAX_ATTEMPTS = 3
POLL_MAX_AGE = timedelta(hours=24)
POLL_THREADS = 200
POLL_CHECKS = 200
POLL_EXPIRY_EVERY_S = 60
APP_REQUIRED = "Board GitHub wakes need the GitHub App."
THREAD_UNAVAILABLE = "The thread no longer permits this wake."
STALE_WAKE = "The wake expired after 24 hours."
ALREADY_ACKED = "The board mention was already acknowledged."
COVERED = "Covered by the delivery of a newer post in the thread."


class RetryWake(RuntimeError):
    """A temporary failure with a message that is safe to store."""


async def _pending_worker_post(conn, thread_id, post_id, reply_id, kind=None):
    return await one(conn, """
        SELECT p.id,p.kind,p.actor FROM board_posts p
        WHERE p.thread_id=%s AND p.id=%s AND p.id<%s
          AND p.kind IN ('question','decision_needed') AND (%s::text IS NULL OR p.kind=%s)
          AND (p.kind<>'decision_needed' OR EXISTS (
              SELECT 1 FROM asks a WHERE a.id=p.ask_id AND a.state<>'cancelled'
          ))
          AND NOT p.is_human AND left(p.actor,6)='agent:'
          AND NOT EXISTS (
              SELECT 1 FROM board_posts r
              WHERE r.thread_id=p.thread_id AND r.reply_to_post_id=p.id AND r.id<%s
                AND r.actor<>p.actor
                AND ((p.kind='question' AND r.kind='answer')
                  OR (p.kind='decision_needed' AND r.kind='decision'
                      AND (r.is_human OR (r.actor='illo' AND r.provenance->>'via'='rule'))))
          )
    """, (thread_id, reply_id, post_id, kind, kind, post_id))


SUPERSEDED = "Superseded by a newer board post."


def _is_rule_decision(post):
    provenance = post.get("provenance") or {}
    return (post["actor"] == "illo" and not post.get("is_human")
            and post.get("token_id") is None and post.get("person_id") is None
            and post["kind"] == "decision" and provenance.get("via") == "rule")


def _illo_resolution(post):
    provenance = post.get("provenance") or {}
    if not (post["actor"] == "illo" and not post.get("is_human")
            and post.get("token_id") is None and post.get("person_id") is None):
        return False
    return (
        (post["kind"] == "answer" and provenance.get("via") == "coordinator"
         and provenance.get("purpose") == "answer")
        or _is_rule_decision(post)
    )


def _resets_turn_cap(post):
    return bool(post.get("is_human")) or _is_rule_decision(post)


async def _episode(conn, thread_id, post, prior_pending_post_id, prior_turn_cap_at):
    reply_id = post["reply_to_post_id"]
    reply_kind = {"answer": "question", "decision": "decision_needed"}.get(post["kind"])
    if reply_id and reply_kind and (post["kind"] == "answer" or post["is_human"] or _illo_resolution(post)):
        pending = await _pending_worker_post(conn, thread_id, post["id"], reply_id, reply_kind)
        if pending and pending["actor"] != post["actor"]:
            return f"post:{pending['id']}"
    if post["is_human"]:
        if prior_pending_post_id is not None and (
            await _pending_worker_post(conn, thread_id, post["id"], prior_pending_post_id)
        ):
            return f"post:{prior_pending_post_id}"
        if prior_turn_cap_at is not None:
            return f"stall:{int(prior_turn_cap_at.timestamp() * 1000)}"
    return None


def _github_assignees(workspace, repo):
    return {
        agent.wake.assignee.lower() for agent in workspace.agents
        if agent.effective_board_wake().type == "github_issue"
        and repo in {r.lower() for r in agent.wake.repos}
    }


def _ticket(workspace, value):
    if value:
        try:
            if board.canonical_ticket(workspace, value) == value:
                return github_tasks.parse(value)
        except ValueError:
            pass
    return None


async def _github_thread(conn, thread_id):
    return await one(conn, f"""
        SELECT b.ticket_url FROM board_threads b
        WHERE b.id=%s AND b.state='open' AND b.visibility='team'
          AND NOT EXISTS ({board.PRIVATE_TASKS})
    """, (thread_id,))


def _headstart(post, target):
    provenance = post.get("provenance") or {}
    return (post["actor"] == "illo" and not post["is_human"]
            and post.get("token_id") is None and post.get("person_id") is None
            and provenance.get("via") == "coordinator" and provenance.get("purpose") == "headstart"
            and list(post["mentions"]) == [target] and post.get("reply_actor") != target)


HOLDER_ACTIONABLE_KINDS = frozenset({"question", "answer", "decision", "handoff"})


def _webhook_agent(workspace, target):
    return next((agent for agent in workspace.agents if f"agent:{agent.key}" == target
                 and agent.effective_board_wake().type == "webhook"), None)


def _direct_wake_agent(workspace, target):
    config = workspace.config.board
    for agent in workspace.agents:
        if f"agent:{agent.key}" != target:
            continue
        board_wake = agent.effective_board_wake()
        if board_wake.type == "webhook" and config.wake_webhooks:
            return agent, "webhook"
        if board_wake.type == "poll" and config.wake_poll:
            return agent, "poll"
    return None


async def _reply_author_target(conn, thread_id, post):
    reply_id = post.get("reply_to_post_id")
    reply_kind = {"answer": "question", "decision": "decision_needed"}.get(post["kind"])
    if not reply_id or not reply_kind:
        return None
    if reply_kind == "decision_needed" and not (post["is_human"] or _is_rule_decision(post)):
        return None
    if post["actor"] == "illo" and not _illo_resolution(post):
        return None
    replied = await one(conn, """
        SELECT p.actor FROM board_posts p
        JOIN people owner ON owner.id=p.person_id AND owner.active
        JOIN tokens tok ON tok.id=p.token_id
          AND tok.person_id=owner.id
          AND tok.agent_key=substring(p.actor FROM 7)
          AND tok.revoked_at IS NULL
          AND tok.scopes=ARRAY['agent']::text[]
        WHERE p.thread_id=%s AND p.id=%s AND p.id<%s
          AND p.kind=%s AND NOT p.is_human AND left(p.actor,6)='agent:'
          AND p.actor<>%s
          AND (p.kind<>'decision_needed' OR EXISTS (
              SELECT 1 FROM asks a WHERE a.id=p.ask_id AND a.state<>'cancelled'
          ))
    """, (thread_id, reply_id, post["id"], reply_kind, post["actor"]))
    return replied["actor"] if replied else None


async def _agent_wake_post(conn, workspace, thread_id, post_id, target, agent, *, mention=True,
                        holder=False, reply_author=False, holder_owner_id=None,
                        reply_owner_id=None, delivery=False):
    mention_sql = """(
        %(mention)s
        AND EXISTS (
            SELECT 1 FROM board_mentions m WHERE m.thread_id=b.id AND m.post_id=p.id
              AND m.target=%(target)s AND m.recipient_person_id=owner.id
        )
        AND (
            NOT p.is_human
            OR r.id IS NULL
            OR r.actor<>%(target)s
            OR EXISTS (
                SELECT 1 FROM tokens tok
                WHERE tok.id=r.token_id AND tok.person_id=owner.id
                  AND tok.agent_key=%(agent)s AND tok.revoked_at IS NULL
                  AND tok.scopes=ARRAY['agent']::text[]
            )
        )
    )"""
    holder_sql = """(
        %(holder)s
        AND (%(holder_owner_id)s::bigint IS NULL OR owner.id=%(holder_owner_id)s)
        AND (p.is_human OR p.kind IN ('question','answer','decision','handoff'))
        AND (p.actor<>'illo' OR p.kind IN ('answer','decision'))
        AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=b.task_id AND t.holder=%(target)s)
    )"""
    reply_sql = """(
        %(reply_author)s
        AND (%(reply_owner_id)s::bigint IS NULL OR owner.id=%(reply_owner_id)s)
        AND r.id IS NOT NULL AND r.id<p.id
        AND r.actor=%(target)s AND NOT r.is_human
        AND r.person_id=owner.id AND r.token_id IS NOT NULL
        AND EXISTS (
            SELECT 1 FROM tokens tok
            WHERE tok.id=r.token_id AND tok.person_id=owner.id
              AND tok.agent_key=%(agent)s AND tok.revoked_at IS NULL
              AND tok.scopes=ARRAY['agent']::text[]
        )
        AND (
            (r.kind='question' AND p.kind='answer')
            OR (
                r.kind='decision_needed' AND p.kind='decision'
                AND (p.is_human OR (p.actor='illo' AND p.provenance->>'via'='rule'))
                AND EXISTS (SELECT 1 FROM asks a WHERE a.id=r.ask_id AND a.state<>'cancelled')
            )
        )
    )"""
    post = await one(conn, f"""
        SELECT p.id,p.kind,p.at,p.actor,p.is_human,p.person_id,p.token_id,p.provenance,p.mentions,
            owner.id AS owner_id,
            r.actor AS reply_actor,
            r.token_id AS reply_token_id,
            {mention_sql} AS mention_ok,
            {holder_sql} AS holder_ok,
            {reply_sql} AS reply_ok,
            EXISTS (
                SELECT 1 FROM tokens tok WHERE tok.person_id=owner.id AND tok.agent_key=%(agent)s
                  AND tok.revoked_at IS NULL AND tok.scopes=ARRAY['agent']::text[]
            ) AS agent_active
        FROM board_posts p JOIN board_threads b ON b.id=p.thread_id
        JOIN people owner ON owner.key=%(owner)s AND owner.active
        LEFT JOIN board_posts r ON r.thread_id=p.thread_id AND r.id=p.reply_to_post_id
        WHERE b.id=%(thread_id)s AND p.id=%(post_id)s AND b.state='open'
          AND p.actor<>%(target)s
          AND ({mention_sql} OR {holder_sql} OR {reply_sql})
          AND {board.visible_to("owner.id")}
    """, {"thread_id": thread_id, "post_id": post_id, "target": target,
          "owner": agent.owner, "agent": agent.key, "mention": mention,
          "holder": holder, "reply_author": reply_author,
          "holder_owner_id": holder_owner_id, "reply_owner_id": reply_owner_id})
    if not post or (delivery and not post["agent_active"]):
        return None
    if post["actor"] == "illo":
        if _illo_resolution(post):
            return post if post["agent_active"] else None
        from illo.board import acl, episodes, packet

        if not post["agent_active"] or not _headstart(post, target):
            return None
        if episode_id := post["provenance"].get("episode_id"):
            episode = await one(conn, "SELECT * FROM board_episodes WHERE id=%s AND thread_id=%s",
                                (episode_id, thread_id))
            thread = await acl.thread_access(conn, thread_id)
            if (not episode or not thread or thread["state"] != "open"
                    or (delivery and (episode["state"] != "headstart"
                                      or not episode["headstart_until"]
                                      or episode["headstart_until"] <= datetime.now(UTC)))
                    or not await episodes.is_pending(conn, episode)
                    or not await acl.target_ok(conn, workspace, thread, target, await packet.asker_post(conn, episode))):
                return None
    return post


def _entry_payload(visible, *, target, headstart=False):
    if headstart:
        return {"headstart": True}
    payload = {}
    if visible["holder_ok"]:
        payload["holder_owner_id"] = visible["owner_id"]
    if visible["reply_ok"]:
        payload["reply_owner_id"] = visible["owner_id"]
        if visible.get("reply_token_id") is not None:
            payload["reply_token_id"] = visible["reply_token_id"]
    if visible["mention_ok"]:
        if visible["is_human"] and visible.get("reply_actor") == target:
            payload["reply_mention"] = True
            if visible.get("reply_token_id") is not None:
                payload["reply_token_id"] = visible["reply_token_id"]
        elif payload:
            payload["mention"] = True
    return payload


def _decode_candidate(meta):
    holder_owner_id = meta.get("holder_owner_id")
    reply_owner_id = meta.get("reply_owner_id")
    holder = holder_owner_id is not None
    reply_author = reply_owner_id is not None
    mention = bool(meta.get("mention") or meta.get("reply_mention")) or (not holder and not reply_author)
    return {
        "mention": mention,
        "holder": holder,
        "reply_author": reply_author,
        "holder_owner_id": holder_owner_id,
        "reply_owner_id": reply_owner_id,
    }


def _candidate_buckets(meta):
    if meta.get("headstart"):
        return {"headstart"}
    buckets = set()
    tok = meta.get("reply_token_id")
    if meta.get("holder_owner_id") is not None:
        buckets.add("holder")
    if meta.get("reply_owner_id") is not None:
        buckets.add(f"reply_author:{tok}")
    if meta.get("reply_mention"):
        buckets.add(f"reply_mention:{tok}")
    elif meta.get("mention") or not buckets:
        buckets.add("mention")
    return buckets


def _row_candidates(row):
    payload = row["payload"] or {}
    primary_meta = {k: v for k, v in payload.items() if k != "coalesced"}
    candidates = [(row["post_id"], primary_meta)]
    for item in payload.get("coalesced") or ():
        if isinstance(item, dict) and isinstance(item.get("post_id"), int):
            candidates.append((item["post_id"], {k: v for k, v in item.items() if k != "post_id"}))
    return candidates


def _is_covered(buckets, covered):
    for bucket in buckets:
        if bucket in covered:
            continue
        if bucket.startswith("reply_mention:") and "mention" in covered:
            continue
        return False
    return True


def _merge_coalesced_payload(old_post_id, old_payload, new_payload):
    primary_old = {k: v for k, v in (old_payload or {}).items() if k != "coalesced"}
    candidates = [(old_post_id, primary_old)]
    for item in (old_payload or {}).get("coalesced") or ():
        if isinstance(item, dict) and isinstance(item.get("post_id"), int):
            candidates.append((item["post_id"], {k: v for k, v in item.items() if k != "post_id"}))
    candidates.sort(key=lambda pair: pair[0], reverse=True)

    covered = _candidate_buckets(new_payload)
    retained = []
    seen_posts = set()
    for pid, meta in candidates:
        if pid in seen_posts:
            continue
        seen_posts.add(pid)
        buckets = _candidate_buckets(meta)
        if not _is_covered(buckets, covered):
            entry = {"post_id": pid, **meta}
            if not meta:
                entry["mention"] = True
            retained.append(entry)
            covered |= buckets
            if len(retained) >= 8:
                break
    merged = dict(new_payload)
    if retained:
        merged["coalesced"] = retained
    return merged


async def _enqueue_agent_wake(conn, *, thread_id, post_id, target_kind, target_ref, payload, coalesce=True):
    if coalesce:
        pending = await one(conn, """
            SELECT w.id,w.post_id,w.payload,w.attempts,w.lease_until FROM board_wakes w
            WHERE w.thread_id=%s AND w.target_kind=%s AND w.target_ref=%s
              AND w.finished_at IS NULL
              AND (w.lease_until IS NULL OR w.lease_until<now())
              AND NOT COALESCE((w.payload->>'headstart')::boolean, false)
              AND NOT EXISTS (
                  SELECT 1 FROM board_posts hp
                  WHERE hp.thread_id=w.thread_id AND hp.id=w.post_id
                    AND hp.actor='illo'
                    AND hp.provenance->>'via'='coordinator'
                    AND hp.provenance->>'purpose'='headstart'
              )
              AND w.post_id<%s
            ORDER BY w.post_id DESC, w.id DESC
            FOR UPDATE OF w SKIP LOCKED
            LIMIT 1
        """, (thread_id, target_kind, target_ref, post_id))
        if pending:
            merged = _merge_coalesced_payload(pending["post_id"], pending["payload"], payload)
            if pending["attempts"] == 0 and pending["lease_until"] is None:
                updated = await one(conn, """
                    UPDATE board_wakes
                    SET post_id=%s, payload=%s,
                        due_at=LEAST(due_at, now()),
                        lease_id=NULL, lease_until=NULL, last_error=NULL
                    WHERE id=%s
                      AND NOT EXISTS (
                          SELECT 1 FROM board_wakes existing
                          WHERE existing.post_id=%s AND existing.target_kind=%s AND existing.target_ref=%s
                      )
                    RETURNING id
                """, (post_id, Jsonb(merged), pending["id"], post_id, target_kind, target_ref))
                if updated:
                    return
            else:
                inserted = await one(conn, """
                    INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,payload)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id
                """, (thread_id, post_id, target_kind, target_ref, Jsonb(merged)))
                if inserted:
                    await conn.execute("""
                        UPDATE board_wakes
                        SET finished_at=clock_timestamp(), lease_id=NULL, lease_until=NULL, last_error=%s
                        WHERE id=%s
                    """, (SUPERSEDED, pending["id"]))
                return
    await conn.execute("""
        INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,payload)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
    """, (thread_id, post_id, target_kind, target_ref, Jsonb(payload)))


async def _mark_turn_cap_stalled(conn, thread_id):
    await conn.execute("""
        UPDATE board_threads
        SET stalled_reason='turn_cap', stalled_at=updated_at
        WHERE id=%s AND stalled_reason IS NULL
    """, (thread_id,))


async def enqueue_for_post(conn, workspace, *, thread, post, prior_pending_post_id=None,
                           prior_turn_cap_at=None, headstart_target=None):
    """Queue wakes in the transaction that writes the post and its mentions."""
    config = workspace.config.board
    if not config.enabled or thread["state"] != "open":
        return
    thread_id = thread["id"]
    at_cap = (not _resets_turn_cap(post)
              and (thread.get("consecutive_agent_posts") or 0) >= config.max_consecutive_agent_posts)
    suppressed = False

    if config.wake_github and (post["actor"] != "illo" or _illo_resolution(post)) and thread["visibility"] == "team":
        episode = await _episode(conn, thread_id, post, prior_pending_post_id, prior_turn_cap_at)
        if episode and (current := await _github_thread(conn, thread_id)):
            ticket = _ticket(workspace, current["ticket_url"])
            if ticket and _github_assignees(workspace, ticket[0]):
                if at_cap:
                    suppressed = True
                else:
                    await conn.execute("""
                        INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,episode_key)
                        VALUES (%s,%s,'github_issue',%s,%s) ON CONFLICT DO NOTHING
                    """, (thread_id, post["id"], current["ticket_url"], episode))

    if config.wake_webhooks or config.wake_poll:
        targets: dict[str, set[str]] = {}
        for mention in post["mentions"]:
            targets.setdefault(mention, set()).add("mention")
        headstart = False
        valid_agent_post = True
        if post["actor"] == "illo":
            if _illo_resolution(post):
                if reply_target := await _reply_author_target(conn, thread_id, post):
                    targets.setdefault(reply_target, set()).add("reply_author")
                if thread["task_id"] is not None or thread["ticket_url"]:
                    task = await one(conn, """
                        SELECT t.holder FROM board_threads b JOIN tasks t ON t.id=b.task_id WHERE b.id=%s
                    """, (thread_id,))
                    if task and task["holder"]:
                        targets.setdefault(task["holder"], set()).add("holder")
            else:
                mentions = post["mentions"]
                if (len(mentions) != 1
                        or (headstart_target is not None and mentions[0] != headstart_target)
                        or not _headstart(post, mentions[0])):
                    valid_agent_post = False
                else:
                    headstart = True
        else:
            if reply_target := await _reply_author_target(conn, thread_id, post):
                targets.setdefault(reply_target, set()).add("reply_author")
            if ((post["is_human"] or post["kind"] in HOLDER_ACTIONABLE_KINDS)
                    and (thread["task_id"] is not None or thread["ticket_url"])):
                task = await one(conn, """
                    SELECT t.holder FROM board_threads b JOIN tasks t ON t.id=b.task_id WHERE b.id=%s
                """, (thread_id,))
                if task and task["holder"]:
                    targets.setdefault(task["holder"], set()).add("holder")
        if valid_agent_post:
            for target, reasons in targets.items():
                match = _direct_wake_agent(workspace, target)
                if not match:
                    continue
                agent, target_kind = match
                if visible := await _agent_wake_post(
                    conn, workspace, thread_id, post["id"], target, agent,
                    mention="mention" in reasons,
                    holder="holder" in reasons,
                    reply_author="reply_author" in reasons,
                ):
                    if at_cap:
                        suppressed = True
                        continue
                    payload = _entry_payload(visible, target=target, headstart=headstart)
                    await _enqueue_agent_wake(
                        conn, thread_id=thread_id, post_id=post["id"],
                        target_kind=target_kind, target_ref=target, payload=payload,
                        coalesce=not headstart and target_kind != "poll",
                    )
    if suppressed:
        await _mark_turn_cap_stalled(conn, thread_id)


async def _claim(ctx):
    async with ctx.pool.connection() as conn:
        lock = await one(conn, "SELECT pg_try_advisory_xact_lock(12000013) AS acquired")
        if not lock["acquired"]:
            return None
        return await one(conn, """
            WITH due AS (
                SELECT id,attempts FROM board_wakes
                WHERE target_kind IN ('github_issue', 'webhook')
                  AND finished_at IS NULL AND due_at<=now()
                  AND (lease_until IS NULL OR lease_until<now())
                ORDER BY due_at,id FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE board_wakes w SET lease_id=%s, lease_until=now()+interval '60 seconds',
                attempts=LEAST(due.attempts+1,%s)
            FROM due WHERE w.id=due.id
            RETURNING w.*,due.attempts>=%s AS exhausted
        """, (uuid4().hex, MAX_ATTEMPTS, MAX_ATTEMPTS))


async def _finish(ctx, wake, error=None, *, retry=False, app_required=False):
    final = not retry or wake["attempts"] >= MAX_ATTEMPTS
    async with ctx.pool.connection() as conn:
        saved = await one(conn, """
            UPDATE board_wakes SET lease_id=NULL, lease_until=NULL, last_error=%s,
                finished_at=CASE WHEN %s THEN clock_timestamp() ELSE NULL END,
                due_at=CASE WHEN %s THEN due_at
                            ELSE clock_timestamp()+%s*interval '5 seconds' END
            WHERE id=%s AND lease_id=%s AND lease_until>clock_timestamp()
            RETURNING id
        """, (error, final, final, wake["attempts"], wake["id"], wake["lease_id"]))
        if saved and app_required:
            await sensors.error(conn, "board:wake", APP_REQUIRED)
        elif saved and error is None and wake["target_kind"] == "github_issue":
            await sensors.ok(conn, "board:wake")


async def _lease_current(conn, wake):
    return await one(conn, """
        SELECT 1 FROM board_wakes WHERE id=%s AND lease_id=%s AND lease_until>clock_timestamp()
    """, (wake["id"], wake["lease_id"]))


async def _github_target(ctx, conn, wake):
    workspace = ctx.workspace
    if not workspace.config.board.enabled or not workspace.config.board.wake_github:
        return None
    current = await _github_thread(conn, wake["thread_id"])
    if current and current["ticket_url"] == wake["target_ref"]:
        ticket = _ticket(workspace, current["ticket_url"])
        if ticket and (assignees := _github_assignees(workspace, ticket[0])):
            return ticket, assignees
    return None


def _sent_by_app(comment, body, app_id):
    app = comment.get("performed_via_github_app") or {}
    user = comment.get("user") or {}
    return (bool(app_id) and str(app.get("id")) == str(app_id)
            and user.get("type") == "Bot" and comment.get("body", "").strip() == body)


async def _deliver_github(ctx, wake):
    async with ctx.pool.connection() as conn:
        target = await _github_target(ctx, conn, wake)
    if not target:
        return THREAD_UNAVAILABLE
    client = ctx.github_client
    if client is None:
        raise GitHubAppRequired()
    (repo, number), _ = target
    issue = await client.get_issue(repo, number, app_only=True)
    body = ("Illo board update available for this issue.\n"
            f"<!-- illo:wake board_thread={wake['thread_id']} post={wake['post_id']} -->")
    app_id = getattr(client, "app_id", None)
    if any(_sent_by_app(comment, body, app_id) for comment in issue.get("comments_data", [])):
        return None
    labels = {label["name"] if isinstance(label, dict) else label for label in issue.get("labels", [])}
    if (issue.get("state") != "open" or "pull_request" in issue
            or "agent:needs-input" not in labels or labels & {"agent:hold", "agent:queued"}):
        return "The GitHub issue is no longer waiting for input."
    assigned = {user["login"].lower() for user in issue.get("assignees", [])}
    async with ctx.pool.connection() as conn:
        await github_tasks.lock_writes(conn)
        current = await _github_target(ctx, conn, wake)
        if not current:
            return THREAD_UNAVAILABLE
        if not assigned.intersection(current[1]):
            return "The GitHub issue has no configured assignee."
        if not await _lease_current(conn, wake):
            return "The wake lease expired."
        await github_tasks.reserve_write(ctx, conn)
    await client.comment_issue(repo, number, body, app_only=True)
    return None


async def _deliver_webhook(ctx, wake):
    workspace = ctx.workspace
    agent = _webhook_agent(workspace, wake["target_ref"])
    if not workspace.config.board.enabled or not workspace.config.board.wake_webhooks or not agent:
        return THREAD_UNAVAILABLE
    board_wake = agent.effective_board_wake()
    secret = None
    candidates = _row_candidates(wake)
    async with ctx.pool.connection() as conn:
        post = None
        for cand_post_id, cand_meta in candidates:
            post = await _agent_wake_post(
                conn, workspace, wake["thread_id"], cand_post_id, wake["target_ref"], agent,
                **_decode_candidate(cand_meta), delivery=True,
            )
            if post:
                break
        if not post:
            return THREAD_UNAVAILABLE
        if board_wake.secret:
            secret = await load_wake_secret(ctx, conn, board_wake.secret)
            if not secret:
                return "The webhook signing key is unavailable."
        if not await _lease_current(conn, wake):
            return "The wake lease expired."

    at = post["at"].isoformat()
    body = json.dumps({"event": "board.mention", "thread_id": wake["thread_id"],
                       "post_id": post["id"], "kind": post["kind"], "at": at}).encode()
    timestamp = str(int(time.time()))
    event_id = (f"board_wake:{wake['id']}" if post["id"] == wake["post_id"]
                else f"board_wake:{wake['id']}:{post['id']}")
    headers = {"Content-Type": "application/json", "X-Illo-Event-Id": event_id,
               "X-Illo-Timestamp": timestamp}
    if secret:
        headers["X-Illo-Signature"] = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
        signed = timestamp.encode() + b"." + body
        headers["X-Illo-Signature-256"] = "sha256=" + hmac.digest(secret.encode(), signed, "sha256").hex()
    try:
        status = await post_webhook(ctx, str(board_wake.url), body, headers, timeout_s=10)
    except (ValueError, httpx.InvalidURL):
        return "The webhook address or redirect is not allowed."
    if status == 429 or status >= 500:
        raise RetryWake(f"The webhook returned status {status}.")
    if not 200 <= status < 300:
        return f"The webhook returned status {status}."
    return None


async def run_once(ctx):
    """Claim one due wake, then deliver it without a database transaction."""
    wake = await _claim(ctx)
    if not wake:
        return False
    if wake["exhausted"]:
        await _finish(ctx, wake, "The last wake attempt ended without a receipt.")
        return True
    if wake["target_kind"] == "github_issue":
        deliver = _deliver_github
    elif wake["target_kind"] == "webhook":
        deliver = _deliver_webhook
    else:
        await _finish(ctx, wake, "Unsupported push wake target.")
        return True
    try:
        async with asyncio.timeout(50):
            error = await deliver(ctx, wake)
    except GitHubAppRequired:
        await _finish(ctx, wake, APP_REQUIRED, app_required=True)
    except GitHubError as exc:
        await _finish(ctx, wake, str(exc), retry=exc.rate_limited or exc.status >= 500)
    except (github_tasks.GitHubWriteLimit, RetryWake) as exc:
        await _finish(ctx, wake, str(exc), retry=True)
    except (httpx.HTTPError, TimeoutError, OSError):
        await _finish(ctx, wake, "The wake endpoint did not answer.", retry=True)
    except (KeyError, TypeError, ValueError):
        await _finish(ctx, wake, "The wake configuration or response is invalid.")
    else:
        await _finish(ctx, wake, error)
    return True


async def expire_poll_wakes(ctx):
    """Finish waiting poll wakes older than 24 hours, for agents that stopped pulling."""
    # Run at most once a minute, and only where poll rows can exist.
    now = time.monotonic()
    if now - getattr(ctx, "poll_expiry_at", float("-inf")) < POLL_EXPIRY_EVERY_S:
        return
    ctx.poll_expiry_at = now
    async with ctx.pool.connection() as conn:
        if not await one(conn, "SELECT 1 FROM board_wakes WHERE target_kind='poll' AND finished_at IS NULL LIMIT 1"):
            return
        await conn.execute("""
            UPDATE board_wakes SET finished_at=clock_timestamp(), lease_id=NULL, lease_until=NULL,
                last_error=%s
            WHERE id IN (
                SELECT w.id FROM board_wakes w JOIN board_posts p ON p.id=w.post_id
                WHERE w.target_kind='poll' AND w.finished_at IS NULL
                  AND (w.lease_until IS NULL OR w.lease_until<clock_timestamp())
                  AND p.at<clock_timestamp()-%s
                ORDER BY w.id LIMIT 100
                FOR UPDATE OF w SKIP LOCKED
            )
        """, (STALE_WAKE, POLL_MAX_AGE))


async def drain(ctx):
    """Process up to 50 due wakes without holding a batch of leases."""
    await expire_poll_wakes(ctx)
    for _ in range(50):
        if not await run_once(ctx):
            break


async def _poll_caller(conn, workspace, token, *, lock=False):
    if not workspace.config.board.enabled or token["scopes"] not in (["wake"], ["agent"]):
        raise ValueError("This token cannot pull board wakes.")
    # The shared lock makes a revocation wait until this pull commits.
    current = await one(conn, f"""
        SELECT t.id,t.person_id,t.label,t.scopes,t.agent_key,p.key AS person_key
        FROM tokens t JOIN people p ON p.id=t.person_id
        WHERE t.id=%s AND t.person_id=%s AND t.revoked_at IS NULL AND p.active
        {"FOR SHARE OF t, p" if lock else ""}
    """, (token["id"], token["person_id"]))
    if not current or current["scopes"] not in (["wake"], ["agent"]) or not current["agent_key"]:
        raise ValueError("This token cannot pull board wakes.")
    agent = next((a for a in workspace.agents if a.key == current["agent_key"]), None)
    if not agent or agent.owner != current["person_key"]:
        raise ValueError("The agent is missing or has a different owner. Create a new token.")
    return current, agent


async def _poll_check(conn, workspace, row, target, agent, cutoff):
    """Return (None, post) when the row's post may wake the agent now, else (reason, None)."""
    meta = {k: v for k, v in (row["payload"] or {}).items() if k != "coalesced"}
    post = await _agent_wake_post(conn, workspace, row["thread_id"], row["post_id"], target, agent,
                                  **_decode_candidate(meta), delivery=True)
    if not post:
        return THREAD_UNAVAILABLE, None
    if post["at"] < cutoff:
        return STALE_WAKE, None
    # board_ack by this agent marks its own and its owner's mentions as read.
    if await one(conn, """
        SELECT 1 FROM board_mention_acks
        WHERE post_id=%s AND reader_key=%s AND target=ANY(%s)
    """, (row["post_id"], target, [target, f"person:{agent.owner}"])):
        return ALREADY_ACKED, None
    return None, post


async def _pull_thread(conn, workspace, agent, target, thread_id, cutoff, budget):
    """Pick the newest deliverable due post of one thread. Return (row, post, checks) or (None, None, checks)."""
    # One puller per (agent, thread) at a time; another puller skips the thread.
    key = f"board_wake_poll:{target}:{thread_id}"
    if not (await one(conn, "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS ok", (key,)))["ok"]:
        return None, None, 0
    # A live lease means a delivery is in flight for this thread. Wait for its ack or expiry.
    if await one(conn, """
        SELECT 1 FROM board_wakes WHERE thread_id=%s AND target_kind='poll' AND target_ref=%s
          AND finished_at IS NULL AND lease_until>clock_timestamp()
    """, (thread_id, target)):
        return None, None, 0
    # Each poll row names one post. Older rows wait: the ack of a newer delivery covers them.
    rows = await all_rows(conn, """
        SELECT * FROM board_wakes
        WHERE thread_id=%s AND target_kind='poll' AND target_ref=%s
          AND finished_at IS NULL AND due_at<=clock_timestamp()
        ORDER BY post_id DESC, id DESC
        LIMIT %s
        FOR UPDATE
    """, (thread_id, target, budget))
    checks = 0
    for row in rows:
        checks += 1
        reason, post = await _poll_check(conn, workspace, row, target, agent, cutoff)
        if post:
            return row, post, checks
        await conn.execute("""
            UPDATE board_wakes
            SET finished_at=clock_timestamp(), lease_id=NULL, lease_until=NULL, last_error=%s
            WHERE id=%s
        """, (reason, row["id"]))
    return None, None, checks


async def pull_wakes(conn, *, workspace, token, limit=20):
    """Lease due opaque poll wakes for the token's bound agent and record its heartbeat."""
    current, agent = await _poll_caller(conn, workspace, token)
    if not workspace.config.board.wake_poll or agent.effective_board_wake().type != "poll":
        return {"wakes": []}
    detail = json.dumps({"owner": current["person_key"], "label": current["label"][:120]})
    await sensors.ok(conn, f"board_wake:{agent.key}", detail=detail)
    # The heartbeat write can wait behind another pull. Check the caller again, and hold it.
    current, agent = await _poll_caller(conn, workspace, token, lock=True)
    target = f"agent:{agent.key}"
    cutoff = (await one(conn, "SELECT clock_timestamp() AS now"))["now"] - POLL_MAX_AGE
    # Oldest waiting thread first, so a busy board cannot starve a quiet thread.
    threads = await all_rows(conn, """
        SELECT w.thread_id FROM board_wakes w
        WHERE w.target_kind='poll' AND w.target_ref=%s AND w.finished_at IS NULL
        GROUP BY w.thread_id
        HAVING NOT bool_or(COALESCE(w.lease_until>clock_timestamp(), false))
           AND bool_or(w.due_at<=clock_timestamp())
        ORDER BY min(w.due_at) FILTER (WHERE w.due_at<=clock_timestamp()), w.thread_id
        LIMIT %s
    """, (target, POLL_THREADS))
    budget = POLL_CHECKS
    picked = []
    for item in threads:
        if len(picked) >= limit or budget <= 0:
            break
        row, post, checks = await _pull_thread(conn, workspace, agent, target, item["thread_id"],
                                               cutoff, budget)
        budget -= checks
        if row:
            picked.append((row, post))
    if not picked:
        return {"wakes": []}
    # A retry goes to the back of the queue: the delivered post and the older posts it covers
    # are due again only when the lease ends. A newer post keeps its own due time.
    for row, _ in picked:
        await conn.execute("""
            UPDATE board_wakes SET due_at=GREATEST(due_at, clock_timestamp()+interval '60 seconds')
            WHERE thread_id=%s AND target_kind='poll' AND target_ref=%s AND finished_at IS NULL
              AND post_id<=%s
        """, (row["thread_id"], target, row["post_id"]))
    # The lease is the last write, so all earlier work happens before its clock starts.
    lease_id = f"tok:{int(current['id'])}:{uuid4().hex}"
    await conn.execute("""
        UPDATE board_wakes
        SET attempts=attempts+1, lease_id=%s, lease_until=clock_timestamp()+interval '60 seconds'
        WHERE id=ANY(%s)
    """, (lease_id, [row["id"] for row, _ in picked]))
    return {"wakes": [{
        "wake_id": row["id"],
        "event": "board.wake",
        "target": target,
        "thread_id": row["thread_id"],
        "post_id": row["post_id"],
        "kind": post["kind"],
        "at": post["at"].isoformat(),
    } for row, post in picked]}


async def ack_wakes(conn, *, workspace, token, wake_ids):
    """Acknowledge leased poll wakes for the token's bound agent without changing board_ack."""
    current, agent = await _poll_caller(conn, workspace, token, lock=True)
    ids = list(dict.fromkeys(wake_ids))
    if not ids:
        return {"acked": 0}
    target = f"agent:{agent.key}"
    prefix = f"tok:{int(current['id'])}:%"
    done = await all_rows(conn, """
        UPDATE board_wakes
        SET finished_at=clock_timestamp(), lease_id=NULL, lease_until=NULL, last_error=NULL
        WHERE id=ANY(%s)
          AND target_kind='poll'
          AND target_ref=%s
          AND finished_at IS NULL
          AND lease_id LIKE %s
          AND lease_until>clock_timestamp()
        RETURNING thread_id, post_id
    """, (ids, target, prefix))
    # The agent now reads the thread, so the delivery also covers older waiting posts there.
    for row in done:
        await conn.execute("""
            UPDATE board_wakes
            SET finished_at=clock_timestamp(), lease_id=NULL, lease_until=NULL, last_error=%s
            WHERE thread_id=%s AND target_kind='poll' AND target_ref=%s AND finished_at IS NULL
              AND post_id<%s AND (lease_until IS NULL OR lease_until<=clock_timestamp())
        """, (COVERED, row["thread_id"], target, row["post_id"]))
    return {"acked": len(done)}

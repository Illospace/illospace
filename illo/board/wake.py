"""Queue board wakes with posts and deliver opaque notices from the outbox."""

import asyncio
import hmac
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb

from illo.connectors import github_tasks
from illo.connectors.github_client import GitHubAppRequired, GitHubError
from illo.connectors.wake_http import load_wake_secret, post_webhook
from illo.db import one
from illo.ledger import board, sensors

MAX_ATTEMPTS = 3
APP_REQUIRED = "Board GitHub wakes need the GitHub App."
THREAD_UNAVAILABLE = "The thread no longer permits this wake."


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


def _illo_resolution(post):
    provenance = post.get("provenance") or {}
    if not (post["actor"] == "illo" and not post.get("is_human")
            and post.get("token_id") is None and post.get("person_id") is None):
        return False
    return (
        (post["kind"] == "answer" and provenance.get("via") == "coordinator"
         and provenance.get("purpose") == "answer")
        or (post["kind"] == "decision" and provenance.get("via") == "rule")
    )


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
        if agent.wake.type == "github_issue" and repo in {r.lower() for r in agent.wake.repos}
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


async def _reply_author_target(conn, thread_id, post):
    reply_id = post.get("reply_to_post_id")
    reply_kind = {"answer": "question", "decision": "decision_needed"}.get(post["kind"])
    if not reply_id or not reply_kind:
        return None
    if reply_kind == "decision_needed" and not (post["is_human"] or _illo_resolution(post)):
        return None
    if post["actor"] == "illo" and not _illo_resolution(post):
        return None
    replied = await one(conn, """
        SELECT p.actor FROM board_posts p
        WHERE p.thread_id=%s AND p.id=%s AND p.id<%s
          AND p.kind=%s AND NOT p.is_human AND left(p.actor,6)='agent:'
          AND p.person_id IS NOT NULL AND p.token_id IS NOT NULL
          AND p.actor<>%s
          AND (p.kind<>'decision_needed' OR EXISTS (
              SELECT 1 FROM asks a WHERE a.id=p.ask_id AND a.state<>'cancelled'
          ))
    """, (thread_id, reply_id, post["id"], reply_kind, post["actor"]))
    return replied["actor"] if replied else None


async def _webhook_post(conn, workspace, thread_id, post_id, target, agent, *, holder=False,
                        reply_author=False, owner_id=None, delivery=False):
    post = await one(conn, f"""
        SELECT p.id,p.kind,p.at,p.actor,p.is_human,p.person_id,p.token_id,p.provenance,p.mentions,
            owner.id AS owner_id,
            r.actor AS reply_actor,
            EXISTS (
                SELECT 1 FROM tokens tok WHERE tok.person_id=owner.id AND tok.agent_key=%(agent)s
                  AND tok.revoked_at IS NULL AND tok.scopes=ARRAY['agent']::text[]
            ) AS agent_active
        FROM board_posts p JOIN board_threads b ON b.id=p.thread_id
        JOIN people owner ON owner.key=%(owner)s AND owner.active
        LEFT JOIN board_posts r ON r.thread_id=p.thread_id AND r.id=p.reply_to_post_id
        WHERE b.id=%(thread_id)s AND p.id=%(post_id)s AND b.state='open'
          AND p.actor<>%(target)s AND (%(owner_id)s::bigint IS NULL OR owner.id=%(owner_id)s)
          AND (
              EXISTS (
                  SELECT 1 FROM board_mentions m WHERE m.thread_id=b.id AND m.post_id=p.id
                    AND m.target=%(target)s AND m.recipient_person_id=owner.id
              ) OR (
                  %(holder)s
                  AND (p.is_human OR p.kind IN ('question','answer','decision','handoff'))
                  AND (p.actor<>'illo' OR p.kind IN ('answer','decision'))
                  AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=b.task_id AND t.holder=%(target)s)
              ) OR (
                  %(reply_author)s
                  AND r.id IS NOT NULL AND r.id<p.id
                  AND r.actor=%(target)s AND NOT r.is_human
                  AND r.person_id=owner.id AND r.token_id IS NOT NULL
                  AND (
                      (r.kind='question' AND p.kind='answer')
                      OR (
                          r.kind='decision_needed' AND p.kind='decision'
                          AND (p.is_human OR (p.actor='illo' AND p.provenance->>'via'='rule'))
                          AND EXISTS (SELECT 1 FROM asks a WHERE a.id=r.ask_id AND a.state<>'cancelled')
                      )
                  )
              )
          )
          AND {board.visible_to("owner.id")}
    """, {"thread_id": thread_id, "post_id": post_id, "target": target,
          "owner": agent.owner, "agent": agent.key, "holder": holder,
          "reply_author": reply_author, "owner_id": owner_id})
    if not post:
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
    elif reply_author and not post["agent_active"]:
        return None
    return post


async def _enqueue_agent_wake(conn, *, thread_id, post_id, target_kind, target_ref, payload, coalesce=True):
    if coalesce:
        updated = await one(conn, """
            WITH pending AS (
                SELECT id FROM board_wakes
                WHERE thread_id=%s AND target_kind=%s AND target_ref=%s
                  AND finished_at IS NULL
                  AND (lease_until IS NULL OR lease_until<now())
                  AND post_id<%s
                ORDER BY post_id DESC, id DESC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE board_wakes w
            SET post_id=%s, payload=%s,
                due_at=LEAST(w.due_at, now()),
                attempts=0, lease_id=NULL, lease_until=NULL, last_error=NULL
            FROM pending
            WHERE w.id=pending.id
              AND NOT EXISTS (
                  SELECT 1 FROM board_wakes existing
                  WHERE existing.post_id=%s AND existing.target_kind=%s AND existing.target_ref=%s
              )
            RETURNING w.id
        """, (thread_id, target_kind, target_ref, post_id,
              post_id, Jsonb(payload),
              post_id, target_kind, target_ref))
        if updated:
            return
    await conn.execute("""
        INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,payload)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
    """, (thread_id, post_id, target_kind, target_ref, Jsonb(payload)))


async def enqueue_for_post(conn, workspace, *, thread, post, prior_pending_post_id=None,
                           prior_turn_cap_at=None, headstart_target=None):
    """Queue wakes in the transaction that writes the post and its mentions."""
    config = workspace.config.board
    if not config.enabled or thread["state"] != "open":
        return
    thread_id = thread["id"]
    if config.wake_github and (post["actor"] != "illo" or _illo_resolution(post)) and thread["visibility"] == "team":
        episode = await _episode(conn, thread_id, post, prior_pending_post_id, prior_turn_cap_at)
        if episode and (current := await _github_thread(conn, thread_id)):
            ticket = _ticket(workspace, current["ticket_url"])
            if ticket and _github_assignees(workspace, ticket[0]):
                await conn.execute("""
                    INSERT INTO board_wakes (thread_id,post_id,target_kind,target_ref,episode_key)
                    VALUES (%s,%s,'github_issue',%s,%s) ON CONFLICT DO NOTHING
                """, (thread_id, post["id"], current["ticket_url"], episode))
    if not config.wake_webhooks:
        return
    if (not post["is_human"] and post["actor"] != "illo"
            and (thread.get("consecutive_agent_posts") or 0) >= config.max_consecutive_agent_posts):
        return
    targets = dict.fromkeys(post["mentions"], "mention")
    coalesce = True
    if post["actor"] == "illo":
        if _illo_resolution(post):
            if reply_target := await _reply_author_target(conn, thread_id, post):
                targets.setdefault(reply_target, "reply_author")
            if thread["task_id"] is not None or thread["ticket_url"]:
                task = await one(conn, """
                    SELECT t.holder FROM board_threads b JOIN tasks t ON t.id=b.task_id WHERE b.id=%s
                """, (thread_id,))
                if task and task["holder"]:
                    targets.setdefault(task["holder"], "holder")
        else:
            mentions = post["mentions"]
            if len(mentions) != 1 or (headstart_target is not None and mentions[0] != headstart_target):
                return
            if not _headstart(post, mentions[0]):
                return
            coalesce = False
    else:
        if reply_target := await _reply_author_target(conn, thread_id, post):
            targets.setdefault(reply_target, "reply_author")
        if ((post["is_human"] or post["kind"] in HOLDER_ACTIONABLE_KINDS)
                and (thread["task_id"] is not None or thread["ticket_url"])):
            task = await one(conn, """
                SELECT t.holder FROM board_threads b JOIN tasks t ON t.id=b.task_id WHERE b.id=%s
            """, (thread_id,))
            if task and task["holder"]:
                targets.setdefault(task["holder"], "holder")
    for target, reason in targets.items():
        agent = _webhook_agent(workspace, target)
        holder = reason == "holder"
        reply_author = reason == "reply_author"
        if agent and (visible := await _webhook_post(
            conn, workspace, thread_id, post["id"], target, agent,
            holder=holder, reply_author=reply_author,
        )):
            if holder:
                payload = {"holder_owner_id": visible["owner_id"]}
            elif reply_author:
                payload = {"reply_owner_id": visible["owner_id"]}
            else:
                payload = {}
            await _enqueue_agent_wake(
                conn, thread_id=thread_id, post_id=post["id"],
                target_kind="webhook", target_ref=target, payload=payload,
                coalesce=coalesce,
            )


async def _claim(ctx):
    async with ctx.pool.connection() as conn:
        lock = await one(conn, "SELECT pg_try_advisory_xact_lock(12000013) AS acquired")
        if not lock["acquired"]:
            return None
        return await one(conn, """
            WITH due AS (
                SELECT id,attempts FROM board_wakes
                WHERE finished_at IS NULL AND due_at<=now()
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
    holder_owner_id = wake["payload"].get("holder_owner_id")
    reply_owner_id = wake["payload"].get("reply_owner_id")
    owner_id = holder_owner_id if holder_owner_id is not None else reply_owner_id
    async with ctx.pool.connection() as conn:
        post = await _webhook_post(
            conn, workspace, wake["thread_id"], wake["post_id"], wake["target_ref"], agent,
            holder=holder_owner_id is not None,
            reply_author=reply_owner_id is not None,
            owner_id=owner_id,
            delivery=True,
        )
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
    headers = {"Content-Type": "application/json", "X-Illo-Event-Id": f"board_wake:{wake['id']}",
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
    try:
        async with asyncio.timeout(50):
            deliver = _deliver_github if wake["target_kind"] == "github_issue" else _deliver_webhook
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


async def drain(ctx):
    """Process up to 50 due wakes without holding a batch of leases."""
    for _ in range(50):
        if not await run_once(ctx):
            break

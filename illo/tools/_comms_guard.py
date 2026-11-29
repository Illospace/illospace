"""Auto Mode guard for internal team Slack messages requested by agents.

Layer 1 (deterministic code): enforces workspace policy, secret/credential blocking,
hidden-Unicode & mass-ping escalation, length cap, rate limits, and duplicate suppression.

Layer 2 (quarantined zero-tool review): runs an isolated brain call with profile
`comms_review` (zero tools granted by code) to catch prompt injection, social engineering,
or risky/sensitive content. Fails closed to `draft` on any error or timeout.
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from illo.brain.prompts import PROFILE_TEXTS
from illo.brain.run_manager import RunManager
from illo.db import one
from illo.ledger import kv
from illo.tools._format import data_text
from illo.tools.checks import Decision
from illo.tools.registry import ToolContext

log = logging.getLogger(__name__)

REVIEW_MARKER = "[illo:comms-review]"
MAX_AUTO_CHARS = 3000
MAX_PER_RUN = 1
MAX_PER_HOUR = 6
DEDUP_MINUTES = 10
REVIEW_TIMEOUT_S = 20.0
REVIEW_SYSTEM_PROMPT = PROFILE_TEXTS["comms_review"]

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bxapp-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{24,}\b"),
    re.compile(r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^/\s:@]+:[^/\s@]+@"),
)

MASS_PING_RE = re.compile(
    r"<!(?:channel|here|everyone)(?:\|[^>]*)?>|(?<!\w)@(?:channel|here|everyone)\b",
    re.IGNORECASE,
)

HIDDEN_FORMAT_CHARS = frozenset({
    "\u200b", "\u200c", "\u200e", "\u200f", "\ufeff",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
})


@dataclass(frozen=True)
class PendingReview:
    """Deferred quarantined review payload executed outside the parent run's DB row lock."""

    principal: str
    person_id: int | None
    run_id: int
    action_label: str
    target_label: str
    content_source: str
    content_heading: str
    text: str
    original_request: str = ""
    allow_draft: bool = True


def contains_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


def has_hidden_format(text: str) -> bool:
    return any(ch in HIDDEN_FORMAT_CHARS or 0xE0000 <= ord(ch) <= 0xE007F for ch in text)


def has_mass_ping(text: str) -> bool:
    return bool(MASS_PING_RE.search(text))


def _dedup_key(principal: str, tool_name: str, target: str, text: str) -> str:
    payload = json.dumps(
        [principal, tool_name, target, " ".join(text.split())],
        separators=(",", ":"),
    ).encode()
    return "comms:dedup:" + hashlib.sha256(payload).hexdigest()[:32]


async def record_sent(ctx: ToolContext, *, tool_name: str, target: str, text: str) -> None:
    """Record a short-lived hash of a sent agent message to stop accidental repeat loops."""
    if ctx.run.get("profile") != "agent_request":
        return
    key = _dedup_key(ctx.run["principal"], tool_name, target, text)
    expires = (datetime.now(UTC) + timedelta(minutes=DEDUP_MINUTES)).isoformat()
    await kv.set(ctx.conn, key, {"expires_at": expires})


def parse_verdict(raw: str) -> tuple[Literal["allow", "draft", "deny"], str] | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        data = json.loads(text)
    except ValueError:
        match = re.search(r"\{[^{}]*\}", text)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    verdict = data.get("verdict")
    if verdict not in {"allow", "draft", "deny"}:
        return None
    reason = str(data.get("reason") or "").strip()
    reason = " ".join(reason.split())[:140]
    return verdict, reason


async def _deterministic_checks(
    ctx: ToolContext,
    *,
    tool_name: str,
    target: str,
    args: dict,
    text: str,
) -> Decision | None:
    if contains_secret(text):
        return Decision("deny", "Message appears to contain a secret or credential")
    if has_hidden_format(text):
        return Decision("draft", "Hidden formatting characters need your approval")
    if has_mass_ping(text):
        return Decision("draft", "Channel-wide pings need your approval")
    if len(text) > MAX_AUTO_CHARS:
        return Decision("draft", "Long agent messages need your approval")

    run_count = await one(
        ctx.conn,
        """SELECT count(*) AS n FROM audit
        WHERE run_id=%s AND tool IN ('slack_post_channel', 'slack_send_dm') AND decision='allow'""",
        (ctx.run["id"],),
    )
    if (run_count or {}).get("n", 0) >= MAX_PER_RUN:
        return Decision("draft", "Multiple Slack messages in one agent request need your approval")

    hour_count = await one(
        ctx.conn,
        """SELECT count(*) AS n FROM audit
        WHERE principal=%s AND tool IN ('slack_post_channel', 'slack_send_dm')
          AND decision='allow' AND created_at > now() - interval '1 hour'""",
        (ctx.run["principal"],),
    )
    if (hour_count or {}).get("n", 0) >= MAX_PER_HOUR:
        return Decision("draft", "Hourly auto-send limit reached; approval needed")

    recent = await kv.get(ctx.conn, _dedup_key(ctx.run["principal"], tool_name, target, text))
    if recent and datetime.fromisoformat(recent["expires_at"]) > datetime.now(UTC):
        return Decision("deny", "Duplicate Slack message was just sent")
    return None


async def _request_context(ctx: ToolContext) -> str:
    event_id = ctx.run.get("event_id")
    if not event_id:
        return ""
    row = await one(ctx.conn, "SELECT payload FROM events WHERE id=%s", (event_id,))
    if not row or not isinstance(row.get("payload"), dict):
        return ""
    return str(row["payload"].get("text") or "")[:1500]


async def execute_review(app, pending: PendingReview) -> Decision:
    """Execute a quarantined zero-tool review through RunManager outside any parent DB lock."""
    parts = [
        f"Action: {pending.action_label}",
        f"Destination: {pending.target_label}",
        f"Requester principal: {pending.principal}",
    ]
    if pending.original_request:
        parts.append("Original agent submission:\n" + data_text("agent-request", pending.original_request))
    parts.append(f"{pending.content_heading}:\n" + data_text(pending.content_source, pending.text))
    user_message = "\n\n".join(parts)

    gateway = getattr(app, "gateway", None)
    manager = getattr(gateway, "run_manager", None) or RunManager(app)
    result = await manager.run_quarantined_review(
        principal=pending.principal,
        person_id=pending.person_id,
        route_kind="agent_request",
        system_prompt=REVIEW_SYSTEM_PROMPT,
        user_message=user_message,
        timeout_s=REVIEW_TIMEOUT_S,
        max_output_tokens=200,
    )
    if not result.ok:
        verdict = Decision("draft", result.reason or "Auto-review unavailable; approval needed")
    else:
        parsed = parse_verdict(result.text)
        if parsed is None:
            verdict = Decision("draft", "Auto-review could not confirm safety; approval needed")
        else:
            outcome, reason = parsed
            if outcome == "allow":
                verdict = Decision("allow", reason or "Approved by Auto Mode review")
            elif outcome == "deny":
                verdict = Decision("deny", reason or "Blocked by Auto Mode safety review")
            else:
                verdict = Decision("draft", reason or "Flagged for your approval by Auto Mode review")
    if verdict.outcome == "draft" and not pending.allow_draft:
        return Decision("deny", f"{verdict.reason} Ask the person to confirm in Slack.")
    return verdict


async def evaluate(
    ctx: ToolContext,
    *,
    kind: Literal["channel", "dm"],
    tool_name: str,
    target: str,
    target_label: str,
    args: dict,
    text: str,
    policy: Literal["auto", "draft", "off"],
) -> Decision | PendingReview:
    """Apply workspace policy, deterministic safety checks, and quarantined Auto Mode review."""
    if policy == "off":
        return Decision("deny", "Agent Slack messages are disabled for this destination")
    if policy == "draft":
        return Decision("draft", "Agent Slack messages require your approval for this destination")
    hard = await _deterministic_checks(
        ctx, tool_name=tool_name, target=target, args=args, text=text
    )
    if hard is not None:
        return hard
    if ctx.review_decision is not None:
        return ctx.review_decision
    action_label = "post to team Slack channel" if kind == "channel" else "send Slack DM to teammate"
    pending = PendingReview(
        principal=ctx.run["principal"],
        person_id=ctx.run.get("person_id"),
        run_id=ctx.run["id"],
        action_label=action_label,
        target_label=target_label,
        content_source="proposed-message",
        content_heading="Proposed Slack message",
        text=text,
        original_request=await _request_context(ctx),
        allow_draft=True,
    )
    if ctx.defer_review:
        return pending
    return await execute_review(ctx.app, pending)


async def review_memory(
    ctx: ToolContext,
    *,
    action: Literal["note_save", "list_save", "note_forget"],
    target_label: str,
    text: str,
    allow_draft: bool,
) -> Decision | PendingReview:
    """Run deterministic checks and quarantined Auto Mode review for agent-requested memory updates."""
    if contains_secret(text):
        return Decision("deny", "Memory content appears to contain a secret or credential")
    if has_hidden_format(text):
        return Decision(
            "draft" if allow_draft else "deny",
            "Hidden formatting characters need your approval",
        )
    if ctx.review_decision is not None:
        verdict = ctx.review_decision
        if verdict.outcome == "draft" and not allow_draft:
            return Decision("deny", f"{verdict.reason} Ask the person to confirm in Slack.")
        return verdict
    labels = {
        "note_save": "save team memory note",
        "list_save": "save team workflow list",
        "note_forget": "forget team memory note",
    }
    pending = PendingReview(
        principal=ctx.run["principal"],
        person_id=ctx.run.get("person_id"),
        run_id=ctx.run["id"],
        action_label=labels[action],
        target_label=target_label,
        content_source="proposed-memory",
        content_heading="Proposed memory update",
        text=text[:4000],
        original_request=await _request_context(ctx),
        allow_draft=allow_draft,
    )
    if ctx.defer_review:
        return pending
    return await execute_review(ctx.app, pending)

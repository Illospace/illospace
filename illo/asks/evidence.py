"""Detect completion evidence for open asks with no lane."""

import asyncio
import logging
import re
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit

from illo.asks import proof
from illo.connectors.github_client import GitHubError
from illo.db import all_rows, one
from illo.ledger import ask_workflow as workflow
from illo.ledger import asks, items
from illo.ledger import github as github_ledger

log = logging.getLogger(__name__)

_URL_SPAN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_SCHEMELESS_URL_RE = re.compile(
    # "//" after ":" is part of a scheme URL, which the next step parses. "www." after ":" is a URL.
    r"(?:(?<![\w/:])//[^\s/]\S*|(?<![\w/.-])www\.\S+)",
    re.IGNORECASE,
)
_GITHUB_PATH_RE = re.compile(
    r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9]\d*)(?:/.*)?"
)
_GITHUB_URL_OWNER_SUFFIX_RE = re.compile(r"(/(?:issues|pull)/[1-9]\d*):[a-z][a-z0-9_-]*$")
_FULL_REF_RE = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[#:]([1-9]\d*)(?!\w)"
)
_SHORT_REF_RE = re.compile(r"(?<![\w/.-])([A-Za-z0-9_.-]+)#([1-9]\d*)(?!\w)")
_SAVED_SOURCE_REF_RE = re.compile(r"saved:([1-9][0-9]*)(?::.*)?", re.DOTALL)
_RESERVED_PREFIXES = frozenset({"saved", "ask", "board", "lane", "task"})
_MAX_REF_NUMBER = 1_000_000_000
_MISS_TTL_SECONDS = 300.0
_REMOTE_FETCH_TIMEOUT_SECONDS = 10.0
_MAX_REMOTE_FETCHES_PER_PASS = 10


def _repo_lookup(configured_repos: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    by_full = {repo.lower(): repo for repo in configured_repos if "/" in repo}
    short_counts: dict[str, list[str]] = {}
    for repo in by_full.values():
        short = repo.split("/", 1)[1].lower()
        if short not in _RESERVED_PREFIXES:
            short_counts.setdefault(short, []).append(repo)
    by_short = {short: repos[0] for short, repos in short_counts.items() if len(repos) == 1}
    return by_full, by_short


def _parse_ref_number(raw: str) -> int | None:
    """Parse a bounded positive reference number (1..10^9) without calling int() on huge strings."""
    if not raw or len(raw) > 10 or not raw.isascii() or not raw.isdigit() or raw[0] == "0":
        return None
    num = int(raw)
    return num if 1 <= num <= _MAX_REF_NUMBER else None


def _parse_positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 1 <= value <= _MAX_REF_NUMBER else None
    if isinstance(value, str):
        return _parse_ref_number(value.strip())
    return None


def _normalize_saved_source_ref(source_ref: str | None) -> str | None:
    if not isinstance(source_ref, str) or not source_ref:
        return None
    match = _SAVED_SOURCE_REF_RE.fullmatch(source_ref)
    if not match:
        return None
    digits = match.group(1)
    return f"saved:{digits}" if _parse_ref_number(digits) is not None else None


def extract_github_refs(ask: dict, configured_repos: list[str]) -> list[tuple[str, int]]:
    """Extract GitHub issue/PR references in configured repositories from source_ref and proof."""
    if not configured_repos:
        return []
    by_full, by_short = _repo_lookup(configured_repos)
    found: dict[tuple[str, int], tuple[str, int]] = {}

    def record(repo: str, number: int) -> None:
        key = (repo.lower(), number)
        if key not in found:
            found[key] = (repo, number)

    def scan_text(text: str) -> None:
        # Mask scheme-less URLs first, so a URL nested in their query string is ignored too.
        text = _SCHEMELESS_URL_RE.sub(" ", text)
        masked_parts: list[str] = []
        last_end = 0
        for match in _URL_SPAN_RE.finditer(text):
            masked_parts.append(text[last_end : match.start()])
            masked_parts.append(" ")
            last_end = match.end()
            token = match.group(0).rstrip(".,;:!?)]}>\"'")
            try:
                parts = urlsplit(token)
            except ValueError:
                continue
            if parts.scheme.lower() not in {"http", "https"} or parts.netloc.lower() != "github.com":
                continue
            path_match = _GITHUB_PATH_RE.fullmatch(parts.path)
            if not path_match:
                continue
            repo = by_full.get(path_match.group(1).lower())
            num = _parse_ref_number(path_match.group(3))
            if repo and num is not None:
                record(repo, num)
        masked_parts.append(text[last_end:])
        non_url_text = "".join(masked_parts)

        for match in _FULL_REF_RE.finditer(non_url_text):
            repo = by_full.get(match.group(1).lower())
            num = _parse_ref_number(match.group(2))
            if repo and num is not None:
                record(repo, num)
        for match in _SHORT_REF_RE.finditer(non_url_text):
            repo = by_short.get(match.group(1).lower())
            num = _parse_ref_number(match.group(2))
            if repo and num is not None:
                record(repo, num)

    def walk(node) -> None:
        if isinstance(node, str):
            scan_text(node)
        elif isinstance(node, dict):
            raw_repo = node.get("repo")
            if isinstance(raw_repo, str) and (repo := by_full.get(raw_repo.lower())):
                for key in (
                    "issue",
                    "issue_number",
                    "pr",
                    "pr_number",
                    "pull",
                    "pull_number",
                    "number",
                ):
                    if (num := _parse_positive_int(node.get(key))) is not None:
                        record(repo, num)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    if isinstance(ask.get("source_ref"), str):
        raw_source_ref = ask["source_ref"]
        if raw_source_ref.startswith(("http://", "https://")):
            raw_source_ref = _GITHUB_URL_OWNER_SUFFIX_RE.sub(r"\1", raw_source_ref)
        scan_text(raw_source_ref)
    if ask.get("proof"):
        walk(ask["proof"])
    return list(found.values())


def _github_link_entry(lane: dict) -> dict | None:
    for entry in lane.get("links") or []:
        if isinstance(entry, dict) and entry.get("kind") == "github":
            return entry
    return None


def _lane_needs_github_refresh(lane: dict | None) -> bool:
    """Return True for a missing lane, or a closed legacy lane that lacks the completion fields.

    An open legacy lane cannot give evidence. The poller writes the fields when it syncs a close.
    """
    if lane is None:
        return True
    if lane.get("state") != "done" or lane.get("closed_at") is None:
        return False
    gh_link = _github_link_entry(lane)
    return gh_link is None or not gh_link.get("item_type")


def github_evidence_from_lane(lane: dict | None, repo: str, number: int) -> dict | None:
    """Build looks-done evidence only when the synced GitHub lane is genuinely completed or merged."""
    if not lane or lane.get("state") != "done" or lane.get("closed_at") is None:
        return None
    gh_link = _github_link_entry(lane)
    if not gh_link:
        return None
    item_type = gh_link.get("item_type")
    if item_type == "pull":
        if gh_link.get("merged") is not True:
            return None
        kind = "github_pr"
        reason = "merged"
        default_kind = "pull"
    elif item_type == "issue":
        if gh_link.get("closed_reason") != "completed":
            return None
        kind = "github_issue"
        reason = "completed"
        default_kind = "issues"
    else:
        return None
    raw_url = gh_link.get("url")
    url = raw_url if isinstance(raw_url, str) and raw_url else f"https://github.com/{repo}/{default_kind}/{number}"
    closed_at = lane.get("closed_at")
    return {
        "key": f"github:{repo.lower()}#{number}",
        "kind": kind,
        "ref": f"{repo}#{number}",
        "url": url,
        "title": lane.get("title") or f"{repo}#{number}",
        "closed_at": closed_at.isoformat() if isinstance(closed_at, datetime) else None,
        "reason": reason,
    }


def _same_closed_at(stored, fresh) -> bool:
    stored_dt = parse_timestamp(stored)
    fresh_dt = parse_timestamp(fresh)
    return stored_dt is not None and fresh_dt is not None and stored_dt == fresh_dt


def mark_token(ask: dict) -> str | None:
    """Bind Done/Still-open clicks to both the evidence key and the mark version."""
    looks_done_at = ask.get("looks_done_at")
    ev = ask.get("looks_done_evidence")
    if not looks_done_at or not isinstance(ev, dict):
        return None
    key = ev.get("key")
    if not isinstance(key, str) or not key:
        return None
    stamp = (
        looks_done_at.astimezone(UTC).isoformat()
        if isinstance(looks_done_at, datetime)
        else str(looks_done_at)
    )
    return f"{key}@{stamp}"


async def _resolve_owner_key(conn, ask: dict, owner_key: str | None = None) -> str | None:
    if owner_key:
        return owner_key
    if ask.get("owner_key"):
        return ask["owner_key"]
    owner_id = ask.get("owner_person_id")
    if owner_id is None:
        return None
    row = await one(conn, "SELECT key FROM people WHERE id=%s AND active", (owner_id,))
    return row["key"] if row else None


async def github_evidence_still_qualifies(conn, ask: dict) -> bool:
    """Under the ask lock, re-read the GitHub lane and require it still qualifies."""
    ev = ask.get("looks_done_evidence")
    if not ask.get("looks_done_at") or not isinstance(ev, dict):
        return False
    kind = ev.get("kind")
    if kind not in {"github_issue", "github_pr"}:
        return True
    key = ev.get("key")
    if not isinstance(key, str) or not key.startswith("github:"):
        return False
    ext_id = key[len("github:") :]
    repo, sep, raw_num = ext_id.rpartition("#")
    num = _parse_ref_number(raw_num) if sep else None
    if not repo or num is None:
        return False
    lane = await one(
        conn,
        # FOR SHARE waits for an uncommitted poller update and holds the lane until the answer commits.
        "SELECT * FROM lanes WHERE source='github' AND lower(external_id)=%s FOR SHARE",
        (ext_id.lower(),),
    )
    fresh = github_evidence_from_lane(lane, repo, num)
    return (
        fresh is not None
        and fresh["kind"] == kind
        and _same_closed_at(ev.get("closed_at"), fresh.get("closed_at"))
    )


async def evidence_still_qualifies(
    conn, ask: dict, *, owner_key: str | None = None
) -> bool:
    """Under the ask lock, re-validate both GitHub and saved-item looks-done evidence."""
    ev = ask.get("looks_done_evidence")
    if not ask.get("looks_done_at") or not isinstance(ev, dict):
        return False
    kind = ev.get("kind")
    if kind in {"github_issue", "github_pr"}:
        return await github_evidence_still_qualifies(conn, ask)
    if kind == "saved_item":
        ref = ev.get("ref")
        if not proof.saved_ref(ref):
            return False
        resolved_owner = await _resolve_owner_key(conn, ask, owner_key)
        return await _saved_team_item_for_owner(conn, ref, resolved_owner) is not None
    return False


def _miss_cache(ctx) -> dict[tuple[str, int], float]:
    cache = getattr(ctx, "_evidence_github_misses", None)
    if cache is None:
        cache = {}
        ctx._evidence_github_misses = cache
    return cache


def _attempt_cache(ctx) -> dict[tuple[str, int], float]:
    cache = getattr(ctx, "_evidence_github_attempts", None)
    if cache is None:
        cache = {}
        ctx._evidence_github_attempts = cache
    return cache


def _record_attempt(ctx, key: tuple[str, int]) -> None:
    attempts = _attempt_cache(ctx)
    prev = getattr(ctx, "_evidence_last_attempt_ts", 0.0)
    ts = max(time.monotonic(), prev + 1e-6)
    ctx._evidence_last_attempt_ts = ts
    attempts[key] = ts


async def _fetch_github_item(ctx, repo: str, number: int) -> dict | None:
    client = ctx.github_client
    if not client:
        return None
    misses = _miss_cache(ctx)
    key = (repo.lower(), number)
    _record_attempt(ctx, key)

    async def fetch():
        try:
            return await client.get_issue(repo, number)
        except GitHubError as exc:
            if exc.status in {404, 410}:
                return None
            raise

    try:
        item = await asyncio.wait_for(fetch(), timeout=_REMOTE_FETCH_TIMEOUT_SECONDS)
    except Exception:
        log.warning("Could not fetch GitHub item %s#%s for ask evidence", repo, number)
        misses[key] = time.monotonic()
        return None

    if item is None:
        misses[key] = time.monotonic()
        return None
    misses.pop(key, None)
    return item


def _resolve_github_evidence(
    refs: list[tuple[str, int]],
    dismissed: set[str],
    lanes_by_ext_id: dict[str, dict],
) -> dict | None:
    for repo, number in refs:
        evidence_key = f"github:{repo.lower()}#{number}"
        if evidence_key in dismissed:
            continue
        lane = lanes_by_ext_id.get(f"{repo.lower()}#{number}")
        evidence = github_evidence_from_lane(lane, repo, number)
        if evidence is not None:
            return evidence
    return None


async def _saved_team_item_for_owner(conn, ref: str, owner_key: str | None) -> dict | None:
    """Require a saved item to have team visibility and be readable by the active ask owner."""
    if not owner_key:
        return None
    owner = await one(conn, "SELECT id FROM people WHERE key=%s AND active", (owner_key,))
    if not owner:
        return None
    item = await items.get(conn, ref, principal=f"person:{owner_key}")
    if not item or item.get("visibility") != "team":
        return None
    return item


async def _resolve_saved_evidence(conn, ask: dict, dismissed: set[str]) -> dict | None:
    owner_key = ask.get("owner_key")
    target_ref = _normalize_saved_source_ref(ask.get("source_ref"))
    if not target_ref or not owner_key:
        return None
    orig = await one(
        conn, "SELECT id, source_at, created_at FROM items WHERE source_ref=%s", (target_ref,)
    )
    ask_created = ask["created_at"]
    orig_at = (orig["source_at"] or orig["created_at"]) if orig else None
    if orig and orig_at and orig_at > ask_created:
        after_at = orig_at
        after_id = orig["id"]
    else:
        after_at = ask_created
        after_id = None
    candidates = await items.referencing_saved(
        conn,
        target_ref,
        principal=f"person:{owner_key}",
        after_at=after_at,
        after_id=after_id,
    )
    for candidate in candidates:
        key = candidate["source_ref"]
        if key in dismissed:
            continue
        if not await _saved_team_item_for_owner(conn, key, owner_key):
            continue
        when = candidate.get("source_at") or candidate.get("created_at")
        return {
            "key": key,
            "kind": "saved_item",
            "ref": key,
            "source_ref": target_ref,
            "title": candidate.get("title") or key,
            "created_at": when.isoformat() if isinstance(when, datetime) else None,
        }
    return None


async def _current_evidence_still_valid(
    ctx,
    ask: dict,
    refs: list[tuple[str, int]],
    dismissed: set[str],
    lanes_by_ext_id: dict[str, dict],
) -> bool:
    ev = ask.get("looks_done_evidence")
    if not ask.get("looks_done_at") or not isinstance(ev, dict):
        return False
    key = ev.get("key")
    if not isinstance(key, str) or not key or key in dismissed:
        return False
    kind = ev.get("kind")
    if kind in {"github_issue", "github_pr"}:
        for repo, number in refs:
            if f"github:{repo.lower()}#{number}" == key:
                lane = lanes_by_ext_id.get(f"{repo.lower()}#{number}")
                fresh = github_evidence_from_lane(lane, repo, number)
                return (
                    fresh is not None
                    and fresh["kind"] == kind
                    and _same_closed_at(ev.get("closed_at"), fresh.get("closed_at"))
                )
        return False
    if kind == "saved_item":
        ref = ev.get("ref")
        target_ref = _normalize_saved_source_ref(ask.get("source_ref"))
        if not target_ref or not proof.saved_ref(ref):
            return False
        async with ctx.pool.connection() as conn:
            return await _saved_team_item_for_owner(conn, ref, ask.get("owner_key")) is not None
    return False


async def _batch_load_github_lanes(ctx, ext_ids: list[str]) -> dict[str, dict]:
    if not ext_ids:
        return {}
    async with ctx.pool.connection() as conn:
        rows = await all_rows(
            conn,
            "SELECT * FROM lanes WHERE source='github' AND lower(external_id) = ANY(%s)",
            (ext_ids,),
        )
    return {row["external_id"].lower(): row for row in rows}


async def _prefetch_github_lanes(
    ctx,
    candidates: list[dict],
    refs_by_ask: dict[int, list[tuple[str, int]]],
    lanes_by_ext_id: dict[str, dict],
    failed_extract: set[int],
) -> None:
    """Fetch missing or legacy GitHub lanes ordered by oldest last attempt (never-tried first)."""
    if ctx.github_client is None:
        return
    misses = _miss_cache(ctx)
    attempts = _attempt_cache(ctx)
    now = time.monotonic()

    to_fetch: dict[tuple[str, int], tuple[str, int, int]] = {}
    order = 0
    for ask in candidates:
        ask_id = ask["id"]
        if ask_id in failed_extract:
            continue
        refs = refs_by_ask.get(ask_id, [])
        if not refs:
            continue
        try:
            dismissed = set(ask.get("looks_done_dismissed") or [])
            if ask.get("looks_done_at") is not None:
                if await _current_evidence_still_valid(ctx, ask, refs, dismissed, lanes_by_ext_id):
                    continue
            active_refs = [
                (repo, number)
                for repo, number in refs
                if f"github:{repo.lower()}#{number}" not in dismissed
            ]
            if any(
                github_evidence_from_lane(lanes_by_ext_id.get(f"{repo.lower()}#{number}"), repo, number)
                is not None
                for repo, number in active_refs
            ):
                continue
            for repo, number in active_refs:
                ext_id = f"{repo.lower()}#{number}"
                if not _lane_needs_github_refresh(lanes_by_ext_id.get(ext_id)):
                    continue
                key = (repo.lower(), number)
                if key in to_fetch:
                    continue
                if (last_miss := misses.get(key)) is not None and now - last_miss < _MISS_TTL_SECONDS:
                    continue
                to_fetch[key] = (repo, number, order)
                order += 1
        except Exception:
            log.error("Could not prepare GitHub fetch candidates for ask %s", ask_id)

    ordered = sorted(
        to_fetch.items(),
        key=lambda kv: (attempts.get(kv[0], -1.0), kv[1][2]),
    )
    for _, (repo, number, _) in ordered[:_MAX_REMOTE_FETCHES_PER_PASS]:
        try:
            item = await _fetch_github_item(ctx, repo, number)
            if item is not None:
                async with ctx.pool.connection() as conn:
                    await github_ledger.lock_repository(conn, repo.lower())
                    lane = await github_ledger.backfill_or_sync_item(
                        conn, repo, item, ctx.workspace.config.github.label_map
                    )
                if lane is not None:
                    lanes_by_ext_id[f"{repo.lower()}#{number}"] = lane
                    if _lane_needs_github_refresh(lane):
                        # The snapshot disagreed with the lane. Wait for the poller.
                        misses[(repo.lower(), number)] = time.monotonic()
        except Exception:
            log.warning("Could not sync GitHub item %s#%s for ask evidence", repo, number)


async def _check_one_ask(
    ctx,
    ask: dict,
    refs: list[tuple[str, int]],
    lanes_by_ext_id: dict[str, dict],
) -> int:
    dismissed = set(ask.get("looks_done_dismissed") or [])
    if ask.get("looks_done_at") is not None:
        if await _current_evidence_still_valid(ctx, ask, refs, dismissed, lanes_by_ext_id):
            return 0
        current_key = (
            ask["looks_done_evidence"].get("key")
            if isinstance(ask.get("looks_done_evidence"), dict)
            else None
        )
        replacement = _resolve_github_evidence(refs, dismissed, lanes_by_ext_id)
        if replacement is None:
            async with ctx.pool.connection() as conn:
                replacement = await _resolve_saved_evidence(conn, ask, dismissed)
        async with ctx.pool.connection() as conn:
            if replacement is not None:
                updated = await asks.mark_looks_done(
                    conn,
                    ask["id"],
                    replacement,
                    owner_person_id=ask["owner_person_id"],
                    replace_key=current_key,
                )
                return 1 if updated else 0
            await asks.clear_looks_done(conn, ask["id"], expected_key=current_key)
        return 0

    evidence = _resolve_github_evidence(refs, dismissed, lanes_by_ext_id)
    if evidence is None:
        async with ctx.pool.connection() as conn:
            evidence = await _resolve_saved_evidence(conn, ask, dismissed)
    if evidence is None:
        return 0
    async with ctx.pool.connection() as conn:
        updated = await asks.mark_looks_done(
            conn,
            ask["id"],
            evidence,
            owner_person_id=ask["owner_person_id"],
        )
        return 1 if updated else 0


async def check_done_evidence(ctx) -> int:
    """Mark open asks with no lane as looking done, and clear marks whose evidence reopened."""
    configured_repos = list(ctx.workspace.config.github.repositories)
    async with ctx.pool.connection() as conn:
        candidates = await workflow.open_no_lane_asks(conn)
    if not candidates:
        ctx._evidence_pass_completed = True
        return 0

    refs_by_ask: dict[int, list[tuple[str, int]]] = {}
    all_ext_ids: set[str] = set()
    failed_extract: set[int] = set()
    for ask in candidates:
        try:
            refs = extract_github_refs(ask, configured_repos)
            refs_by_ask[ask["id"]] = refs
            for repo, number in refs:
                all_ext_ids.add(f"{repo.lower()}#{number}")
        except Exception:
            failed_extract.add(ask["id"])
            log.error("Could not check completion evidence for ask %s", ask.get("id"))

    lanes_by_ext_id = await _batch_load_github_lanes(ctx, sorted(all_ext_ids))
    await _prefetch_github_lanes(ctx, candidates, refs_by_ask, lanes_by_ext_id, failed_extract)
    marked = 0
    for ask in candidates:
        if ask["id"] in failed_extract:
            continue
        try:
            marked += await _check_one_ask(
                ctx, ask, refs_by_ask.get(ask["id"], []), lanes_by_ext_id
            )
        except Exception:
            log.error("Could not check completion evidence for ask %s", ask.get("id"))
    ctx._evidence_pass_completed = True
    return marked


def done_answer_text(ask: dict) -> str:
    """Build the person's answer text when confirming an ask as done."""
    ev = ask.get("looks_done_evidence")
    if isinstance(ev, dict):
        if ev.get("kind") == "saved_item":
            ref = ev.get("ref") or ""
            title = (ev.get("title") or "").strip()
            if ref and title and title != ref:
                return f"Done — evidence: {ref} — {title}"
            if ref:
                return f"Done — evidence: {ref}"
        if ev.get("url"):
            return f"Done — evidence: {ev['url']}"
        if ev.get("ref"):
            return f"Done — evidence: {ev['ref']}"
    return "Done"


def parse_timestamp(value: str | datetime | None) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def format_utc(value: str | datetime | None) -> str:
    parsed = parse_timestamp(value)
    if not parsed:
        return ""
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def evidence_short(ev: dict | None) -> str:
    """Short plain-text summary for ask lists."""
    if not isinstance(ev, dict):
        return ""
    if ev.get("kind") == "saved_item":
        ref = str(ev.get("ref") or "")
        title = str(ev.get("title") or "").strip()
        if ref and title and title != ref:
            return f"{ref} — {title}"
        return ref
    if ev.get("url"):
        return str(ev["url"])
    if ev.get("ref"):
        return str(ev["ref"])
    return ""

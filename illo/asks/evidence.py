"""Detect completion evidence for open asks with no lane."""

import logging
import re
import time
from datetime import UTC, datetime

from illo.asks import proof
from illo.connectors.github_client import GitHubError
from illo.db import one
from illo.ledger import ask_workflow as workflow
from illo.ledger import asks, items
from illo.ledger import github as github_ledger

log = logging.getLogger(__name__)

_GITHUB_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9]\d*)(?:[/#?]|$|\b)"
)
_FULL_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[#:]([1-9]\d*)(?!\d)"
)
_SHORT_REF_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+)#([1-9]\d*)(?!\d)")
_RESERVED_PREFIXES = frozenset({"saved", "ask", "board", "lane", "task"})
_MISS_TTL_SECONDS = 300.0


def _repo_lookup(configured_repos: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    by_full = {repo.lower(): repo for repo in configured_repos if "/" in repo}
    short_counts: dict[str, list[str]] = {}
    for repo in by_full.values():
        short = repo.split("/", 1)[1].lower()
        if short not in _RESERVED_PREFIXES:
            short_counts.setdefault(short, []).append(repo)
    by_short = {short: repos[0] for short, repos in short_counts.items() if len(repos) == 1}
    return by_full, by_short


def _parse_positive_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[1-9]\d*", value.strip()):
        return int(value.strip())
    return None


def extract_github_refs(
    ask: dict, configured_repos: list[str]
) -> list[tuple[str, int, str | None]]:
    """Extract GitHub issue/PR references in configured repositories from source_ref and proof."""
    if not configured_repos:
        return []
    by_full, by_short = _repo_lookup(configured_repos)
    found: dict[tuple[str, int], tuple[str, int, str | None]] = {}

    def record(repo: str, number: int, kind_hint: str | None) -> None:
        key = (repo.lower(), number)
        existing = found.get(key)
        if existing is None:
            found[key] = (repo, number, kind_hint)
        elif existing[2] is None and kind_hint is not None:
            found[key] = (existing[0], number, kind_hint)

    def scan_text(text: str) -> None:
        for match in _GITHUB_URL_RE.finditer(text):
            repo = by_full.get(match.group(1).lower())
            if repo:
                kind = "pull" if match.group(2) == "pull" else "issue"
                record(repo, int(match.group(3)), kind)
        for match in _FULL_REF_RE.finditer(text):
            repo = by_full.get(match.group(1).lower())
            if repo:
                record(repo, int(match.group(2)), None)
        for match in _SHORT_REF_RE.finditer(text):
            repo = by_short.get(match.group(1).lower())
            if repo:
                record(repo, int(match.group(2)), None)

    def walk(node) -> None:
        if isinstance(node, str):
            scan_text(node)
        elif isinstance(node, dict):
            raw_repo = node.get("repo")
            if isinstance(raw_repo, str) and (repo := by_full.get(raw_repo.lower())):
                for key, kind in (
                    ("issue", "issue"),
                    ("issue_number", "issue"),
                    ("pr", "pull"),
                    ("pr_number", "pull"),
                    ("pull", "pull"),
                    ("pull_number", "pull"),
                    ("number", None),
                ):
                    if (num := _parse_positive_int(node.get(key))) is not None:
                        record(repo, num, kind)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    if isinstance(ask.get("source_ref"), str):
        scan_text(ask["source_ref"])
    if ask.get("proof"):
        walk(ask["proof"])
    return list(found.values())


def _github_lane_url(lane: dict, repo: str, number: int, kind_hint: str | None) -> str:
    for entry in lane.get("links") or []:
        if isinstance(entry, dict) and entry.get("kind") == "github" and isinstance(entry.get("url"), str):
            return entry["url"]
    default_kind = "pull" if kind_hint == "pull" else "issues"
    return f"https://github.com/{repo}/{default_kind}/{number}"


def github_evidence_from_lane(
    lane: dict | None, repo: str, number: int, kind_hint: str | None
) -> dict | None:
    """Build looks-done evidence only when the synced GitHub lane is completed or merged."""
    if not lane or lane.get("state") != "done":
        return None
    url = _github_lane_url(lane, repo, number, kind_hint)
    is_pr = "/pull/" in url or kind_hint == "pull"
    closed_at = lane.get("closed_at")
    return {
        "key": f"github:{repo.lower()}#{number}",
        "kind": "github_pr" if is_pr else "github_issue",
        "ref": f"{repo}#{number}",
        "url": url,
        "title": lane.get("title") or f"{repo}#{number}",
        "closed_at": closed_at.isoformat() if isinstance(closed_at, datetime) else None,
        "reason": "merged" if is_pr else "completed",
    }


def _miss_cache(ctx) -> dict[tuple[str, int], float]:
    cache = getattr(ctx, "_evidence_github_misses", None)
    if cache is None:
        cache = {}
        ctx._evidence_github_misses = cache
    return cache


async def _fetch_github_item(ctx, repo: str, number: int, kind_hint: str | None) -> dict | None:
    client = ctx.github_client
    if not client:
        return None
    cache = _miss_cache(ctx)
    key = (repo.lower(), number)
    now = time.monotonic()
    if (last_miss := cache.get(key)) is not None and now - last_miss < _MISS_TTL_SECONDS:
        return None

    async def safe_get_issue():
        try:
            return await client.get_issue(repo, number)
        except GitHubError as exc:
            if exc.status in {404, 410}:
                return None
            raise

    async def safe_get_pull():
        try:
            return await client.get_pull(repo, number)
        except GitHubError as exc:
            if exc.status in {404, 410}:
                return None
            raise

    try:
        item = None
        if kind_hint == "pull":
            item = await safe_get_pull()
            if item is None:
                item = await safe_get_issue()
        else:
            item = await safe_get_issue()
            if item is None:
                item = await safe_get_pull()
            elif "pull_request" in item and "merged" not in item:
                detail = await safe_get_pull()
                if detail:
                    item = {**item, **detail, "pull_request": item["pull_request"]}
    except Exception:
        log.warning("Could not fetch GitHub item %s#%s for ask evidence", repo, number)
        cache[key] = now
        return None

    if item is None:
        cache[key] = now
        return None
    cache.pop(key, None)
    return item


async def _resolve_github_evidence(
    ctx, ask: dict, configured_repos: list[str], dismissed: set[str]
) -> dict | None:
    refs = extract_github_refs(ask, configured_repos)
    if not refs:
        return None
    for repo, number, kind_hint in refs:
        evidence_key = f"github:{repo.lower()}#{number}"
        if evidence_key in dismissed:
            continue
        async with ctx.pool.connection() as conn:
            lane = await one(
                conn,
                "SELECT * FROM lanes WHERE source='github' AND lower(external_id)=%s LIMIT 1",
                (f"{repo.lower()}#{number}",),
            )
        if lane is None and ctx.github_client is not None:
            item = await _fetch_github_item(ctx, repo, number, kind_hint)
            if item is not None:
                async with ctx.pool.connection() as conn:
                    await github_ledger.lock_repository(conn, repo.lower())
                    lane = await github_ledger.sync_item(
                        conn, repo, item, ctx.workspace.config.github.label_map
                    )
        evidence = github_evidence_from_lane(lane, repo, number, kind_hint)
        if evidence is not None:
            return evidence
    return None


def _first_item_url(links: list | None) -> str | None:
    from illo.tasks.pages.markdown import safe_url

    for entry in links or []:
        raw = entry.get("url") if isinstance(entry, dict) else entry
        if isinstance(raw, str) and safe_url(raw):
            return raw
    return None


async def _resolve_saved_evidence(conn, ask: dict, dismissed: set[str]) -> dict | None:
    target_ref = ask.get("source_ref")
    owner_key = ask.get("owner_key")
    if not proof.saved_ref(target_ref) or not owner_key:
        return None
    orig = await one(
        conn, "SELECT id, source_at, created_at FROM items WHERE source_ref=%s", (target_ref,)
    )
    after_at = (orig["source_at"] or orig["created_at"]) if orig else ask["created_at"]
    after_id = orig["id"] if orig else None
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
        when = candidate.get("source_at") or candidate.get("created_at")
        url = _first_item_url(candidate.get("links"))
        return {
            "key": key,
            "kind": "saved_item",
            "ref": key,
            "source_ref": target_ref,
            "title": candidate.get("title") or key,
            **({"url": url} if url else {}),
            "created_at": when.isoformat() if isinstance(when, datetime) else None,
        }
    return None


async def check_done_evidence(ctx) -> int:
    """Mark open asks with no lane as looking done when GitHub or saved-item evidence exists."""
    configured_repos = list(ctx.workspace.config.github.repositories)
    async with ctx.pool.connection() as conn:
        candidates = await workflow.open_no_lane_asks(conn)
    marked = 0
    for ask in candidates:
        dismissed = set(ask.get("looks_done_dismissed") or [])
        evidence = await _resolve_github_evidence(ctx, ask, configured_repos, dismissed)
        if evidence is None:
            async with ctx.pool.connection() as conn:
                evidence = await _resolve_saved_evidence(conn, ask, dismissed)
        if evidence is None:
            continue
        async with ctx.pool.connection() as conn:
            updated = await asks.mark_looks_done(conn, ask["id"], evidence)
            if updated:
                marked += 1
    return marked


def done_answer_text(ask: dict) -> str:
    """Build the person's answer text when confirming an ask as done."""
    ev = ask.get("looks_done_evidence")
    if isinstance(ev, dict):
        if ev.get("url"):
            if ev.get("kind") == "saved_item" and ev.get("ref"):
                return f"Done — evidence: {ev['ref']} ({ev['url']})"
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
    if ev.get("url"):
        return str(ev["url"])
    if ev.get("ref"):
        return str(ev["ref"])
    return ""

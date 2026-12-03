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

_URL_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s<>\"'()\[\]{}]+")
_GITHUB_PATH_RE = re.compile(
    r"/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(issues|pull)/([1-9]\d*)(?:/.*)?"
)
_FULL_REF_RE = re.compile(
    r"(?<![\w/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)[#:]([1-9]\d*)(?!\w)"
)
_SHORT_REF_RE = re.compile(r"(?<![\w/.-])([A-Za-z0-9_.-]+)#([1-9]\d*)(?!\w)")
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


def _strip_owner_suffix(source_ref: str, owner_key: str | None) -> str:
    if owner_key:
        suffix = f":{owner_key}"
        if source_ref.endswith(suffix):
            return source_ref[: -len(suffix)]
    return source_ref


def _normalize_saved_source_ref(source_ref: str | None, owner_key: str | None) -> str | None:
    if not isinstance(source_ref, str) or not source_ref:
        return None
    candidate = source_ref
    if not proof.saved_ref(candidate):
        stripped = _strip_owner_suffix(candidate, owner_key)
        if not proof.saved_ref(stripped):
            return None
        candidate = stripped
    return candidate if _parse_ref_number(candidate[6:]) is not None else None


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
        masked_parts: list[str] = []
        last_end = 0
        for match in _URL_TOKEN_RE.finditer(text):
            masked_parts.append(text[last_end : match.start()])
            masked_parts.append(" ")
            last_end = match.end()
            token = match.group(0).rstrip(".,;:!?")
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
                kind = "pull" if path_match.group(2) == "pull" else "issue"
                record(repo, num, kind)
        masked_parts.append(text[last_end:])
        non_url_text = "".join(masked_parts)

        for match in _FULL_REF_RE.finditer(non_url_text):
            repo = by_full.get(match.group(1).lower())
            num = _parse_ref_number(match.group(2))
            if repo and num is not None:
                record(repo, num, None)
        for match in _SHORT_REF_RE.finditer(non_url_text):
            repo = by_short.get(match.group(1).lower())
            num = _parse_ref_number(match.group(2))
            if repo and num is not None:
                record(repo, num, None)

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
        raw_source_ref = ask["source_ref"]
        if raw_source_ref.startswith(("http://", "https://")):
            raw_source_ref = _strip_owner_suffix(raw_source_ref, ask.get("owner_key"))
        scan_text(raw_source_ref)
    if ask.get("proof"):
        walk(ask["proof"])
    return list(found.values())


def _github_link_entry(lane: dict) -> dict | None:
    for entry in lane.get("links") or []:
        if isinstance(entry, dict) and entry.get("kind") == "github":
            return entry
    return None


def github_evidence_from_lane(lane: dict | None, repo: str, number: int) -> dict | None:
    """Build looks-done evidence only when the synced GitHub lane is genuinely completed or merged."""
    if not lane or lane.get("closed_at") is None:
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


def _miss_cache(ctx) -> dict[tuple[str, int], float]:
    cache = getattr(ctx, "_evidence_github_misses", None)
    if cache is None:
        cache = {}
        ctx._evidence_github_misses = cache
    return cache


async def _fetch_github_item(
    ctx,
    repo: str,
    number: int,
    kind_hint: str | None,
    *,
    remote_budget: dict[str, int],
) -> dict | None:
    client = ctx.github_client
    if not client:
        return None
    cache = _miss_cache(ctx)
    key = (repo.lower(), number)
    now = time.monotonic()
    if (last_miss := cache.get(key)) is not None and now - last_miss < _MISS_TTL_SECONDS:
        return None
    if remote_budget["remaining"] <= 0:
        return None
    remote_budget["remaining"] -= 1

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

    async def fetch():
        if kind_hint == "pull":
            result = await safe_get_pull()
            if result is None:
                result = await safe_get_issue()
            return result
        result = await safe_get_issue()
        if result is None:
            return await safe_get_pull()
        if "pull_request" in result and "merged" not in result:
            detail = await safe_get_pull()
            if detail:
                return {**result, **detail, "pull_request": result["pull_request"]}
        return result

    try:
        item = await asyncio.wait_for(fetch(), timeout=_REMOTE_FETCH_TIMEOUT_SECONDS)
    except Exception:
        log.warning("Could not fetch GitHub item %s#%s for ask evidence", repo, number)
        cache[key] = now
        return None

    if item is None:
        cache[key] = now
        return None
    cache.pop(key, None)
    return item


async def _lane_for_ref(
    ctx,
    repo: str,
    number: int,
    kind_hint: str | None,
    lanes_by_ext_id: dict[str, dict],
    remote_budget: dict[str, int],
    *,
    allow_remote: bool = True,
) -> dict | None:
    ext_id = f"{repo.lower()}#{number}"
    lane = lanes_by_ext_id.get(ext_id)
    if lane is None and allow_remote and ctx.github_client is not None:
        item = await _fetch_github_item(ctx, repo, number, kind_hint, remote_budget=remote_budget)
        if item is not None:
            async with ctx.pool.connection() as conn:
                await github_ledger.lock_repository(conn, repo.lower())
                lane = await github_ledger.sync_item(
                    conn, repo, item, ctx.workspace.config.github.label_map
                )
            if lane is not None:
                lanes_by_ext_id[ext_id] = lane
    return lane


async def _resolve_github_evidence(
    ctx,
    refs: list[tuple[str, int, str | None]],
    dismissed: set[str],
    lanes_by_ext_id: dict[str, dict],
    remote_budget: dict[str, int],
) -> dict | None:
    for repo, number, kind_hint in refs:
        evidence_key = f"github:{repo.lower()}#{number}"
        if evidence_key in dismissed:
            continue
        lane = await _lane_for_ref(ctx, repo, number, kind_hint, lanes_by_ext_id, remote_budget)
        evidence = github_evidence_from_lane(lane, repo, number)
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


async def _saved_visible_to_participants(conn, ref: str, ask: dict) -> dict | None:
    """Require a saved item to be visible to the owner AND requester (when present)."""
    owner_key = ask.get("owner_key")
    if not owner_key:
        return None
    owner_principal = f"person:{owner_key}"
    owner_item = await items.get(conn, ref, principal=owner_principal)
    if not owner_item:
        return None
    if ask.get("requester_person_id") is not None:
        requester_key = ask.get("requester_key")
        requester_principal = f"person:{requester_key}" if requester_key else "team"
        if requester_principal != owner_principal:
            if not await items.get(conn, ref, principal=requester_principal):
                return None
    return owner_item


async def _resolve_saved_evidence(conn, ask: dict, dismissed: set[str]) -> dict | None:
    owner_key = ask.get("owner_key")
    target_ref = _normalize_saved_source_ref(ask.get("source_ref"), owner_key)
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
        if not await _saved_visible_to_participants(conn, key, ask):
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


async def _current_evidence_still_valid(
    ctx,
    ask: dict,
    refs: list[tuple[str, int, str | None]],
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
        for repo, number, _ in refs:
            if f"github:{repo.lower()}#{number}" == key:
                lane = lanes_by_ext_id.get(f"{repo.lower()}#{number}")
                fresh = github_evidence_from_lane(lane, repo, number)
                return fresh is not None and fresh["kind"] == kind
        return False
    if kind == "saved_item":
        ref = ev.get("ref")
        target_ref = _normalize_saved_source_ref(ask.get("source_ref"), ask.get("owner_key"))
        if not target_ref or not proof.saved_ref(ref):
            return False
        async with ctx.pool.connection() as conn:
            return await _saved_visible_to_participants(conn, ref, ask) is not None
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


async def _check_one_ask(
    ctx,
    ask: dict,
    refs: list[tuple[str, int, str | None]],
    lanes_by_ext_id: dict[str, dict],
    remote_budget: dict[str, int],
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
        replacement = await _resolve_github_evidence(
            ctx, refs, dismissed, lanes_by_ext_id, remote_budget
        )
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

    evidence = await _resolve_github_evidence(ctx, refs, dismissed, lanes_by_ext_id, remote_budget)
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
        return 0

    refs_by_ask: dict[int, list[tuple[str, int, str | None]]] = {}
    all_ext_ids: set[str] = set()
    failed_extract: set[int] = set()
    for ask in candidates:
        try:
            refs = extract_github_refs(ask, configured_repos)
            refs_by_ask[ask["id"]] = refs
            for repo, number, _ in refs:
                all_ext_ids.add(f"{repo.lower()}#{number}")
        except Exception:
            failed_extract.add(ask["id"])
            log.error("Could not check completion evidence for ask %s", ask.get("id"))

    lanes_by_ext_id = await _batch_load_github_lanes(ctx, sorted(all_ext_ids))
    remote_budget = {"remaining": _MAX_REMOTE_FETCHES_PER_PASS}
    marked = 0
    for ask in candidates:
        if ask["id"] in failed_extract:
            continue
        try:
            marked += await _check_one_ask(
                ctx, ask, refs_by_ask.get(ask["id"], []), lanes_by_ext_id, remote_budget
            )
        except Exception:
            log.error("Could not check completion evidence for ask %s", ask.get("id"))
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

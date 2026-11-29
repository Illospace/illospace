"""The three authority checks. Profiles are explicit data, never prompt text."""

from dataclasses import dataclass
from typing import Literal

from illo.brain.profiles import GRANT_PROFILE_NAMES, PROFILES
from illo.brain.profiles import PROFILE_NAMES as PROFILE_NAMES

# Canonical set of active tool-grant profile names (kept exported for tests).
GRANT_PROFILES = GRANT_PROFILE_NAMES


@dataclass(frozen=True)
class Decision:
    outcome: Literal["allow", "draft", "deny"]
    reason: str


def effective_profile(run: dict) -> str:
    """Taint and outsider status always narrow the grant, whatever the first profile was."""
    if run["profile"] in {"board_coordinator", "comms_review"}:
        return run["profile"]
    if run["principal"] == "outsider":
        return "outsider"
    return "tainted" if run["tainted"] else run["profile"]


DREAM_TOOLS = frozenset(
    {
        "dream_snapshot",
        "dream_read_file",
        "dream_write_file",
        "dream_delete_note",
        "dream_record_reflection",
    }
)
DREAM_WRITE_TOOLS = frozenset({"dream_write_file", "dream_delete_note", "dream_record_reflection"})


def in_grant(run: dict, tool) -> bool:
    """A tool is in the grant when the profile spec and the tool's explicit `profiles` allow it."""
    if tool.name in DREAM_TOOLS:
        return run.get("deep_kind") == "dream" and not run.get("tainted") and run.get("principal") == "team"
    if run.get("deep_kind"):
        if tool.name == "page_write" and run["deep_kind"] == "check":
            return True
        if tool.name == "wait_result":
            return run["deep_kind"] == "check"
        if tool.name == "deep_start":
            return False
        if tool.name in {"shell", "web_fetch", "findings_list", "finding_add"}:
            if tool.name == "web_fetch":
                return run["deep_kind"] not in {"brief", "dream"}
            return tool.name not in {"findings_list", "finding_add"} or run["deep_kind"] == "scout"
        if tool.name in {"connectors_list", "connectors_call", "aws_read", "drive_shared_search", "drive_shared_get"} and tool.risk == "read":
            return run["deep_kind"] != "dream"
        if tool.name in {"web_read_public_page", "brief_settings"} or tool.family in {"connect", "connectors", "memory"}:
            return False
        if tool.risk != "read":
            return tool.family == "tasks" and run["deep_kind"] == "request"
    profile = effective_profile(run)
    spec = PROFILES.get(profile)
    if spec is None or spec.zero_tools:
        return False
    # Closed allowlists (tainted, comms_review) cap the grant even if a tool lists the profile.
    if spec.closed_tool_grant is not None and tool.name not in spec.closed_tool_grant:
        return False
    if not run.get("deep_kind") and run.get("event_channel") in {"digest", "team_digest"}:
        allowed = "team_snapshot" if run["principal"] == "team" else "digest_snapshot"
        if tool.name != allowed:
            return False
    profiles = getattr(tool, "profiles", None)
    return profiles is not None and profile in profiles


def scope(run: dict, tool) -> Decision:
    """Check 1: a registered tool must be in the run grant."""
    deep = run.get("deep_kind")
    if tool.name in {"web_fetch", "web_read_public_page"} and run.get("customer_read"):
        return Decision("deny", "This run read customer data. The web is closed for this run.")
    if tool.name == "deep_start" and (run.get("outside_read") or run.get("web_read")):
        return Decision("deny", "Deep work needs a team request that has not read outside text.")
    if deep and (run["tainted"] or run["principal"] == "outsider"):
        return Decision("deny", "A deep run needs team authority.")
    # These results propose a card for a person, a reminder, or one bounded restart.
    # Like a finding, a wait result can use facts from an outside read.
    if (
        deep
        and tool.risk != "read"
        and tool.name not in {"finding_add", "wait_result"}
        and not (tool.name == "page_write" and deep == "check")
        and not (tool.name in DREAM_WRITE_TOOLS and deep == "dream")
    ):
        if not (tool.family == "tasks" and deep == "request"):
            return Decision("deny", "A deep run only reads. Put the proposal in your answer.")
        if run.get("web_read"):
            return Decision("deny", "This run read the web. Code refuses task writes after that. Put the proposal in your answer.")
    if deep and tool.name in {"web_fetch", "web_read_public_page"}:
        if deep in {"brief", "dream"}:
            return Decision("deny", "This run does not read the web.")
        if run.get("personal_read"):
            return Decision("deny", "This run read private data. Code refuses the web after that.")
    if not in_grant(run, tool):
        return Decision("deny", "The run grant does not include this tool")
    if tool.personal and (
        run["tainted"]
        or not run["principal"].startswith("person:")
        or run["profile"] != "person_dm"
    ):
        return Decision("deny", "A personal tool needs an untainted run of its owner")
    return Decision("allow", "The tool is in the run grant")


def destination(run: dict, tool, args: dict) -> Decision:
    """Check 2: personal data cannot leave its owner's destination without a draft."""
    target = tool.destination(args)
    if run["personal_read"] and tool.family == "connectors" and target.startswith("outside:") and not tool.personal:
        return Decision("deny", "This run read personal data, so it cannot call a connector.")
    if run.get("customer_read") and tool.family == "connectors" and target.startswith("outside:") and not tool.customer_data:
        return Decision("draft", "Customer data needs approval for this connector")
    if tool.personal and tool.family == "connectors":
        if tool.risk != "read":
            return Decision("draft", "Each personal connector write needs your approval")
        return Decision("allow", "The connector uses this person's own sign-in")
    if tool.risk == "read" and not target.startswith("outside:"):
        return Decision("allow", "The tool does not write")
    if not target or not (
        target == "ledger" or target.startswith(("person:", "channel:", "github:", "outside:"))
    ):
        return Decision("deny", "The tool has no valid destination")
    if run["personal_read"] and (
        getattr(tool, "team_visible", False) or target not in {run["principal"], "ledger"}
    ):
        return Decision("draft", "Personal data needs approval for this destination")
    return Decision("allow", "The destination is allowed")


def risk(run: dict, tool) -> Decision:
    """Check 3: outside messages need approval. Destructive tools do not exist."""
    if tool.risk == "send_outside":
        return Decision("draft", "A message to an outsider needs approval")
    if tool.risk not in {"read", "write_internal"}:
        return Decision("deny", "This risk is not allowed")
    return Decision("allow", "The risk is allowed")


def check(run: dict, tool, args: dict) -> Decision:
    """Return the strictest of the three checks."""
    first = scope(run, tool)
    if first.outcome == "deny":
        return first
    second = destination(run, tool, args)
    third = risk(run, tool)
    return next(
        (d for d in (second, third) if d.outcome == "deny"),
        next((d for d in (second, third) if d.outcome == "draft"), third),
    )

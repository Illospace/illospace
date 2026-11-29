"""The three authority checks. Profiles are explicit data, never prompt text."""

from dataclasses import dataclass
from typing import Literal

READ_TOOLS = frozenset(
    {
        "people_list",
        "people_get",
        "lanes_search",
        "lanes_get",
        "lanes_mine",
        "asks_list",
        "asks_get",
        "rules_list",
        "search_all",
        "search_get",
        "notes_search",
        "github_search_issues",
        "github_get_issue",
        "github_get_pull",
        "web_read_public_page",
    }
)
TICKET_TOOLS = frozenset(
    {
        "github_create_issue",
        "github_assign_issue",
        "github_comment_issue",
        "claims_take",
    }
)
PERSONAL_TOOLS = frozenset(
    {"mail_search", "mail_get", "calendar_list", "drive_search", "drive_get"}
)
INTERNAL_TOOLS = frozenset(
    {
        "asks_create",
        "asks_answer_with_rule",
        "rules_remove_mine",
        "slack_send_dm",
        "slack_post_channel",
        "slack_read_thread",
        "notes_propose",
        "note_save",
        "list_save",
        "note_forget",
        "connectors_list",
        "connectors_call",
        "email_draft",
    }
)
GRANT_PROFILES = {
    "board_coordinator": (READ_TOOLS - {"web_read_public_page"}) | {"slack_read_thread"},
    "person_dm": (READ_TOOLS | TICKET_TOOLS | PERSONAL_TOOLS | INTERNAL_TOOLS) - {"notes_propose"},
    "team_channel": READ_TOOLS | TICKET_TOOLS | {"asks_create", "slack_read_thread", "note_save", "list_save", "note_forget"},
    "tainted": frozenset({
        "github_search_issues", "github_get_issue", "github_create_issue", "claims_take",
        "web_read_public_page", "connectors_list", "connectors_call", "skills_get",
        "lists", "task_list", "task_get",
    }),
    "routine": READ_TOOLS | TICKET_TOOLS | {"asks_create", "slack_send_dm"},
    "agent_request": READ_TOOLS
    | TICKET_TOOLS
    | {
        "asks_create",
        "notes_propose",
        "note_save",
        "list_save",
        "note_forget",
        "slack_read_thread",
        "connectors_list",
        "connectors_call",
    },
}

PROFILE_NAMES = frozenset(GRANT_PROFILES) | {"outsider", "comms_review"}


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


def grant_names(run: dict) -> frozenset[str]:
    """The default grant by tool name. A tool with its own `profiles` does not use it."""
    profile = effective_profile(run)
    if profile == "comms_review":
        return frozenset()
    if profile == "outsider":
        return frozenset({"web_read_public_page"})
    return frozenset(GRANT_PROFILES.get(profile, ()))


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
    """A tool is in the grant when it names the profile, or when the default data names the tool.

    A tool family states `profiles` on its own tools, so two builders never edit one list.
    """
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
    # Quarantined Auto Mode review runs get zero tools.
    if effective_profile(run) == "comms_review":
        return False
    # Outside text has one closed grant, including tools with explicit profiles.
    if effective_profile(run) == "tainted" and tool.name not in GRANT_PROFILES["tainted"]:
        return False
    if not run.get("deep_kind") and run.get("event_channel") in {"digest", "team_digest"}:
        allowed = "team_snapshot" if run["principal"] == "team" else "digest_snapshot"
        if tool.name != allowed:
            return False
    profiles = getattr(tool, "profiles", None)
    if profiles is not None:
        return effective_profile(run) in profiles
    return tool.name in grant_names(run)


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

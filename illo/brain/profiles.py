"""Single declarative registry of Illo run profiles and run kinds.

Every profile's prompt shape, rule visibility, memory visibility, and tool-grant
boundaries live here instead of drifting across prompts, checks, and routes.
"""

from dataclasses import dataclass
from typing import Literal

RulesMode = Literal["all", "profile_only", "outsider_only", "none"]
MemoryMode = Literal["full", "lists_only", "none"]

# Closed grant allowlists: outside/untrusted runs can never acquire extra tools
# even when a tool family declares explicit profiles.
TAINTED_TOOLS = frozenset(
    {
        "github_search_issues",
        "github_get_issue",
        "github_create_issue",
        "claims_take",
        "web_read_public_page",
        "connectors_list",
        "connectors_call",
        "skills_get",
        "lists",
        "task_list",
        "task_get",
    }
)
OUTSIDER_TOOLS = frozenset({"web_read_public_page"})


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    prompt_file: str
    standalone_prompt: bool = False
    slack_format: bool = False
    rules_mode: RulesMode = "all"
    include_skills: bool = True
    include_github_repos: bool = True
    memory_mode: MemoryMode = "none"
    zero_tools: bool = False
    closed_tool_grant: frozenset[str] | None = None


@dataclass(frozen=True)
class RunKindSpec:
    kind: str
    sends_refresh_notice: bool = True
    raises_failure: bool = False


PROFILES: dict[str, ProfileSpec] = {
    "person_dm": ProfileSpec(
        name="person_dm",
        prompt_file="person_dm",
        slack_format=True,
        memory_mode="full",
    ),
    "team_channel": ProfileSpec(
        name="team_channel",
        prompt_file="team_channel",
        slack_format=True,
        memory_mode="full",
    ),
    "tainted": ProfileSpec(
        name="tainted",
        prompt_file="tainted",
        memory_mode="lists_only",
        closed_tool_grant=TAINTED_TOOLS,
    ),
    "routine": ProfileSpec(
        name="routine",
        prompt_file="routine",
        slack_format=True,
    ),
    "agent_request": ProfileSpec(
        name="agent_request",
        prompt_file="agent_request",
        memory_mode="full",
    ),
    "digest": ProfileSpec(
        name="digest",
        prompt_file="digest",
        rules_mode="profile_only",
        include_skills=False,
        include_github_repos=False,
    ),
    "team_digest": ProfileSpec(
        name="team_digest",
        prompt_file="team_digest",
        rules_mode="profile_only",
        include_skills=False,
        include_github_repos=False,
    ),
    "board_coordinator": ProfileSpec(
        name="board_coordinator",
        prompt_file="board_coordinator",
        standalone_prompt=True,
        rules_mode="profile_only",
        include_skills=False,
        include_github_repos=False,
    ),
    "outsider": ProfileSpec(
        name="outsider",
        prompt_file="outsider",
        rules_mode="outsider_only",
        include_skills=False,
        include_github_repos=False,
    ),
    "comms_review": ProfileSpec(
        name="comms_review",
        prompt_file="comms_review",
        standalone_prompt=True,
        rules_mode="none",
        include_skills=False,
        include_github_repos=False,
        zero_tools=True,
        closed_tool_grant=frozenset(),
    ),
    "deep": ProfileSpec(
        name="deep",
        prompt_file="deep",
        memory_mode="full",
    ),
}

# Deep kinds that are internal/background logs and should not include Slack formatting rules.
NON_SLACK_DEEP_KINDS = frozenset({"dream", "check", "scout"})

# Profiles that can appear on a run's `profile` column and in tool `profiles` declarations.
GRANT_PROFILE_NAMES = frozenset(
    {
        "board_coordinator",
        "person_dm",
        "team_channel",
        "tainted",
        "routine",
        "agent_request",
    }
)
PROFILE_NAMES = GRANT_PROFILE_NAMES | {"outsider", "comms_review"}

RUN_KINDS: dict[str, RunKindSpec] = {
    "person_dm": RunKindSpec("person_dm"),
    "team_channel": RunKindSpec("team_channel"),
    "tainted": RunKindSpec("tainted"),
    "routine": RunKindSpec("routine"),
    "agent_request": RunKindSpec("agent_request"),
    "digest": RunKindSpec("digest", sends_refresh_notice=False, raises_failure=True),
    "deep": RunKindSpec("deep", sends_refresh_notice=False, raises_failure=True),
    "board_coordinator": RunKindSpec(
        "board_coordinator", sends_refresh_notice=False, raises_failure=True
    ),
}

"""Validate agent calls before they can change the ledger."""

import re
import unicodedata
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from illo.asks import proof
from illo.tasks.pages.schema import Block
from illo.tools.registry import Refusal

Source = Literal["t3", "claude-code", "codex", "github", "manual", "email"]
State = Literal[
    "open", "working", "waiting_person", "blocked", "review", "done", "failed", "unknown"
]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Submit(Arguments):
    message: str = Field(min_length=1)
    desired_outcome: str = ""
    origin: str | None = None
    parts: list[dict[str, Any] | str] = Field(default_factory=list)
    source: dict[str, Any] = Field(default_factory=dict)
    constraints: dict[str, Any] = Field(default_factory=dict)
    correlation: dict[str, Any] = Field(default_factory=dict)
    response: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, min_length=1)
    source_tool: str = "external"
    repo: str | None = None
    branch: str | None = None
    task_title: str | None = None
    files_touched: list[str] = Field(default_factory=list)
    session_id: str | None = None
    run_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class GetResult(Arguments):
    event_id: str | None = None
    submission_id: str | None = None
    result_id: str | None = None

    @model_validator(mode="after")
    def require_id(self):
        ids = {v for v in (self.event_id, self.submission_id, self.result_id) if v}
        if len(ids) != 1:
            raise ValueError("Give one event_id, submission_id, or result_id")
        return self


class Read(Arguments):
    capability: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class Search(Arguments):
    query: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list)
    kinds: list[str] = Field(default_factory=list)
    limit: int = 10


class GetKnowledge(Arguments):
    source_ref: str | None = None
    ref: str | None = None
    id: str | int | None = None


class ProgressStep(Arguments):
    text: str = Field(max_length=120)
    state: Literal["done", "now", "todo"]


class Progress(Arguments):
    steps: list[ProgressStep] | None = Field(default=None, max_length=12)
    steps_total: int | None = Field(default=None, ge=0, le=100000)
    steps_done: int | None = Field(default=None, ge=0, le=100000)
    now: Literal["reads", "tests", "saves", "pull", "command", "changes", "thinks",
                 "writes", "searches", "tool", "helper", "waits"] | None = None
    files_changed: int | None = Field(default=None, ge=0, le=100000)


class Lane(Arguments):
    progress: Progress | None = None
    task: int | None = Field(default=None, ge=1)
    source: Source
    external_id: str = Field(min_length=1)
    title: str | None = None
    state: State = "unknown"
    summary: str = ""
    links: list[Any] = Field(default_factory=list)
    repo: str | None = None
    machine: str | None = None
    owner: str | None = None
    event: str | None = None
    end_summary: str | None = None
    is_step: bool = False
    parent_ref: str | None = None
    visibility: Literal["team", "private"] = "team"


class Collector(Arguments):
    expected_every_s: float = Field(default=300, gt=0)
    label: str = Field(min_length=1, max_length=200)
    version: str = ""
    threads_seen: int = Field(default=0, ge=0)


class LaneReport(Lane):
    source: Source | None = None
    external_id: str | None = Field(default=None, min_length=1)
    lanes: list[Lane] | None = Field(default=None, max_length=1000)
    collector: Collector | None = None

    @model_validator(mode="after")
    def require_lane(self):
        if self.lanes is None and (not self.source or not self.external_id):
            raise ValueError("Give source and external_id, or lanes")
        if self.lanes is not None and (self.source or self.external_id):
            raise ValueError("Give one lane or a batch")
        return self


class LaneSearch(Arguments):
    query: str = ""
    state: State | Literal["stale"] | None = None
    owner: str | None = None
    limit: int = Field(default=20, ge=1, le=50)


class LaneRef(Arguments):
    source: Source
    external_id: str = Field(min_length=1)


class Option(Arguments):
    id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    detail: str = ""


def check_ask_text(value: str) -> None:
    """Refuse hidden format controls before an ask can reach a card."""
    if any(unicodedata.category(char) == "Cf" for char in value):
        raise Refusal("Ask text cannot contain a format control")


class AskCreate(Arguments):
    lane: LaneRef | None = None
    kind: Literal["decision", "action", "review", "reminder"] = "decision"
    question: str = Field(min_length=1, max_length=240)
    options: list[Option] = Field(min_length=2, max_length=5)
    recommended: str | None = None
    proof: dict[str, Any] = Field(default_factory=dict)
    blocks: list[Block] = Field(default_factory=list, max_length=12)
    owner: str | None = None
    owners: list[str] | None = Field(default=None, min_length=1, max_length=20)
    share_saved: bool = False
    due_at: str | None = None
    expires_at: str | None = None
    source_ref: str | None = Field(default=None, min_length=1)

    @field_validator("question", mode="before")
    @classmethod
    def one_sentence(cls, value):
        if not isinstance(value, str):
            return value
        if not value.strip() or len(value.strip()) > 240 or "\n" in value.strip() or len(re.findall(r"[.!?](?:\s+|$)", value.strip())) > 1:
            raise Refusal("The question is one short sentence, 240 characters at most. Put the rest in proof.text.")
        return value

    @field_validator("proof")
    @classmethod
    def proof_limits(cls, value):
        return proof.check(value)

    @model_validator(mode="after")
    def check_options(self):
        if self.owner and self.owners:
            raise Refusal("Give owner or owners, not both")
        if self.owners and any(not o for o in self.owners):
            raise Refusal("Each owner must be a non-empty person identifier")
        check_ask_text(self.model_dump_json())
        ids = [o.id for o in self.options]
        if len(set(ids)) != len(ids) or (
            self.recommended is not None and self.recommended not in ids
        ):
            raise Refusal("Use unique option IDs and a valid recommended option")
        return self


class AskList(Arguments):
    state: Literal["open", "answered", "cancelled", "expired", "all"] = "open"
    owner: str | None = None
    ask_id: int | None = Field(default=None, gt=0)
    limit: int = Field(default=20, ge=1, le=50)


class AskPull(Arguments):
    scope: Literal["token", "person"] = "token"


class AskAck(Arguments):
    ask_id: int = Field(gt=0)


class AskCancel(Arguments):
    ask_id: int | None = Field(default=None, gt=0)
    source_ref: str | None = Field(default=None, min_length=1)
    evidence_url: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def require_reference(self):
        if (self.ask_id is None) == (self.source_ref is None):
            raise ValueError("Give ask_id or source_ref")
        if self.evidence_url is not None:
            from illo.tasks.pages.markdown import safe_url

            check_ask_text(self.evidence_url)
            if not safe_url(self.evidence_url):
                raise Refusal("evidence_url must be a valid http or https URL")
        return self


class AskAnswer(Arguments):
    ask_id: int = Field(gt=0)
    option: str | None = Field(default=None, min_length=1, max_length=80)
    text: str | None = Field(default=None, min_length=1, max_length=10000)

    @model_validator(mode="after")
    def require_answer(self):
        if self.option is None and not (self.text and self.text.strip()):
            raise Refusal("Choose an option or give text.")
        if self.text is not None:
            check_ask_text(self.text)
        return self


class AskReassign(Arguments):
    ask_id: int = Field(gt=0)
    owner: str = Field(min_length=1)


class Signal(Arguments):
    source: str = Field(min_length=1)
    dedupe_key: str = Field(min_length=1)
    severity: str = Field(min_length=1)
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    data: dict[str, Any] = Field(default_factory=dict)

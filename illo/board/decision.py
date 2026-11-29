"""Data models and Slack text sanitization for board coordinator decisions."""

import re
import unicodedata
from typing import Literal

from pydantic import Field

from illo.asks.cards import escape
from illo.tools.registry import Arguments


class InvalidDecision(ValueError):
    """A fixed error code that can go in the ledger."""


class Option(Arguments):
    label: str = Field(min_length=1)
    detail: str = ""
    id: str | None = None


class Escalate(Arguments):
    person: str = Field(pattern=r"^person:[a-z][a-z0-9_-]*$")
    format: Literal["dm", "card", "link"]
    text: str = ""
    question: str = ""
    options: list[Option] = Field(default_factory=list, max_length=25)
    recommended: int | None = Field(default=None, ge=0, le=3)
    recommended_id: str | None = None
    source_ask_id: int | None = None
    allow_rule: bool = False
    kind: str = "decision"
    use_ask_page: bool = False


class Headstart(Arguments):
    target: str = Field(pattern=r"^(agent|person):[a-z][a-z0-9_-]*$")
    minutes: int = Field(ge=5, le=240)
    note: str = ""


_SLACK_FORM = re.compile(r"<[^<>]*>")
_URL = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)\S+", re.IGNORECASE)
_BROADCAST = re.compile(r"@(?:here|channel|everyone)\b", re.IGNORECASE)


def _scrub_unsafe_url(match: re.Match[str]) -> str:
    text = match.group(0)
    return text if text.lower().startswith("https://") else "[link removed]"


def unescape_slack(value):
    return value.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def clean_slack(value, limit, *, escaped_limit=None, allow_urls=False, multiline=False):
    value = unescape_slack(value)
    if multiline:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
        value = "".join(c for c in value if c == "\n" or not unicodedata.category(c).startswith("C"))
    else:
        value = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
    value = value.replace("`", "")
    value = _SLACK_FORM.sub("", value)
    value = _URL.sub(_scrub_unsafe_url if allow_urls else "[link removed]", value)
    value = _BROADCAST.sub("", value)
    if multiline:
        lines = [" ".join(line.split()) for line in value.split("\n")]
        value = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:limit]
    else:
        value = " ".join(value.split())[:limit]
    if escaped_limit is not None:
        for index, char in enumerate(value):
            escaped_limit -= len(escape(char))
            if escaped_limit < 0:
                value = value[:index]
                break
    return escape(value)


def clean_summary(value, limit=1800, *, escaped_limit=2000):
    return clean_slack(value, limit, escaped_limit=escaped_limit, allow_urls=True, multiline=True)


def clean_group_key(group_key, group_clear=False):
    if group_key is None:
        return None
    key = re.sub(r"[^a-z0-9]+", "-", group_key.lower()).strip("-")
    if group_clear or not 2 <= len(key) <= 48:
        raise InvalidDecision("group_key")
    return key

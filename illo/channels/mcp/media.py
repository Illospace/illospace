"""Give an agent a one-time address to upload a declared file."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from illo.ledger import agent_oauth, tasks
from illo.tasks import pages
from illo.tasks.access import token_viewer
from illo.tasks.pages import media
from illo.tasks.pages.markdown import safe_url
from illo.tools.registry import Arguments

NAME = "media_upload"


class Create(Arguments):
    media_type: Literal["image/png", "image/jpeg", "image/webp", "video/mp4"]
    size: int = Field(ge=1, le=media.MAX_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    visibility: Literal["private", "team"] = "private"
    title: str = Field(default="", max_length=120)
    caption: str = Field(default="", max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=8)
    task_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
    source_url: str | None = Field(default=None, max_length=2000)

    @field_validator("tags")
    @classmethod
    def check_tags(cls, value):
        cleaned = []
        for tag in value:
            clean = tag.strip()
            if not clean or len(clean) > 40:
                raise ValueError("Each tag must be 1 to 40 characters.")
            if clean not in cleaned:
                cleaned.append(clean)
        return cleaned

    @field_validator("source_url")
    @classmethod
    def check_source_url(cls, value):
        if value is not None:
            if not value.startswith("https://") or not safe_url(value):
                raise ValueError("Use a safe HTTPS address for source_url.")
        return value


def origin(app):
    from .oauth import issuer

    config = app.workspace.config
    address = urlsplit(issuer(app) or config.connect.public_url or app.config.public_url or pages.base_url(app))
    return f"{address.scheme}://{address.netloc}"


async def create(ctx, args):
    if not await agent_oauth.limit(ctx.conn, NAME, str(ctx.token["id"]), 60):
        raise ValueError("This token has reached its limit of 60 upload IDs per hour.")
    task_id = args.get("task_id")
    if task_id is not None:
        viewer = await token_viewer(ctx.conn, ctx.app.workspace, ctx.token)
        task = await tasks.get(ctx.conn, task_id, viewer=viewer)
        if not task:
            raise ValueError("The task was not found.")
        if task["visibility"] == "private" and args.get("visibility") == "team":
            raise ValueError("Media linked to a private task cannot have team visibility.")
    row, key = await media.create(ctx.conn, ctx.app, ctx.token, **args)
    path = "/api/media/" + key
    return {
        "upload_id": row["public_id"],
        "upload_url": origin(ctx.app) + path,
        "upload_path": path,
        "method": "PUT",
        "content_type": args["media_type"],
        "size": args["size"],
        "visibility": row["visibility"],
        "expires_at": row["expires_at"],
    }


DESCRIPTION = (
    "Reserve a private or team-visible upload for a PNG, JPEG, WebP, or H.264 MP4 file up to 8 MiB. "
    "Give its byte count and lowercase SHA-256, and optional title, caption, tags, task_id, source_url, "
    "and visibility ('private' by default, or 'team' so Illo can discover and show it on the board). "
    "PUT the raw bytes to upload_url, for example curl -T file -H 'Content-Type: video/mp4' <upload_url>. "
    'Keep the URL private. Use {"upload": "<upload_id>"} in an image, video, or gallery block. '
    "Any agent token of the same person can reuse the ID in another block."
)

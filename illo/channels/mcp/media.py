"""Give an agent a one-time address to upload a declared file."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field

from illo.ledger import agent_oauth
from illo.tasks import pages
from illo.tasks.pages import media
from illo.tools.registry import Arguments

NAME = "media_upload"


class Create(Arguments):
    media_type: Literal["image/png", "image/jpeg", "image/webp", "video/mp4"]
    size: int = Field(ge=1, le=media.MAX_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def origin(app):
    from .oauth import issuer

    config = app.workspace.config
    address = urlsplit(issuer(app) or config.connect.public_url or app.config.public_url or pages.base_url(app))
    return f"{address.scheme}://{address.netloc}"


async def create(ctx, args):
    if not await agent_oauth.limit(ctx.conn, NAME, str(ctx.token["id"]), 60):
        raise ValueError("This token has reached its limit of 60 upload IDs per hour.")
    row, key = await media.create(ctx.conn, ctx.app, ctx.token, **args)
    path = "/api/media/" + key
    return {
        "upload_id": row["public_id"],
        "upload_url": origin(ctx.app) + path,
        "upload_path": path,
        "method": "PUT",
        "content_type": args["media_type"],
        "size": args["size"],
        "expires_at": row["expires_at"],
    }


DESCRIPTION = (
    "Reserve a private upload for a PNG, JPEG, WebP, or H.264 MP4 file up to 8 MiB. "
    "Give its byte count and lowercase SHA-256. PUT the raw bytes to upload_url, for example "
    "curl -T file -H 'Content-Type: video/mp4' <upload_url>. Keep the URL private. "
    'Within one hour, use {"upload": "<upload_id>"} in an image or video block. '
    "Any agent token of the same person can reuse the ID in another block."
)

"""Shared HTTP delivery helper for agent wake webhooks.

Both task wakes (`illo/tasks/wake.py`) and board wakes (`illo/board/wake.py`)
route outbound webhook calls through this helper so every wake gets:
- Vault secret retrieval without leaking vault exceptions
- `PublicTransport` SSRF protection and redirect refusal
- Private HTTP log suppression (`private_http_logs()`)
- `trust_env=False`, `follow_redirects=False`, bounded timeout
"""

import asyncio

import httpx

from illo.connectors.addresses import PublicTransport
from illo.connectors.http import private_http_logs
from illo.connectors.store import vault


async def load_wake_secret(ctx, conn, secret_name: str | None) -> str | None:
    """Read a webhook secret from the vault; return None when missing or unreadable."""
    if not secret_name:
        return None
    try:
        return await vault(ctx).get(conn, secret_name)
    except ValueError:
        return None


async def post_webhook(
    ctx,
    url: str,
    body: bytes,
    headers: dict[str, str],
    *,
    timeout_s: float = 10,
) -> int:
    """POST one webhook body through `PublicTransport` and return the HTTP status code."""
    transport = PublicTransport(
        getattr(ctx, "wake_transport", None) or httpx.AsyncHTTPTransport(trust_env=False)
    )
    with private_http_logs():
        async with asyncio.timeout(timeout_s):
            async with httpx.AsyncClient(
                transport=transport,
                timeout=timeout_s,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream("POST", str(url), content=body, headers=headers) as response:
                    return response.status_code

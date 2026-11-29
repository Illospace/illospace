"""Validate safe web links (HTTPS, or loopback HTTP without credentials)."""

from urllib.parse import urlsplit


def safe_link(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return bool(
            parts.hostname
            and not parts.username
            and not parts.password
            and (
                url.startswith("https://")
                or (
                    url.startswith("http://")
                    and parts.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        return False

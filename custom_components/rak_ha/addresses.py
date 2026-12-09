"""Validate address syntax without performing network requests."""
from urllib.parse import urlsplit


def valid_address(value: str, *, external: bool = False) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        return False
    if "?" in value or "#" in value:
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
        return (
            parts.scheme in (("https",) if external else ("http", "https"))
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and parts.path in ("", "/")
            and not parts.query
            and not parts.fragment
            and (port is None or 1 <= port <= 65535)
        )
    except ValueError:
        return False

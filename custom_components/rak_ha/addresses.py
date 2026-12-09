"""Strict HTTP(S) origin grammar shared with the future Android client."""
from ipaddress import ip_address
import re
from urllib.parse import urlsplit

LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def valid_address(value: str, *, external: bool = False) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048 or not value.isascii():
        return False
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or any(c in value for c in "\\?#%"):
        return False
    if not value.startswith(("https://",) if external else ("http://", "https://")):
        return False
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
        if (not host or parts.username is not None or parts.password is not None
                or parts.path not in ("", "/") or parts.query or parts.fragment
                or parts.netloc.endswith(":") or (port is not None and not 1 <= port <= 65535)):
            return False
        # Reject alternate IPv4 encodings (short, integer, hex, octal).
        if parts.netloc.startswith("["):
            return ip_address(host).version == 6 and re.fullmatch(
                r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", parts.netloc) is not None
        if not re.fullmatch(r"[A-Za-z0-9.-]+(?::[0-9]+)?", parts.netloc):
            return False
        if all(c in "0123456789." for c in host):
            return ip_address(host).version == 4
        if host.rsplit(".", 1)[-1].isdigit() or re.fullmatch(r"0[xX][0-9a-fA-F]+", host):
            return False
        return len(host) <= 253 and all(LABEL.fullmatch(label) for label in host.split("."))
    except ValueError:
        return False

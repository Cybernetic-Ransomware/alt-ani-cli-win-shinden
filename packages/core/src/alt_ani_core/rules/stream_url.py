import re
from typing import TypeGuard
from urllib.parse import urlsplit

# urlsplit silently drops some of these, and a lone surrogate cannot be passed to a process at all
_FORBIDDEN_CHARS_RE = re.compile(r"[\s\\\x00-\x1f\x7f-\x9f\ud800-\udfff]")
# urlsplit does not check these; they are fine outside the host
_FORBIDDEN_HOST_CHARS_RE = re.compile(r"[<>^|]")


def is_stream_url(url: object) -> TypeGuard[str]:
    """The address is judged as it is, never repaired."""
    if not isinstance(url, str) or _FORBIDDEN_CHARS_RE.search(url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return False
    if _FORBIDDEN_HOST_CHARS_RE.search(parts.hostname):
        return False
    return port != 0 and not parts.netloc.endswith(":")

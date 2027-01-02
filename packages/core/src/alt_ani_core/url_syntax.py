import re
from urllib.parse import urlsplit

# urlsplit silently drops some of these, and a lone surrogate cannot be passed to a process at all
FORBIDDEN_CHARS_RE = re.compile(r"[\s\\\x00-\x1f\x7f-\x9f\ud800-\udfff]")
# urlsplit leaves e.g. `&sig=…` or `%40` inside the hostname, and an arbitrary zone id inside IPv6 brackets
_NAME_RE = re.compile(r"[\w-]+(?:\.[\w-]+)*\.?")
_IPV6_RE = re.compile(r"[0-9a-f:.]*:[0-9a-f:.]*")


def url_hostname(url: object) -> str | None:
    """Lower-case hostname with any trailing dot kept, or None when uncertain; a login does not make it uncertain."""
    if not isinstance(url, str) or FORBIDDEN_CHARS_RE.search(url):
        return None
    try:
        parts = urlsplit(url)
        _ = parts.port  # reading it is what validates it
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    host = parts.hostname or ""
    pattern = _IPV6_RE if parts.netloc.rpartition("@")[2].startswith("[") else _NAME_RE
    return host if pattern.fullmatch(host) else None

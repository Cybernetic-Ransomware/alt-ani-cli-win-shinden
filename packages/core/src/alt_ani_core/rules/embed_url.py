import re
from urllib.parse import urlsplit

from alt_ani_core.rules.stream_url import is_stream_url

# urlsplit leaves e.g. `&sig=…` or `%40` inside the hostname, and an arbitrary zone id inside IPv6 brackets
_NAME_RE = re.compile(r"[\w-]+(?:\.[\w-]+)*\.?")
_IPV6_RE = re.compile(r"[0-9a-f:.]*:[0-9a-f:.]*")


def embed_host(url: object) -> str | None:
    """Lower-case hostname (``www.`` kept, no port) of a usable embed address, or None when it must be refused."""
    if not is_stream_url(url):
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    pattern = _IPV6_RE if parts.netloc.startswith("[") else _NAME_RE
    return host if pattern.fullmatch(host) else None

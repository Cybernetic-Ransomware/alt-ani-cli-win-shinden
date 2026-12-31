from alt_ani_core.rules.stream_url import is_stream_url
from alt_ani_core.url_syntax import url_hostname


def embed_host(url: object) -> str | None:
    """Routing key of a usable embed address (``www.`` kept, no port or trailing dot), or None when it must be refused."""
    host = url_hostname(url) if is_stream_url(url) else None
    return host.removesuffix(".") if host else None

import re
from urllib.parse import urlsplit

from alt_ani_cli.content import EXCEPTIONS
from alt_ani_core.errors import NoStreamError

# urlsplit silently drops some of these, and a lone surrogate cannot be passed to a process at all
_FORBIDDEN_CHARS_RE = re.compile(r"[\s\\\x00-\x1f\x7f-\x9f\ud800-\udfff]")
# urlsplit does not check these; they are fine outside the host
_FORBIDDEN_HOST_CHARS_RE = re.compile(r"[<>^|]")


class InvalidStreamUrlError(NoStreamError):
    """Carries no part of the refused address."""


def is_player_url(url: object) -> bool:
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


def require_player_url(url: object) -> None:
    if not is_player_url(url):
        raise InvalidStreamUrlError(EXCEPTIONS["player"]["invalid_stream_url"]).coded("player.invalid_stream_url")

import re
from urllib.parse import urljoin, urlsplit

from alt_ani_core.models import Stream as Stream
from alt_ani_core.models import StreamProtocol as StreamProtocol
from alt_ani_core.rules.failure import CATEGORY_NO_STREAM_URL as CATEGORY_NO_STREAM_URL
from alt_ani_core.rules.failure import CATEGORY_PARSER_DRIFT as CATEGORY_PARSER_DRIFT

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_PROGRESSIVE_EXTS = ("mkv", "mp4", "webm")


class ExtractError(ValueError):
    """Stays a ValueError so existing ``except ValueError`` call sites keep working."""

    def __init__(self, message: str, category: str, http_status: int | None = None) -> None:
        super().__init__(message)
        self.category = category
        self.http_status = http_status


class FinalExtractError(ExtractError):
    """The host answered with an explicit refusal, so no fallback extractor may run; the text is shown to the user."""


def _mark_empty_segments(url: str) -> str:
    # urljoin drops empty path segments, which a browser keeps and a signed address may depend on
    parts = urlsplit(url)
    return parts._replace(path=re.sub(r"/(?=/)", "/\0", parts.path)).geturl()


def normalize_stream_url(url: str, document_url: str) -> str | None:
    """Absolute HTTP(S) address of a URL taken from a document; None if unusable or if it would carry login data."""
    reference = url.replace(r"\/", "/").strip()
    if _CONTROL_CHARS_RE.search(reference):
        return None
    try:
        own = urlsplit(reference)
        # urljoin would fill a missing host, or the whole address with its query, from the document
        if not (own.hostname if own.scheme or reference.startswith("//") else own.path or own.query):
            return None
        if own.scheme:
            resolved = reference
        else:
            resolved = urljoin(_mark_empty_segments(document_url), _mark_empty_segments(reference)).replace("\0", "")
        parts = urlsplit(resolved)
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or re.search(r"[\s@]", parts.netloc):
        return None
    return resolved


def sniff_protocol(url: str) -> StreamProtocol:
    """For hosts whose API returns a bare URL with no media type: decide from the URL path, never the query."""
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        path = url.lower()
    if path.endswith(".m3u8"):
        return StreamProtocol.HLS
    if path.endswith(".mpd"):
        return StreamProtocol.DASH
    if path.endswith(tuple(f".{ext}" for ext in _PROGRESSIVE_EXTS)):
        return StreamProtocol.PROGRESSIVE
    return StreamProtocol.HLS if "/hls/" in path or "m3u8" in path else StreamProtocol.PROGRESSIVE


def container_of(url: str, protocol: StreamProtocol, fallback: str = "mp4") -> str | None:
    """Download file extension: None for segmented streams (the downloader remuxes), else by URL path suffix."""
    if protocol is not StreamProtocol.PROGRESSIVE:
        return None
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return fallback
    return next((ext for ext in _PROGRESSIVE_EXTS if path.endswith(f".{ext}")), fallback)


def single_stream(url: str, headers: dict[str, str], protocol: StreamProtocol) -> Stream:
    return Stream.single(url, protocol, headers, container=container_of(url, protocol))

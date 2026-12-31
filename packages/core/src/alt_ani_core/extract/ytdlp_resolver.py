from collections.abc import Mapping, Sequence

from alt_ani_core.config import USER_AGENT, YTDLP_SOCKET_TIMEOUT_SEC, ExtractOptions
from alt_ani_core.extract.common import (
    CATEGORY_NO_STREAM_URL,
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    Stream,
    StreamProtocol,
    container_of,
    sniff_protocol,
)
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.models import StreamVariant
from alt_ani_core.rules.stream_url import is_stream_url

_HTML_EXTS = frozenset({"html", "htm", "xhtml"})
_CATEGORIES = frozenset(
    {"http_error", "timeout", "network_error", "unsupported_host", CATEGORY_PARSER_DRIFT, CATEGORY_NO_STREAM_URL, "unknown"}
)
_TEXT_FIELDS = ("protocol", "ext", "format_note", "vcodec", "acodec")


def _cause_chain(exc: BaseException) -> list[BaseException]:
    # yt-dlp nests the real error in DownloadError.exc_info and ExtractorError/RequestError.cause
    chain: list[BaseException] = []
    pending: list[object] = [exc]
    while pending and len(chain) < 16:
        cur = pending.pop(0)
        if not isinstance(cur, BaseException) or any(cur is seen for seen in chain):
            continue
        chain.append(cur)
        exc_info = getattr(cur, "exc_info", None)
        nested = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        pending += [nested, getattr(cur, "cause", None), cur.__cause__]
    return chain


def _classify_ytdlp_error(exc: BaseException) -> tuple[str, int | None]:
    from yt_dlp.networking.exceptions import HTTPError, TransportError
    from yt_dlp.utils import ExtractorError, RegexNotFoundError, UnsupportedError

    chain = _cause_chain(exc)
    for e in chain:
        if isinstance(e, HTTPError):
            status = getattr(e, "status", None)
            return "http_error", status if isinstance(status, int) else None
    if any(isinstance(e, TimeoutError) for e in chain):
        return "timeout", None
    if any(isinstance(e, TransportError) for e in chain):
        return "network_error", None
    if any(isinstance(e, UnsupportedError) for e in chain):
        return "unsupported_host", None
    if any(isinstance(e, RegexNotFoundError) for e in chain):
        return CATEGORY_PARSER_DRIFT, None
    # yt-dlp has no dedicated type for a page without formats, so only its exact message tells it apart
    if any(
        type(e) is ExtractorError and e.ie == "CDA" and e.orig_msg == "No video formats found!" and not e.expected
        for e in chain
    ):
        return CATEGORY_NO_STREAM_URL, None
    return "unknown", None


def extraction_error(category: str, http_status: int | None) -> ExtractError:
    """Raise outside ``except``: even ``from None`` leaves yt-dlp's error in ``__context__``."""
    category = category if category in _CATEGORIES else "unknown"
    key = "http_error_no_status" if category == "http_error" and http_status is None else category
    return ExtractError(EXCEPTIONS["ytdlp"][key].format(status=http_status), category, http_status)


class _SilentLogger:
    """Suppress all yt-dlp console output — errors are re-raised as exceptions."""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _height(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    height = int(value)
    try:
        # Python refuses to print or parse an int of thousands of digits, so it could never be a label
        str(height)
    except ValueError:
        return None
    return height if height > 0 else None


def _normalized(fmt: Mapping) -> dict:
    """Addresses and headers stay raw, because a malformed one means something else than a missing one."""
    return {**fmt, **{field: _text(fmt.get(field)) for field in _TEXT_FIELDS}, "height": _height(fmt.get("height"))}


def _mappings(value: object) -> list[Mapping]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, Sequence) else []


def _protocol(fmt: dict, url: str) -> StreamProtocol:
    """yt-dlp names the protocol of every format; the URL is only consulted when it does not."""
    name = fmt.get("protocol") or ""
    if name.startswith("m3u8"):
        return StreamProtocol.HLS
    if "dash" in name:
        return StreamProtocol.DASH
    if name in ("http", "https"):
        return StreamProtocol.PROGRESSIVE
    return sniff_protocol(url)


def _reported_address(fmt: dict) -> object:
    """An invalid url is not replaced by the manifest, which may be the master playlist rather than this quality."""
    url = fmt.get("url")
    return fmt.get("manifest_url") if url is None or url == "" else url


def _url_of(fmt: dict) -> str:
    address = _reported_address(fmt)
    return address if is_stream_url(address) else ""


def _is_html(fmt: dict) -> bool:
    """yt-dlp may derive ext from the URL alone, so an HLS/DASH manifest can carry ext=html."""
    url = _url_of(fmt)
    is_html_ext = (fmt.get("ext") or "").lower() in _HTML_EXTS
    return bool(url) and is_html_ext and _protocol(fmt, url) is StreamProtocol.PROGRESSIVE


def _is_playable(fmt: dict, html_urls: set[str]) -> bool:
    """An unmarked copy of an HTML URL is still that page; only an explicit HLS/DASH copy is not."""
    url = _url_of(fmt)
    return bool(url) and (url not in html_urls or _protocol(fmt, "") is not StreamProtocol.PROGRESSIVE)


def _is_single_track(fmt: dict) -> bool:
    return fmt.get("vcodec") == "none" or fmt.get("acodec") == "none"


def _is_storyboard(fmt: dict) -> bool:
    return fmt.get("vcodec") == fmt.get("acodec") == "none"


def _is_picture_in_mpd(fmt: dict) -> bool:
    """yt-dlp gives segmented DASH tracks the URL of their MPD, where the player finds the other tracks too."""
    is_mpd = fmt.get("protocol") == "http_dash_segments" and _url_of(fmt) == fmt.get("manifest_url")
    # a copy that tells nothing about a picture may repeat a sound-only MPD
    has_picture = (
        fmt.get("vcodec")
        or fmt.get("acodec") == "none"
        or fmt.get("height")
        or (fmt.get("format_note") or "").startswith("DASH video")
    )
    return is_mpd and fmt.get("vcodec") != "none" and bool(has_picture)


def _is_muxed_in_manifest(fmt: dict) -> bool:
    """A manifest URL is shared by its formats, so a single track next to this one does not disqualify it."""
    is_muxed = all(fmt.get(codec) not in (None, "none") for codec in ("vcodec", "acodec"))
    # codecs next to requested_formats describe the merged result, not this URL
    return is_muxed and not fmt.get("requested_formats") and _url_of(fmt) == fmt.get("manifest_url")


def _complete_formats(candidates: list[dict], requested: list[dict]) -> list[dict]:
    """The player gets a single URL, so a format counts only when nothing says that URL lacks picture or sound."""
    entries = [*candidates, *requested]
    mpds = {_url_of(fmt) for fmt in entries if _is_picture_in_mpd(fmt)}
    sound = [fmt for fmt in entries if fmt.get("vcodec") == "none" and fmt.get("acodec") not in (None, "none")]
    whole_mpds = {url for url in mpds if any(fmt.get("manifest_url") == url for fmt in sound)}
    tracks = [
        fmt for fmt in entries if _is_single_track(fmt) and _url_of(fmt) not in (mpds if _is_storyboard(fmt) else whole_mpds)
    ]
    # compared by URL, because a copy of a track may lack codecs or carry those of the merged result
    track_urls = {_url_of(fmt) for fmt in tracks}
    masters = [fmt.get("manifest_url") for fmt in tracks if _url_of(fmt) != fmt.get("manifest_url")]

    def is_complete(fmt: dict) -> bool:
        url = _url_of(fmt)
        if fmt.get("vcodec") == "none":
            return False
        if url in whole_mpds:
            return True
        if fmt.get("url") in (None, "") and url in masters:
            return False
        return url not in track_urls or _is_muxed_in_manifest(fmt)

    return [fmt for fmt in candidates if is_complete(fmt)]


def _headers(own: object, referer: str) -> dict[str, str]:
    pairs = own.items() if isinstance(own, Mapping) else ()
    valid = {name: value for name, value in pairs if isinstance(name, str) and isinstance(value, str)}
    return {"Referer": referer, "User-Agent": USER_AGENT, **valid}


def _variant(fmt: dict, url: str, headers: dict[str, str], label: str = "") -> StreamVariant:
    protocol = _protocol(fmt, url)
    container = fmt.get("ext") if protocol is StreamProtocol.PROGRESSIVE else None
    return StreamVariant(
        url=url, protocol=protocol, headers=headers, label=label, container=container or container_of(url, protocol)
    )


def resolve(embed_url: str, referer: str, options: ExtractOptions | None = None) -> Stream:
    from yt_dlp import YoutubeDL  # deferred — yt-dlp startup is slow

    options = options or ExtractOptions()
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": YTDLP_SOCKET_TIMEOUT_SEC,
        "logger": _SilentLogger(),
        "http_headers": {
            "Referer": referer,
            "User-Agent": USER_AGENT,
        },
    }
    if options.cookies_file:
        opts["cookiefile"] = options.cookies_file
    if options.cookies_browser:
        opts["cookiesfrombrowser"] = (options.cookies_browser,)
    result: Stream | str = ""
    failure: tuple[str, int | None] | None = None
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(embed_url, download=False)
        result = _read_result(info, referer)
    except Exception as exc:
        failure = _classify_ytdlp_error(exc)
    if failure is not None:
        raise extraction_error(*failure)
    if isinstance(result, str):
        raise ExtractError(EXCEPTIONS["ytdlp"][result], CATEGORY_NO_STREAM_URL)
    return result


def _read_result(info: object, referer: str) -> Stream | str:
    """Returns our own refusal as a message key, because resolve() classifies every exception as yt-dlp's."""
    if not isinstance(info, Mapping) or not info:
        return "no_info"

    top = _normalized(info)
    candidates = [top, *(_normalized(fmt) for fmt in _mappings(info.get("formats")) if fmt is not info)]
    requested = [_normalized(fmt) for fmt in _mappings(info.get("requested_formats"))]
    html_urls = {_url_of(fmt) for fmt in candidates if _is_html(fmt)}
    usable = [fmt for fmt in _complete_formats(candidates, requested) if _is_playable(fmt, html_urls)]
    top_level_ok = any(fmt is top for fmt in usable)
    formats = [fmt for fmt in usable if fmt is not top]
    # yt-dlp copies its best pick to the top level, so headers next to a rejected URL belong to that URL only
    shared_headers = top.get("http_headers") if top_level_ok or _reported_address(top) in (None, "") else None

    def variant(fmt: dict, label: str = "") -> StreamVariant:
        own = fmt.get("http_headers")
        return _variant(fmt, _url_of(fmt), _headers(shared_headers if own is None else own, referer), label)

    by_label: dict[str, StreamVariant] = {}
    best_label = ""
    best_height = 0
    for fmt in formats:
        height = fmt["height"]
        if height:
            label = f"{height}p"
            by_label[label] = variant(fmt, label)
            if height > best_height:
                best_height = height
                best_label = label

    if by_label:
        variants = tuple(by_label.values())
        return Stream(variants=variants, default_index=list(by_label).index(best_label))

    if top_level_ok:
        return Stream(variants=(variant(top),))
    if formats:
        return Stream(variants=(variant(formats[-1]),))
    return "no_url"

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


def _protocol(fmt: dict, url: str) -> StreamProtocol:
    """yt-dlp names the protocol of every format; the URL is only consulted when it does not."""
    name = str(fmt.get("protocol") or "")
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
    is_html_ext = str(fmt.get("ext") or "").lower() in _HTML_EXTS
    return bool(url) and is_html_ext and _protocol(fmt, url) is StreamProtocol.PROGRESSIVE


def _is_playable(fmt: dict, html_urls: set[str]) -> bool:
    """An unmarked copy of an HTML URL is still that page; only an explicit HLS/DASH copy is not."""
    url = _url_of(fmt)
    return bool(url) and (url not in html_urls or _protocol(fmt, "") is not StreamProtocol.PROGRESSIVE)


def _has_split_tracks(info: dict) -> bool:
    tracks = [*(info.get("requested_formats") or []), *(info.get("formats") or [])]
    return any(fmt.get("vcodec") == "none" and fmt.get("acodec") != "none" for fmt in tracks)


def _headers(own: dict | None, referer: str) -> dict[str, str]:
    return {"Referer": referer, "User-Agent": USER_AGENT, **(own or {})}


def _variant(fmt: dict, url: str, headers: dict[str, str], label: str = "") -> StreamVariant:
    protocol = _protocol(fmt, url)
    ext = fmt.get("ext")
    container = ext if protocol is StreamProtocol.PROGRESSIVE and isinstance(ext, str) and ext else None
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
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(embed_url, download=False)
    except Exception as exc:
        category, http_status = _classify_ytdlp_error(exc)
        raise ExtractError(str(exc), category, http_status) from exc

    if not info:
        raise ExtractError(EXCEPTIONS["ytdlp"]["no_info"].format(embed_url=repr(embed_url)), CATEGORY_NO_STREAM_URL)

    html_urls = {_url_of(fmt) for fmt in (info, *(info.get("formats") or [])) if _is_html(fmt)}
    formats = [fmt for fmt in info.get("formats") or [] if _is_playable(fmt, html_urls) and fmt.get("vcodec") != "none"]
    is_storyboard = info.get("vcodec") == "none" and info.get("acodec") == "none"
    top_level_ok = _is_playable(info, html_urls) and not is_storyboard
    # yt-dlp copies its best pick to the top level, so headers next to a rejected URL belong to that URL only
    shared_headers = info.get("http_headers") if top_level_ok or _reported_address(info) in (None, "") else None

    def variant(fmt: dict, label: str = "") -> StreamVariant:
        own = fmt.get("http_headers")
        return _variant(fmt, _url_of(fmt), _headers(shared_headers if own is None else own, referer), label)

    by_label: dict[str, StreamVariant] = {}
    best_label = ""
    best_height = 0
    for fmt in formats:
        height = fmt.get("height") or 0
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
        return Stream(variants=(variant(info),))
    if _has_split_tracks(info):
        # the player gets a single URL, so a silent track is no substitute for a video with sound
        formats = [fmt for fmt in formats if fmt.get("acodec") != "none"]
    if formats:
        return Stream(variants=(variant(formats[-1]),))
    raise ExtractError(EXCEPTIONS["ytdlp"]["no_url"].format(embed_url=repr(embed_url)), CATEGORY_NO_STREAM_URL)

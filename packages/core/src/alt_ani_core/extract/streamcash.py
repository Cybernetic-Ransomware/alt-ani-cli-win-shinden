import base64
import json
import re
from urllib.parse import urlsplit

from alt_ani_core.config import USER_AGENT
from alt_ani_core.dom import stdlib_backend
from alt_ani_core.extract.common import (
    CATEGORY_NO_STREAM_URL,
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    Stream,
    StreamProtocol,
    single_stream,
)
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, Transport

_CONFIG_RE = re.compile(r"\s*window\.__PCr\s*=\s*'([^']*)'")
_UNSAFE_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]")
_HLS_TYPE = "application/x-mpegurl"


def _find_config(html: str) -> re.Match[str] | None:
    # selectolax hoists a script out of a noscript in the head, which would make it look active
    tree = stdlib_backend.parse(html)
    inert = set(tree.css("template script, noscript script"))
    scripts = (node for node in tree.css("script") if not node.attributes and node not in inert)
    return next((m for node in scripts if (m := _CONFIG_RE.match(node.text()))), None)


def _player_config(html: str) -> dict:
    m = _find_config(html)
    if not m:
        raise ExtractError(EXCEPTIONS["streamcash"]["no_config"], CATEGORY_PARSER_DRIFT)
    try:
        config = json.loads(base64.b64decode(m.group(1), validate=True))
    except ValueError:
        config = None
    if not isinstance(config, dict):
        raise ExtractError(EXCEPTIONS["streamcash"]["bad_config"], CATEGORY_PARSER_DRIFT)
    return config


def _is_hls_url(url: str) -> bool:
    if _UNSAFE_CHARS_RE.search(url):
        return False
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and parts.path.lower().endswith(".m3u8")


def resolve(embed_url: str, referer: str, transport: Transport) -> Stream:
    with transport.open(EXTRACTOR_PROFILE) as client:
        resp = client.get(embed_url, headers={"Referer": referer, "User-Agent": USER_AGENT})
        resp.raise_for_status()

    config = _player_config(resp.text)
    url, media_type = config.get("src"), config.get("typ")
    if not isinstance(url, str) or not isinstance(media_type, str) or media_type.lower() != _HLS_TYPE or not _is_hls_url(url):
        raise ExtractError(EXCEPTIONS["streamcash"]["no_stream_url"], CATEGORY_NO_STREAM_URL)

    return single_stream(url, {"Referer": embed_url, "User-Agent": USER_AGENT}, StreamProtocol.HLS)

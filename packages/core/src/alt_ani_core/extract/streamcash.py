import base64
import json
import re
from urllib.parse import urlsplit

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import (
    CATEGORY_NO_STREAM_URL,
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    Stream,
    StreamProtocol,
    single_stream,
    sniff_protocol,
)
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, Transport

_CONFIG_RE = re.compile(r"<script>\s*window\.__PCr\s*=\s*'([^']*)'")
_HLS_TYPE = "application/x-mpegurl"


def _player_config(html: str) -> dict:
    m = _CONFIG_RE.search(html)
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
    if any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and sniff_protocol(url) is StreamProtocol.HLS


def resolve(embed_url: str, referer: str, transport: Transport) -> Stream:
    with transport.open(EXTRACTOR_PROFILE) as client:
        resp = client.get(embed_url, headers={"Referer": referer, "User-Agent": USER_AGENT})
        resp.raise_for_status()

    config = _player_config(resp.text)
    url, media_type = config.get("src"), config.get("typ")
    if not isinstance(url, str) or not isinstance(media_type, str) or media_type.lower() != _HLS_TYPE or not _is_hls_url(url):
        raise ExtractError(EXCEPTIONS["streamcash"]["no_stream_url"], CATEGORY_NO_STREAM_URL)

    return single_stream(url, {"Referer": embed_url, "User-Agent": USER_AGENT}, StreamProtocol.HLS)

import base64
import binascii
import re

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import (
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    Stream,
    normalize_stream_url,
    single_stream,
    sniff_protocol,
)
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.rules.stream_url import is_stream_url
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, Transport

_FILE_RE = re.compile(r'["\']?(?:file|src)["\']?\s*:\s*["\']([^"\']+\.(?:mp4|m3u8)[^"\']*)["\']')
_PLAYER_SRC_RE = re.compile(r'player\.src\s*\(\s*["\']([^"\']+\.(?:mp4|m3u8)[^"\']*)["\']')


def _decode_base64(value: str) -> str | None:
    try:
        return base64.b64decode(value, validate=True).decode("utf-8")
    except binascii.Error, UnicodeDecodeError:
        return None


def resolve(embed_url: str, referer: str, transport: Transport) -> Stream:
    with transport.open(EXTRACTOR_PROFILE) as client:
        resp = client.get(
            embed_url,
            headers={
                "Referer": referer,
                "User-Agent": USER_AGENT,
                "Accept": "text/html,*/*;q=0.9",
            },
        )
        resp.raise_for_status()

    html = resp.text

    m = _PLAYER_SRC_RE.search(html) or _FILE_RE.search(html)
    if m:
        url = normalize_stream_url(m.group(1), resp.final_url)
        if url:
            return single_stream(url, {"Referer": embed_url, "User-Agent": USER_AGENT}, sniff_protocol(url))
    elif b64_match := re.search(r'"file"\s*:\s*"([A-Za-z0-9+/=]{30,})"', html):
        # Some mp4upload variants base64-encode the URL
        decoded = _decode_base64(b64_match.group(1))
        if is_stream_url(decoded):
            return single_stream(decoded, {"Referer": embed_url, "User-Agent": USER_AGENT}, sniff_protocol(decoded))

    raise ExtractError(EXCEPTIONS["mp4upload"]["no_video_url"].format(embed_url=repr(embed_url)), CATEGORY_PARSER_DRIFT)

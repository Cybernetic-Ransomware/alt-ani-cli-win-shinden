import re
import time
from urllib.parse import urlsplit

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import (
    CATEGORY_NO_STREAM_URL,
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    FinalExtractError,
    Stream,
    StreamProtocol,
    single_stream,
)
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.rules.stream_url import is_stream_url
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, Transport

_PASS_MD5_RE = re.compile(r"/pass_md5/([a-zA-Z0-9/_-]+)")
_TOKEN_RE = re.compile(r"token=([a-zA-Z0-9]+)")
_EMBED_RESTRICTED = "Video embed restricted for this domain"


def _http_origin(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _append_query(url: str, params: str) -> str:
    """Joined as raw text: re-encoding could invalidate a signed address."""
    address, hash_mark, fragment = url.partition("#")
    _, question_mark, query = address.partition("?")
    if not question_mark:
        separator = "?"
    elif not query or query.endswith("&"):
        separator = ""
    else:
        separator = "&"
    return f"{address}{separator}{params}{hash_mark}{fragment}"


def resolve(embed_url: str, referer: str, transport: Transport) -> Stream:
    if not re.match(r"https?://[^/]+", embed_url):
        raise ExtractError(EXCEPTIONS["dood"]["bad_base_url"].format(embed_url=repr(embed_url)), CATEGORY_PARSER_DRIFT)

    with transport.open(EXTRACTOR_PROFILE) as client:
        resp = client.get(embed_url, headers={"Referer": referer, "User-Agent": USER_AGENT})
        resp.raise_for_status()
        html = resp.text
        if html.strip() == _EMBED_RESTRICTED:
            raise FinalExtractError(EXCEPTIONS["dood"]["embed_restricted"], CATEGORY_NO_STREAM_URL)

        m_pass = _PASS_MD5_RE.search(html)
        if not m_pass:
            raise ExtractError(EXCEPTIONS["dood"]["no_pass_md5"].format(embed_url=repr(embed_url)), CATEGORY_PARSER_DRIFT)

        origin = _http_origin(resp.final_url)
        if origin is None:
            raise ExtractError(EXCEPTIONS["dood"]["bad_base_url"].format(embed_url=repr(embed_url)), CATEGORY_PARSER_DRIFT)

        pass_url = f"{origin}/pass_md5/{m_pass.group(1)}"
        resp2 = client.get(
            pass_url,
            headers={
                # a changed address may carry tokens, so only its origin is sent
                "Referer": embed_url if resp.final_url == embed_url else f"{origin}/",
                "User-Agent": USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        resp2.raise_for_status()
        token_base = resp2.text.strip()

    if token_base == _EMBED_RESTRICTED:
        raise FinalExtractError(EXCEPTIONS["dood"]["embed_restricted"], CATEGORY_NO_STREAM_URL)
    if not is_stream_url(token_base):
        raise ExtractError(EXCEPTIONS["dood"]["no_stream_url"], CATEGORY_NO_STREAM_URL)

    m_token = _TOKEN_RE.search(html)
    token = m_token.group(1) if m_token else ""
    ts = str(int(time.time() * 1000))
    video_url = _append_query(token_base, f"token={token}&expiry={ts}") if token else token_base

    return single_stream(video_url, {"Referer": f"{origin}/", "User-Agent": USER_AGENT}, StreamProtocol.PROGRESSIVE)

"""Display-only redaction of URL query values and secret headers — never apply to request data."""

import base64
import re
from collections.abc import Mapping

from alt_ani_core.url_syntax import url_hostname

REDACTED = "<redacted>"
UNKNOWN_HOST = "unknown-host"

SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)

# Stops only at chars invalid unencoded in a URL (or `#`), so ambiguous tails get redacted; skips `\\?\` paths.
_QUERY_RE = re.compile(r"(?<=\S)(?<!\\\\)(?P<sep>[?#])(?P<query>[^\s\"`#]*)")
_PARAM_RE = re.compile(r"(?P<lead>^|&)(?P<name>[^=&]+)=(?P<value>[^&]*)")
_USERINFO_RE = re.compile(r"(?<=://)[^/\s@?#]+@")

_HOST = r"(?:(?:[\w-]+\.)+(?:[a-z]{2,}|xn--[a-z0-9-]+)|\d{1,3}(?:\.\d{1,3}){3}|localhost|\[[0-9a-f:.]+\])\.?(?::\d+)?"
_URL_WORD_RE = re.compile(
    r"://|%2f%2f|[?&][\w.~%\[\]-]+=|\beyJ[\w-]+\.[\w-]+\."
    # the host after "//" tells an address from ".hack//SIGN", a path before "?" or "#" from "Dr.Stone?Nowy"
    rf"|(?<![\w:/])//(?:[^\s/@]*@)?{_HOST}(?![\w-])"
    rf"|(?<![\w./-]){_HOST}/[^\s?#]*[?#]\S*\w"
    rf"|(?<![\w./-])(?-i:(?=[^A-Z?#]+[?#])){_HOST}[?#]\S*\w",
    re.IGNORECASE,
)
# a header's value may hold spaces, so it ends with the text
_AUTH_HEADER_RE = re.compile(
    r"(?<![\w-])(?P<name>(?:(?:proxy-)?authorization|(?:x-)?api-key|x-auth-token)\s*:|(?:proxy-)?authorization\s*=)"
    r"(?P<gap>\s*)\S.*",
    re.IGNORECASE | re.DOTALL,
)
# a cookie needs a name=value pair, so a title like "Cookie: The Movie" stays
_COOKIE_RE = re.compile(r"(?<![\w-])(?P<name>(?:set-)?cookie\s*:)(?P<gap>\s*)[^\s=;,]+=\S.*", re.IGNORECASE | re.DOTALL)
_SCHEME_RE = re.compile(
    r"\b(?P<lead>(?P<name>bearer|basic)(?:\s|:|%20)+[\"'(]?)(?!(?:bearer|basic)(?:\s|:|%20))(?P<token>[\w.~+/=-]+)(?!<)",
    re.IGNORECASE,
)
# shapes no ordinary word of a title has, so "Basic Instinct" stays
_TOKEN_SHAPE_RE = re.compile(
    r"(?=.{6})(?:.*[A-Za-z]\d+[A-Za-z]|.*_|.*[A-Za-z0-9]=+$|(?:.*?[a-z][A-Z]){3}|.*[A-Za-z0-9]{20})|(?=.*\d).{16}"
)
_PAIR_START = (
    r"(?<![\w-])(?P<name>(?:x-)?(?:access|refresh|auth|session)[_-]?token|token|auth|signature|sig|password|passwd"
    r"|secret|(?:x-)?api[_-]?key|session(?:[_-]?id)?|sid|cf_clearance)(?P<eq>\s*=\s*)"
)
_PAIR_SCHEMES = r"(?:(?:bearer|basic)\s+)*"
# skips an already hidden quoted value, so the punctuation after it stays
_SECRET_PAIR_RE = re.compile(rf"{_PAIR_START}(?!{REDACTED}(?:[^\w\"']|\Z)){_PAIR_SCHEMES}\S+", re.IGNORECASE)
# an unclosed quote hides the rest, as the end of the secret is unknown
_QUOTED_PAIR_RE = re.compile(
    rf"""{_PAIR_START}{_PAIR_SCHEMES}(?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'(?:[^'\\]|\\.)*(?:'|\\?\Z))+""", re.IGNORECASE | re.DOTALL
)


def _redact_query(match: re.Match[str]) -> str:
    body = _PARAM_RE.sub(lambda m: f"{m['lead']}{m['name']}={REDACTED}", match["query"])
    return f"{match['sep']}{body}"


def redact_text(text: object) -> str:
    """Redact all query values and userinfo, keeping names/host/path; idempotent on its own output."""
    try:
        s = str(text)
    except Exception:
        return REDACTED
    s = _USERINFO_RE.sub(f"{REDACTED}@", s)
    return _QUERY_RE.sub(_redact_query, s)


def _is_user_and_password(token: str) -> bool:
    data = token.partition(".")[0].rstrip("=")
    try:
        text = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True).decode()
    except ValueError:
        return False
    return ":" in text and text.isprintable()


def _redact_scheme(match: re.Match[str]) -> str:
    token = match["token"].rstrip(".")
    sentence_end = match["token"][len(token) :]
    secret = token.isascii() and (
        _TOKEN_SHAPE_RE.match(token) is not None or (match["name"].lower() == "basic" and _is_user_and_password(token))
    )
    return f"{match['lead']}{REDACTED}{sentence_end}" if secret else match[0]


def _redact_pair(match: re.Match[str]) -> str:
    return f"{match['name']}{match['eq']}{REDACTED}"


def safe_label(text: str) -> str:
    """Replaces URLs and recognisable credentials only; a bare opaque token looks like any other word and stays."""
    # quoted values and headers first: a replacement inside one would hide where its value ends
    text = _QUOTED_PAIR_RE.sub(_redact_pair, text)
    for pattern in (_AUTH_HEADER_RE, _COOKIE_RE):
        text = pattern.sub(lambda m: f"{m['name']}{' ' if m['gap'] else ''}{REDACTED}", text)
    text = re.sub(r"\S+", lambda m: REDACTED if _URL_WORD_RE.search(m[0]) else m[0], text)
    text = _SCHEME_RE.sub(_redact_scheme, text)
    return _SECRET_PAIR_RE.sub(_redact_pair, text)


def display_host(url: str) -> str:
    """Bare hostname for messages, ``www.`` included; never a routing or host-health key."""
    return url_hostname(url) or UNKNOWN_HOST


def redact_header_value(name: str, value: object) -> str:
    if str(name).strip().lower() in SENSITIVE_HEADERS:
        return REDACTED
    return redact_text(value)


def redact_headers(headers: Mapping[str, object]) -> dict[str, str]:
    return {k: redact_header_value(k, v) for k, v in headers.items()}

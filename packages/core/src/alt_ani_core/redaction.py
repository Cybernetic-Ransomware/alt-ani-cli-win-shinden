"""Display-only redaction of URL query values and secret headers — never apply to request data."""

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

_URL_WORD_RE = re.compile(r"://|%3a%2f%2f|[?&][\w.~%\[\]-]+=|\beyJ[\w-]+\.[\w-]+\.", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?<![\w-])(?P<name>(?:proxy-)?authorization|(?:x-)?api-key|x-auth-token)\s*:\s*\S.*", re.IGNORECASE | re.DOTALL
)
# a cookie needs a name=value pair, so a title like "Cookie: The Movie" stays
_COOKIE_RE = re.compile(r"(?<![\w-])(?P<name>(?:set-)?cookie)\s*:\s*[^\s=;,]+=\S.*", re.IGNORECASE | re.DOTALL)
# a digit and 16 characters tell a credential from "Bearer of the …"
_SCHEME_RE = re.compile(r"\b(?P<name>bearer|basic)\s+(?=\S*\d)[\w.~+/=-]{16,}", re.IGNORECASE)
_SECRET_PAIR_RE = re.compile(
    r"(?<![\w-])(?P<name>(?:access|refresh|auth|session)[_-]?token|token|authorization|auth|signature|sig|password|passwd"
    r"|secret|(?:x-)?api[_-]?key|session(?:[_-]?id)?|sid|cf_clearance)(?P<eq>\s*=\s*)\S+",
    re.IGNORECASE,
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


def safe_label(text: str) -> str:
    """Replaces URLs and recognisable credentials only; a bare opaque token looks like any other word and stays."""
    # headers first: replacing a URL inside one would hide the rest of its value from these patterns
    for pattern in (_AUTH_HEADER_RE, _COOKIE_RE):
        text = pattern.sub(lambda m: f"{m['name']}: {REDACTED}", text)
    text = re.sub(r"\S+", lambda m: REDACTED if _URL_WORD_RE.search(m[0]) else m[0], text)
    text = _SCHEME_RE.sub(lambda m: f"{m['name']} {REDACTED}", text)
    return _SECRET_PAIR_RE.sub(lambda m: f"{m['name']}{m['eq']}{REDACTED}", text)


def display_host(url: str) -> str:
    """Bare hostname for messages, ``www.`` included; never a routing or host-health key."""
    return url_hostname(url) or UNKNOWN_HOST


def redact_header_value(name: str, value: object) -> str:
    if str(name).strip().lower() in SENSITIVE_HEADERS:
        return REDACTED
    return redact_text(value)


def redact_headers(headers: Mapping[str, object]) -> dict[str, str]:
    return {k: redact_header_value(k, v) for k, v in headers.items()}

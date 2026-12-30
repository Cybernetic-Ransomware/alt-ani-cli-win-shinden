"""Display-only redaction of URL query values and secret headers — never apply to request data."""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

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
# urlsplit leaves e.g. `\path` or `&sig=…` inside the hostname
_HOSTNAME_RE = re.compile(r"[\w.:-]+")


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


def display_host(url: str) -> str:
    """Bare hostname for messages, ``www.`` included; never a routing or host-health key."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # reading it is what validates it
        host = parts.hostname
    except ValueError, TypeError, AttributeError:
        return UNKNOWN_HOST
    if parts.scheme not in ("http", "https") or not host or not _HOSTNAME_RE.fullmatch(host):
        return UNKNOWN_HOST
    return host


def redact_header_value(name: str, value: object) -> str:
    if str(name).strip().lower() in SENSITIVE_HEADERS:
        return REDACTED
    return redact_text(value)


def redact_headers(headers: Mapping[str, object]) -> dict[str, str]:
    return {k: redact_header_value(k, v) for k, v in headers.items()}

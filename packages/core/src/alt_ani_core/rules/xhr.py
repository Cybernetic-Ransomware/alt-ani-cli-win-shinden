"""How a failed Shinden player API call ends the operation, and what may be said about it; reads only checked primitives."""

from dataclasses import dataclass
from enum import StrEnum

from alt_ani_core.errors import ShindenXhrError
from alt_ani_core.messages import MESSAGES
from alt_ani_core.rules.failure import CATEGORY_NO_STREAM_URL, CATEGORY_PARSER_DRIFT

_API = MESSAGES["api"]

STAGE_LOAD = "player_load"
STAGE_SHOW = "player_show"
STAGE_REFRESH = "token_refresh"

_PLAYERS_CHANGED_REASONS = frozenset({"player_not_listed", "player_is_honeypot"})

# Protection and auth states: the API refuses this client, not this player.
ACCESS_BLOCK_CODES = frozenset({"turnstile", "auth_required", "invalid_token", "konto_robot", "vpnp_limit", "ochrona_godz"})

_TRANSPORT_CATEGORIES = frozenset({"timeout", "network_error"})

CATEGORY_PLAYERS_CHANGED = "player_list_changed"
CATEGORY_CONTEXT_INVALID = "xhr_context_invalid"

_STAGES = frozenset({STAGE_LOAD, STAGE_SHOW, STAGE_REFRESH})
_CATEGORIES = _TRANSPORT_CATEGORIES | {
    "http_error",
    "unknown",
    CATEGORY_PARSER_DRIFT,
    CATEGORY_NO_STREAM_URL,
    CATEGORY_PLAYERS_CHANGED,
    CATEGORY_CONTEXT_INVALID,
}
_REASONS = _PLAYERS_CHANGED_REASONS | {
    "transport",
    "http_status",
    "api_error",
    "wait_missing",
    "wait_not_a_number",
    "wait_not_whole_seconds",
    "wait_negative",
    "wait_above_limit",
    "context_missing",
    "backend_unknown",
    "refresh_page_invalid",
    "refresh_auth_missing",
    "refresh_auth_malformed",
    "refresh_endpoint_missing",
    "refresh_endpoint_rejected",
    "no_iframe",
    "iframe_no_src",
    "unexpected_iframe_src",
}
_MAX_RETRY_AFTER_SEC = 366 * 24 * 3600


class XhrOutcome(StrEnum):
    NEXT_PLAYER = "next_player"
    ACCESS_BLOCKED = "access_blocked"
    SERVICE_UNAVAILABLE = "service_unavailable"
    API_PROTOCOL_ERROR = "api_protocol_error"
    PLAYERS_CHANGED = "players_changed"


@dataclass(frozen=True)
class XhrReport:
    """What may be shown or logged about a failed call; a field whose value is not one of ours is None."""

    stage: str | None
    category: str | None
    http_status: int | None
    api_code: str | None
    retry_after: int | None
    reason: str | None


def _one_of(value: object, known: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in known else None


def _integer(value: object, minimum: int, maximum: int) -> int | None:
    return value if type(value) is int and minimum <= value <= maximum else None


def status_number(value: object) -> int | None:
    """Accepts ``http.HTTPStatus`` too, as a plain int; a bool is no status."""
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 999:
        return int(value)
    return None


def known_api_code(code: object) -> str | None:
    """The server picks ``error.code``, and a token can look like a code, so only exact known values are kept."""
    return _one_of(code, ACCESS_BLOCK_CODES)


def xhr_report(err: ShindenXhrError) -> XhrReport:
    return XhrReport(
        stage=_one_of(err.stage, _STAGES),
        category=_one_of(err.category, _CATEGORIES),
        http_status=status_number(err.http_status),
        api_code=known_api_code(err.api_code),
        retry_after=_integer(err.retry_after, 0, _MAX_RETRY_AFTER_SEC),
        reason=_one_of(err.reason, _REASONS),
    )


def xhr_outcome(err: ShindenXhrError) -> XhrOutcome:
    """Fallback policy only; classification already happened when ``err`` was raised."""
    # not from the report: what may be shown must not decide what happens next
    status = status_number(err.http_status)
    if known_api_code(err.api_code) is not None or status in (401, 403, 429):
        return XhrOutcome.ACCESS_BLOCKED
    if _one_of(err.category, _TRANSPORT_CATEGORIES) or (status is not None and status >= 500):
        return XhrOutcome.SERVICE_UNAVAILABLE
    if _one_of(err.reason, _PLAYERS_CHANGED_REASONS):
        return XhrOutcome.PLAYERS_CHANGED
    if err.stage == STAGE_REFRESH:
        # the episode page backs every player, so a refresh failure (even a 404) is never one player's
        return XhrOutcome.API_PROTOCOL_ERROR
    if err.category == CATEGORY_NO_STREAM_URL or status in (404, 410):
        return XhrOutcome.NEXT_PLAYER
    # no api_code is known to be source-specific, so an unrecognised one stops rather than walks on
    return XhrOutcome.API_PROTOCOL_ERROR


def xhr_detail(err: ShindenXhrError) -> str:
    report = xhr_report(err)
    parts = []
    if report.http_status is not None and report.category == "http_error":
        parts.append(f"HTTP {report.http_status}")
    if report.api_code is not None:
        parts.append(f"code={report.api_code}")
    if report.category is not None and report.category in _TRANSPORT_CATEGORIES:
        parts.append(report.category)
    elif report.reason not in ("http_status", "api_error"):
        parts.append(f"reason={report.reason or 'unknown'}")
    return ", ".join(parts)


def stop_message(err: ShindenXhrError) -> str:
    """User-facing text built from local templates only — never the server's error.message."""
    key = {
        XhrOutcome.ACCESS_BLOCKED: "xhr_access_blocked",
        XhrOutcome.SERVICE_UNAVAILABLE: "xhr_unavailable",
        XhrOutcome.PLAYERS_CHANGED: "xhr_players_changed",
        XhrOutcome.NEXT_PLAYER: "xhr_next_player",
    }.get(xhr_outcome(err), "xhr_protocol")
    report = xhr_report(err)
    msg = _API[key].format(stage=report.stage or "unknown", detail=xhr_detail(err))
    if report.retry_after is not None:
        msg = f"{msg} {_API['retry_after_hint'].format(seconds=report.retry_after)}"
    return msg


def attempt_message(err: ShindenXhrError) -> str:
    """Why one source failed; like ``stop_message``, never the exception's own text."""
    message = stop_message(err)
    return f"{message} {_API['antibot_delay_hint']}" if err.reason == "no_iframe" else message

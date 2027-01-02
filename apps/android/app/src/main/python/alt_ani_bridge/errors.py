"""Every failure as a token-free error: ``code`` stable per condition, ``kind`` from a closed set; no exception crosses."""

import re
from typing import Any

from alt_ani_bridge.error_params import attempt, coded_params, spec_of
from alt_ani_core.errors import (
    AccessBlockedError,
    CriteriaMismatchError,
    EngineClosedError,
    ExecutorBusyError,
    ExecutorNotOwnerError,
    FreshResolveLimitError,
    HistoryBackupError,
    HistoryVersionError,
    InteractionRequiredError,
    InvalidTransitionError,
    OperationCancelled,
    PlaybackBlockedError,
    ReloadLimitError,
    ShindenError,
    ShindenXhrError,
    SourcesExhaustedError,
    StaleSessionError,
    StateConflictError,
    StorageError,
    UnknownRecordError,
)
from alt_ani_core.history.database import STORE_ERRORS
from alt_ani_core.rules.xhr import XhrOutcome, stop_message, xhr_outcome, xhr_report
from alt_ani_core.transport.api import HttpStatusError, TransportError

INVALID_INPUT = "invalid_input"
NOT_FOUND = "not_found"
CONFLICT = "conflict"
NO_MATCH = "no_match"
WAITING = "waiting"
CANCELLED = "cancelled"
CLOSED = "closed"
UNAVAILABLE = "unavailable"
ACCESS = "access"
STORAGE = "storage"
LIMIT = "limit"
INTERNAL = "internal"

KINDS = (
    INVALID_INPUT,
    NOT_FOUND,
    CONFLICT,
    NO_MATCH,
    WAITING,
    CANCELLED,
    CLOSED,
    UNAVAILABLE,
    ACCESS,
    STORAGE,
    LIMIT,
    INTERNAL,
)

_CAMEL = re.compile(r"(?<!^)(?=[A-Z])")

_BRIDGE_KINDS = {
    "bad_request": INVALID_INPUT,
    "unsupported_contract": INVALID_INPUT,
    "unknown_method": INVALID_INPUT,
    "unknown_engine": NOT_FOUND,
    "unknown_session": NOT_FOUND,
    "unknown_source": NOT_FOUND,
    "unknown_platform_object": NOT_FOUND,
    "operation_id_in_use": CONFLICT,
    "runtime.config_conflict": CONFLICT,
    "runtime.closing": CONFLICT,
    "platform.in_use": CONFLICT,
    "playback.not_open": CONFLICT,
    "executor.closing": CONFLICT,
    "session_closed": CLOSED,
    "transport_unavailable": UNAVAILABLE,
    "storage.not_configured": STORAGE,
}

# tuples: a membership test on them never needs a hashable value
_BLOCKS = ("cloudflare_challenge", "http_403")
_TRANSPORT_CODES = ("network_error", "timeout", "decode_error", "http_error")


class BridgeError(Exception):
    """A request the bridge itself rejects; the client gets the contract's text for ``code``, never ``message``."""

    def __init__(self, code: str, message: str, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params = params


def _error(
    code: str, kind: str, message: str, *, retryable: bool = False, params: dict[str, Any] | None = None, **more: Any
) -> dict[str, Any]:
    params = {**(params or {}), **more}
    return {"code": code, "kind": kind, "retryable": retryable, "message": message, "params": params}


def _bridge(exc: BridgeError) -> dict[str, Any]:
    spec = spec_of(exc.code)
    kind = _BRIDGE_KINDS.get(exc.code) if spec is not None else None
    if spec is None or kind is None:
        return _error("internal", INTERNAL, type(exc).__name__)
    params = coded_params(exc.code, exc.params)
    message = spec.message
    if exc.code == "bad_request":
        message = f"invalid request field {params.get('field') or '<request>'}: {params.get('problem', 'invalid')}"
    return _error(exc.code, kind, message, params=params)


def _xhr(exc: ShindenXhrError) -> dict[str, Any]:
    outcome, report = xhr_outcome(exc), xhr_report(exc)
    return _error(
        f"xhr_{outcome.value}",
        UNAVAILABLE,
        stop_message(exc),
        retryable=outcome is XhrOutcome.SERVICE_UNAVAILABLE,
        stage=report.stage,
        api_code=report.api_code,
        http_status=report.http_status,
        retry_after=report.retry_after,
        reason=report.reason,
    )


def _http_status(exc: HttpStatusError) -> dict[str, Any]:
    status = exc.status if type(exc.status) is int and 100 <= exc.status <= 999 else None
    if status is None:
        return _error("http_status", UNAVAILABLE, "HTTP error")
    if status == 403:
        return _error("access_blocked", ACCESS, "HTTP 403", block="http_403")
    return _error("http_status", UNAVAILABLE, f"HTTP {status}", retryable=status >= 500, status=status)


def _engine(exc: ShindenError) -> dict[str, Any]:
    kind, spec = _engine_kind(exc), spec_of(exc.code)
    if spec is None:
        name = type(exc).__name__
        return _error(_CAMEL.sub("_", name.removesuffix("Error")).lower(), kind, name)
    code = str(exc.code)
    return _error(code, kind, spec.message, retryable=code == "storage.unavailable", params=coded_params(code, exc.params))


def _engine_kind(exc: ShindenError) -> str:
    if isinstance(exc, UnknownRecordError):
        return NOT_FOUND
    if isinstance(exc, StateConflictError | InvalidTransitionError | ExecutorBusyError | ExecutorNotOwnerError):
        return CONFLICT
    if isinstance(exc, CriteriaMismatchError):
        return NO_MATCH
    if isinstance(exc, InteractionRequiredError):
        return WAITING
    if isinstance(exc, PlaybackBlockedError):
        return WAITING if exc.code == "network.cellular_consent_required" else UNAVAILABLE
    if isinstance(exc, StorageError):
        return STORAGE
    if isinstance(exc, ReloadLimitError | FreshResolveLimitError):
        return LIMIT
    if isinstance(exc, HistoryVersionError | HistoryBackupError):
        return INTERNAL
    if isinstance(exc, EngineClosedError):
        return CLOSED
    return UNAVAILABLE


def describe(exc: BaseException) -> dict[str, Any]:
    """Messages come from our own templates: an exception's text may hold a URL, a path or client input."""
    if isinstance(exc, OperationCancelled):
        return _error("cancelled", CANCELLED, "operation cancelled")
    if isinstance(exc, StaleSessionError):
        return _error("stale_session", CLOSED, "the engine's access changed or it was closed", retryable=True)
    if isinstance(exc, BridgeError):
        return _bridge(exc)
    if isinstance(exc, EngineClosedError):
        return _error("engine_closed", CLOSED, "the engine is closed")
    if isinstance(exc, ShindenXhrError):
        return _xhr(exc)
    if isinstance(exc, AccessBlockedError):
        block = {"block": exc.kind} if exc.kind in _BLOCKS else {}
        return _error("access_blocked", ACCESS, "the site blocked access to this page", params=block)
    if isinstance(exc, SourcesExhaustedError):
        attempts = [attempt(a.source.online_id, a.host, a.error) for a in exc.attempts]
        return _error("sources_exhausted", UNAVAILABLE, "no source gave a stream", attempts=attempts)
    if isinstance(exc, HttpStatusError):
        return _http_status(exc)
    if isinstance(exc, TransportError):
        code = exc.kind if exc.kind in _TRANSPORT_CODES else TransportError.kind
        return _error(code, UNAVAILABLE, code, retryable=True)
    if isinstance(exc, ShindenError):
        return _engine(exc)
    if isinstance(exc, STORE_ERRORS):
        # the database file could not be read or written now (locked, full disk)
        return _error("history.unavailable", STORAGE, type(exc).__name__, retryable=True)
    return _error("internal", INTERNAL, type(exc).__name__)

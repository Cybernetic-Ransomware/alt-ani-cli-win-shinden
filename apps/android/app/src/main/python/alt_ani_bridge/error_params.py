"""What an error may say: per code, a fixed message and the params whose values pass their own check; the rest is left out."""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from alt_ani_bridge.contract import CONTRACT, FIELD_NAMES
from alt_ani_core.errors import ShindenError
from alt_ani_core.models import FallbackPolicy, Purpose
from alt_ani_core.redaction import UNKNOWN_HOST, display_host
from alt_ani_core.rules.episodes import MODES
from alt_ani_core.rules.xhr import status_number
from alt_ani_core.state import AlternativesPolicy, DownloadNetwork, ItemStatus, JobState, NetworkKind

Check = Callable[[object], bool]

PROBLEMS = frozenset(
    {
        "missing",
        "null",
        "wrong_type",
        "unknown_field",
        "unknown_value",
        "out_of_range",
        "too_large",
        "not_finite",
        "malformed_json",
        "not_a_string",
        "not_an_object",
        "empty",
        "not_in_listing",
        "unknown_format",
        "other_episode",
        "no_playback_selection",
        "invalid_criteria",
        "invalid_preferences",
        "unsupported_platform_object",
        "wrong_platform_object",
    }
)

# also keeps json.dumps away from NaN and Infinity: neither compares as being inside the range
_MAX_NUMBER = 2**53
_FIELD_RE = re.compile(r"([a-z_]+)(?:\[[0-9]{1,5}\])?|[0-9]{1,5}")


def integer(value: object) -> bool:
    return type(value) is int and -_MAX_NUMBER <= value <= _MAX_NUMBER


def number(value: object) -> bool:
    return (type(value) is int or type(value) is float) and -_MAX_NUMBER <= value <= _MAX_NUMBER


def _status(value: object) -> bool:
    return status_number(value) is not None


def _matches(pattern: str) -> Check:
    compiled = re.compile(pattern)
    return lambda value: isinstance(value, str) and compiled.fullmatch(value) is not None


def _values(*groups: type[StrEnum] | Iterable[str]) -> Check:
    known = frozenset(str(value) for group in groups for value in group)
    return lambda value: isinstance(value, str) and value in known


def _list_of(check: Check) -> Check:
    return lambda value: isinstance(value, list) and all(check(item) for item in value)


def _any_of(*checks: Check) -> Check:
    return lambda value: any(check(value) for check in checks)


def _field(value: object) -> bool:
    """A path of documented request names and list positions; the empty path is the request itself."""
    if not isinstance(value, str):
        return False
    matches = [_FIELD_RE.fullmatch(part) for part in value.split(".")] if value else []
    return all(m is not None and (m[1] is None or m[1] in FIELD_NAMES) for m in matches)


def host(value: object) -> bool:
    """A bare host name: no scheme, login, port, path or query."""
    if not isinstance(value, str):
        return False
    if value == UNKNOWN_HOST:
        return True
    return ("." in value or ":" in value) and display_host(
        f"https://[{value}]/" if ":" in value else f"https://{value}/"
    ) == value


_TYPES = ("string", "integer", "number", "boolean", "object", "array", "best or max:<height>", "file_store", "export_target")
_CHOICES = ("fs", "platform", "directory", "fail", "rename")
_EXPECTED = _values(
    _TYPES, _CHOICES, MODES, NetworkKind, DownloadNetwork, ItemStatus, JobState, Purpose, FallbackPolicy, AlternativesPolicy
)
_HEX_ID = "[0-9a-f]{32}"
opaque_id = _matches(_HEX_ID)
site_id = _matches("[0-9]{1,19}")
_scope = _values(("host", "shinden"))
_JOB_REQUESTS = ("retry", "allow_cellular", "choose_source", "retry_interaction", "settle", "forget")

INTERACTION: Mapping[str, Check] = {"scope": _scope, "host": host, "online_id": site_id}
_EPISODE: Mapping[str, Check] = {"series_id": site_id, "number": number}
_STORAGE: Mapping[str, Check] = {
    "errno": integer,
    "backend": _values(("fs",)),
    "reason": _values(("api_level", "api_level_unknown")),
}


@dataclass(frozen=True)
class Spec:
    message: str
    params: Mapping[str, Check] = field(default_factory=dict)


SPECS: Mapping[str, Spec] = {
    "bad_request": Spec(
        "invalid request",
        {
            "field": _field,
            "problem": _values(PROBLEMS),
            "expected": _any_of(_EXPECTED, _list_of(_EXPECTED)),
            "limit": integer,
            "minimum": number,
            "numbers": _list_of(number),
        },
    ),
    "unsupported_contract": Spec(
        "unsupported contract major version",
        {"requested": _matches(r"[0-9]{1,3}(\.[0-9]{1,3}){0,2}"), "supported": _values((CONTRACT,))},
    ),
    "unknown_method": Spec("no such method"),
    "unknown_engine": Spec("no such engine", {"engine_id": opaque_id}),
    "unknown_session": Spec("no such episode session", {"session_id": opaque_id}),
    "unknown_source": Spec("no such source in this episode session", {"online_id": site_id}),
    "unknown_platform_object": Spec("no such platform object", {"handle": opaque_id}),
    "operation_id_in_use": Spec("an operation with this id is still running"),
    "runtime.config_conflict": Spec(
        "the runtime of this database has another configuration",
        {"field": _values(("storage", "cache_dir", "access", "network"))},
    ),
    "runtime.closing": Spec("the runtime of this database is closing"),
    "platform.in_use": Spec("the platform object is still in use", {"handle": opaque_id, "uses": integer}),
    "playback.not_open": Spec("this playback session is not the open viewing", {"playback_session": opaque_id}),
    "session_closed": Spec(
        "the episode session was closed while the operation was running",
        {
            "session_id": opaque_id,
            "closed_by": _values(("close_engine", "close_session", "set_access", "network_changed")),
        },
    ),
    "transport_unavailable": Spec("no HTTP transport is available on this platform"),
    "storage.not_configured": Spec("this runtime was created without a file store"),
    "state.conflict": Spec(
        "the record changed since it was read", {"expected": integer, "found": integer, "job_id": opaque_id, **_EPISODE}
    ),
    "state.unknown_job": Spec("no such job", {"job_id": opaque_id}),
    "state.unknown_item": Spec("no such offline item", {"item_id": opaque_id}),
    "state.unknown_episode": Spec("no such episode", _EPISODE),
    "state.invalid_transition": Spec(
        "the record's state does not allow this action",
        {
            "job_id": opaque_id,
            "item_id": opaque_id,
            "state": _values(JobState, ItemStatus),
            "requested": _values(JobState, ItemStatus, _JOB_REQUESTS),
        },
    ),
    "state.finalizing": Spec(
        "the job is publishing its file", {"job_id": opaque_id, "requested": _values(JobState, _JOB_REQUESTS)}
    ),
    "state.locator_reserved": Spec("the file's place is reserved by a job", {"item_id": opaque_id, "job_id": opaque_id}),
    "state.locator_in_use": Spec(
        "the file's place is in use",
        {
            "job_id": opaque_id,
            "item_id": opaque_id,
            "holder": _matches(f"(job|offline item|pending removal) {_HEX_ID}"),
            "status": _values(ItemStatus, ("reserved", "removing")),
        },
    ),
    "state.identity_mismatch": Spec("the file is not the recorded one", {"item_id": opaque_id}),
    "state.executor_not_owner": Spec("another executor owns this database"),
    "executor.busy": Spec("another executor is running on this database"),
    "executor.closing": Spec("the executor is closing"),
    "history.newer_schema": Spec("the database is from a newer version", {"found": integer, "supported": integer}),
    "history.backup_failed": Spec("the database could not be backed up before its migration", {"version": integer}),
    "episode.reload_limit": Spec("the episode was already reloaded", {"number": number}),
    "episode.fresh_resolve_limit": Spec("no fresh resolutions are left for this source", {"limit": integer}),
    "episode.embeds_mismatch": Spec("the episode page's players and embeds do not match"),
    "episode.player_not_listed": Spec("the player is not on this episode page"),
    "series.age_gate": Spec("the series needs an age confirmation"),
    "criteria.no_match": Spec("nothing matches the criteria", {"reason": _values(("audio", "subs", "quality"))}),
    "network.offline": Spec("the device is offline"),
    "network.cellular_consent_required": Spec("watching on mobile data needs consent", _EPISODE),
    "interaction.required": Spec("the site needs the user's interaction", INTERACTION),
    **{
        f"storage.{name}": Spec(f"the file store failed: {name}", _STORAGE)
        for name in (
            "no_space",
            "access_denied",
            "in_use",
            "target_exists",
            "outside_root",
            "unavailable",
            "no_atomic_publish",
            "failed",
        )
    },
}

_RETRIES: Mapping[str, Check] = {"retries": integer}
_RESUME_REASONS = (
    "no_validator",
    "different_source",
    "evidence_mismatch",
    "variant_changed",
    "restart_requested",
    "resource_changed",
    "range_ignored",
    "segment_changed",
    "unexpected_path",
    "unsupported_protocol",
    "partial_shorter_than_checkpoint",
    "playlist_changed",
    "manifest_unavailable",
)
_TRANSFER_CATEGORIES = (
    "unknown",
    "timeout",
    "network_error",
    "http_error",
    "missing_output",
    "size_mismatch",
    *(code for code in SPECS if code.startswith("storage.")),
)
# what a job's ``last_error`` may hold besides the codes above
JOB_PARAMS: Mapping[str, Mapping[str, Check]] = {
    "job.interrupted": {},
    "storage.location_conflict": {},
    "transfer.timeout": _RETRIES,
    "transfer.network_error": _RETRIES,
    "transfer.in_use": _RETRIES,
    "transfer.http_error": {"http_status": _status, **_RETRIES},
    "transfer.source_refused": {"http_status": _status, **_RETRIES},
    "transfer.failed": {"category": _values(_TRANSFER_CATEGORIES)},
    "transfer.empty": {},
    "transfer.missing_output": {},
    "store.busy": {},
    "store.unavailable": _RETRIES,
    "network.lost": {},
    "source.unavailable": _RETRIES,
    "source.exhausted": {},
    "source.gone": {},
    "resume.impossible": {"reason": _values(_RESUME_REASONS)},
    "resume.source_unavailable": {},
    "recovery.evidence_missing": {},
    "executor.unexpected": {},
    "executor.shutdown": {},
    "executor.stop": {},
    "executor.lost": {},
    "executor.store_unreadable": {},
}

_RESULT_CODES = _values(
    ("cancelled", "not_deleting", "foreign_file_kept", "missing", "identity_mismatch", "restored"), ItemStatus
)
UNKNOWN = "unknown"


def _checked(params: object, checks: Mapping[str, Check]) -> dict[str, Any]:
    if not isinstance(params, Mapping):
        return {}
    passed = {key: params[key] for key, check in checks.items() if key in params and check(params[key])}
    return {key: status_number(value) if checks[key] is _status else value for key, value in passed.items()}


def spec_of(code: object) -> Spec | None:
    return SPECS.get(code) if isinstance(code, str) else None


def coded_params(code: str, params: object) -> dict[str, Any]:
    return _checked(params, SPECS[code].params)


def job_error(code: object, params: object) -> dict[str, Any]:
    """A stored code this version does not know becomes ``unknown`` without params."""
    if isinstance(code, str) and code in JOB_PARAMS:
        return {"code": code, "params": _checked(params, JOB_PARAMS[code])}
    if spec_of(code) is None:
        return {"code": UNKNOWN, "params": {}}
    return {"code": code, "params": coded_params(str(code), params)}


def interaction(params: object) -> dict[str, Any]:
    return dict.fromkeys(INTERACTION) | _checked(params, INTERACTION)


def result_code(code: object) -> str | None:
    if code is None:
        return None
    return str(code) if _RESULT_CODES(code) or spec_of(code) is not None else UNKNOWN


def _engine_errors(cls: type[ShindenError] = ShindenError) -> Iterable[str]:
    yield cls.__name__
    for sub in cls.__subclasses__():
        yield from _engine_errors(sub)


def attempt(online_id: object, host_name: object, error: object) -> dict[str, Any]:
    return {
        "online_id": online_id if site_id(online_id) else None,
        "host": host_name if host(host_name) else None,
        "error": error if isinstance(error, str) and error in _engine_errors() else ShindenError.__name__,
    }

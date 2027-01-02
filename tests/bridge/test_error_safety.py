"""Nothing a client, a server, a stored row or an exception text brings in leaves through an error or a notice."""

import json
import math
import uuid
from dataclasses import replace
from http import HTTPStatus
from unittest.mock import patch

import pytest

from alt_ani_bridge.errors import BridgeError, describe
from alt_ani_bridge.methods.library import batch
from alt_ani_core import errors as core_errors
from alt_ani_core.history.queue import SqliteDownloadQueue
from alt_ani_core.models import PlayerEntry, SourceAttempt
from alt_ani_core.services import episode_session
from alt_ani_core.services.offline.library import ItemResult, ResultKind
from alt_ani_core.state import JobError, WaitReason
from alt_ani_core.testing import FakeResponse
from alt_ani_core.transport.api import HttpStatusError, NetworkError

from .conftest import EPISODE_URL, SERIES, V2Client, ep, episode_html

CODE = "OpaqueC5g_X9.a-7"
HIDDEN = "HiddenMessageC5g"
XHR_BODY = json.dumps({"error": {"code": CODE, "message": HIDDEN, "retry_after": 300}})
RETRY_120 = {"Retry-After": "120"}
JOB_ID = uuid.uuid4().hex


def carriers(value: object, marker: str, path: str = "$") -> list[str]:
    """Where the marker is, keys included."""
    if isinstance(value, dict):
        keys = [f"{path}<key>" for key in value if marker in str(key)]
        return keys + [hit for key, item in value.items() for hit in carriers(item, marker, f"{path}.{key}")]
    if isinstance(value, list):
        return [hit for i, item in enumerate(value) for hit in carriers(item, marker, f"{path}[{i}]")]
    return [path] if marker in str(value) else []


def call(client, method: str, text: str) -> dict:
    """Strict parsing: NaN and Infinity are not JSON."""

    def refuse(name: str):
        raise AssertionError(f"{name} is not JSON")

    return json.loads(client.bridge.call(method, text), parse_constant=refuse)


def test_carriers_finds_keys_values_and_list_items():
    assert carriers({"a": [1, {"xMx": "M"}], "b": "-M-"}, "M") == ["$.a[1]<key>", "$.a[1].xMx", "$.b"]
    assert carriers({"a": None}, "M") == []


class TestClientInput:
    def test_unknown_top_level_field(self, v2):
        error = call(v2, "bridge_info", '{"OpaqueFieldC5g":1}')["error"]
        assert carriers(error, "OpaqueFieldC5g") == []
        assert (error["code"], error["kind"]) == ("bad_request", "invalid_input")
        assert error["params"] == {"field": "", "problem": "unknown_field"}

    @pytest.mark.parametrize(
        ("method", "payload", "field"),
        [
            ("preferences_update", {"changes": {"OpaqueFieldC5g": 1}, "expected_revision": 0}, "changes"),
            ("open_episode", {"episode": {**ep(1), "OpaqueFieldC5g": 1}}, "episode"),
            (
                "queue_preview",
                {"series": SERIES, "episodes": [ep(1), {**ep(2), "OpaqueFieldC5g": 1}], "selection": {"mode": "unwatched"}},
                "episodes.1",
            ),
        ],
    )
    def test_unknown_nested_field_names_its_object(self, v2, method, payload, field):
        error = v2.error(method, **payload)
        assert carriers(error, "OpaqueFieldC5g") == []
        assert error["params"] == {"field": field, "problem": "unknown_field"}
        assert field in error["message"]

    def test_unknown_method(self, v2):
        error = call(v2, "OpaqueMethodC5g", "{}")["error"]
        assert carriers(error, "OpaqueMethodC5g") == []
        assert (error["code"], error["kind"], error["params"]) == ("unknown_method", "invalid_input", {})

    @pytest.mark.parametrize("version", ["OpaqueVersionC5g", "1.OpaqueVersionC5g", "1.0 OpaqueVersionC5g"])
    def test_unsupported_version_text_is_not_returned(self, v2, version):
        error = call(v2, "bridge_info", json.dumps({"contract": version}))["error"]
        assert carriers(error, "OpaqueVersionC5g") == []
        assert (error["code"], error["params"]) == ("unsupported_contract", {"supported": "2.1"})

    def test_a_version_number_is_returned(self, v2):
        error = call(v2, "bridge_info", '{"contract":"3.0"}')["error"]
        assert error["params"] == {"requested": "3.0", "supported": "2.1"}

    @pytest.mark.parametrize(
        ("method", "payload", "code", "key"),
        [
            ("history_watch", {"engine_id": "OpaqueIdC5g"}, "unknown_engine", "engine_id"),
            ("select", {"session_id": "OpaqueIdC5g"}, "unknown_session", "session_id"),
            ("queue_job", {"job_id": "OpaqueIdC5g"}, "state.unknown_job", "job_id"),
            ("library_item", {"item_id": "OpaqueIdC5g"}, "state.unknown_item", "item_id"),
            (
                "library_export",
                {"item_ids": [], "target": {"kind": "platform", "handle": "OpaqueIdC5g"}},
                "unknown_platform_object",
                "handle",
            ),
            (
                "playback_allow_cellular",
                {"playback_session": {"id": "OpaqueIdC5g", "series_id": "7", "number": 1}},
                "playback.not_open",
                "playback_session",
            ),
        ],
    )
    def test_ids_are_returned_only_in_their_own_format(self, v2, method, payload, code, key):
        error = v2.error(method, **payload)
        assert carriers(error, "OpaqueIdC5g") == []
        assert (error["code"], error["params"]) == (code, {})

        known = uuid.uuid4().hex
        error = call(v2, method, json.dumps({"engine_id": v2.engine_id} | payload).replace("OpaqueIdC5g", known))["error"]
        assert (error["code"], error["params"]) == (code, {key: known})

    def test_unknown_source(self, client):
        session_id = client.data("open_episode", episode=client.episode)["session_id"]
        error = client.error("resolve", session_id=session_id, online_id="OpaqueIdC5g")
        assert carriers(error, "OpaqueIdC5g") == []
        assert (error["code"], error["params"]) == ("unknown_source", {})
        assert client.error("resolve", session_id=session_id, online_id="42")["params"] == {"online_id": "42"}

    def test_released_handle(self, v2):
        error = json.loads(v2.bridge.release_platform_object("OpaqueIdC5g"))["error"]
        assert carriers(error, "OpaqueIdC5g") == []
        assert (error["code"], error["params"]) == ("unknown_platform_object", {})

    def test_closing_runtime_does_not_name_its_database(self, v2):
        (runtime,) = v2.bridge._runtimes.values()
        runtime.closing = True
        try:
            error = V2Client(v2.bridge, v2.transport, None, v2.tmp_path).create(push=False)["error"]
        finally:
            runtime.closing = False
        assert carriers(error, "history.db") == []
        assert (error["code"], error["kind"], error["params"]) == ("runtime.closing", "conflict", {})


def _raise_from_queue(v2, exc: BaseException) -> dict:
    with patch.object(SqliteDownloadQueue, "get", side_effect=exc):
        return call(v2, "queue_job", json.dumps({"engine_id": v2.engine_id, "job_id": JOB_ID}))["error"]


class TestEngineErrors:
    """Hand-built exceptions: what would happen if a producer let something through."""

    def test_message_text_is_never_used(self, v2):
        error = _raise_from_queue(
            v2, core_errors.StateConflictError("TextC5g Cookie: sid=x").coded("state.conflict", expected=3, found=4)
        )
        assert carriers(error, "TextC5g") == []
        assert (error["code"], error["kind"], error["params"]) == ("state.conflict", "conflict", {"expected": 3, "found": 4})
        assert error["message"]

    def test_foreign_keys_and_unsafe_values_under_known_keys(self, v2):
        error = _raise_from_queue(
            v2,
            core_errors.StateConflictError("x").coded(
                "state.conflict", KeyC5g=1, other="ValueC5g", job_id="JobC5g", series_id="https://h/?s=SeriesC5g", expected=3
            ),
        )
        assert [carriers(error, m) for m in ("KeyC5g", "ValueC5g", "JobC5g", "SeriesC5g")] == [[]] * 4
        assert error["params"] == {"expected": 3}

    @pytest.mark.parametrize("bad", [True, math.nan, math.inf, "3", 3.5, [3], {"a": 3}, None])
    def test_a_revision_is_an_integer(self, v2, bad):
        error = _raise_from_queue(v2, core_errors.StateConflictError("x").coded("state.conflict", expected=bad, found=4))
        assert error["params"] == {"found": 4}

    @pytest.mark.parametrize("bad", [True, math.nan, math.inf, "1"])
    def test_an_episode_number_is_finite(self, v2, bad):
        exc = core_errors.UnknownRecordError("x").coded("state.unknown_episode", series_id="7", number=bad)
        assert _raise_from_queue(v2, exc)["params"] == {"series_id": "7"}
        exc = core_errors.UnknownRecordError("x").coded("state.unknown_episode", series_id="7", number=5.5)
        assert _raise_from_queue(v2, exc)["params"] == {"series_id": "7", "number": 5.5}

    def test_unknown_code_falls_back_to_the_class(self, v2):
        error = _raise_from_queue(v2, core_errors.StorageError("x").coded("storage.CodeC5g", errno=13))
        assert carriers(error, "CodeC5g") == []
        assert (error["code"], error["kind"], error["retryable"], error["params"]) == ("storage", "storage", False, {})

    def test_parameters_that_are_no_mapping(self, v2):
        exc = core_errors.StorageError("x").coded("storage.no_space")
        exc.params = "ParamsC5g"
        error = _raise_from_queue(v2, exc)
        assert (error["code"], error["params"], carriers(error, "ParamsC5g")) == ("storage.no_space", {}, [])

    def test_useful_values_survive(self, v2):
        cases = [
            (core_errors.StorageError("x").coded("storage.access_denied", errno=13), {"errno": 13}),
            (core_errors.CriteriaMismatchError("x").coded("criteria.no_match", reason="subs"), {"reason": "subs"}),
            (
                core_errors.InvalidTransitionError("x").coded(
                    "state.invalid_transition", job_id=JOB_ID, state="completed", requested="retry"
                ),
                {"job_id": JOB_ID, "state": "completed", "requested": "retry"},
            ),
            (
                core_errors.InteractionRequiredError("x").coded(
                    "interaction.required", scope="host", host="host.example", online_id="42"
                ),
                {"scope": "host", "host": "host.example", "online_id": "42"},
            ),
            (
                core_errors.StateConflictError("x").coded(
                    "state.locator_in_use", job_id=JOB_ID, holder=f"offline item {JOB_ID}", status="available"
                ),
                {"job_id": JOB_ID, "holder": f"offline item {JOB_ID}", "status": "available"},
            ),
            (
                core_errors.HistoryVersionError("x").coded("history.newer_schema", found=9, supported=4),
                {"found": 9, "supported": 4},
            ),
        ]
        for exc, params in cases:
            assert _raise_from_queue(v2, exc)["params"] == params, exc.code

    @pytest.mark.parametrize("host", ["https://h.example/?s=HostC5g", "h.example/HostC5g", "HostC5g", "u:HostC5g@h.example", 5])
    def test_a_host_is_a_bare_name(self, v2, host):
        exc = core_errors.InteractionRequiredError("x").coded(
            "interaction.required", scope="ScopeC5g", host=host, online_id="x1"
        )
        error = _raise_from_queue(v2, exc)
        assert (error["params"], carriers(error, "C5g")) == ({}, [])

    def test_special_branches(self, v2):
        for exc, code, params in (
            (core_errors.AccessBlockedError("TextC5g", kind="KindC5g"), "access_blocked", {}),
            (core_errors.EngineClosedError("TextC5g"), "engine_closed", {}),
            (HttpStatusError(503, url="https://h/?s=UrlC5g"), "http_status", {"status": 503}),
            (HttpStatusError("StatusC5g"), "http_status", {}),
        ):
            error = _raise_from_queue(v2, exc)
            assert (error["code"], error["params"], carriers(error, "C5g")) == (code, params, []), code

    def test_transport_kind_is_one_of_ours(self):
        exc = NetworkError("x")
        exc.kind = "KindC5g"
        assert describe(exc) == {
            "code": "network_error",
            "kind": "unavailable",
            "retryable": True,
            "message": "network_error",
            "params": {},
        }


class TestBridgeErrors:
    def test_message_and_params_are_built_from_checked_values(self):
        error = describe(BridgeError("unknown_engine", "TextC5g", engine_id="IdC5g", KeyC5g="ValueC5g"))
        assert (error["code"], error["kind"], error["params"], carriers(error, "C5g")) == (
            "unknown_engine",
            "not_found",
            {},
            [],
        )

    def test_unknown_code_is_internal(self):
        error = describe(BridgeError("CodeC5g", "TextC5g", field="FieldC5g"))
        assert error == {"code": "internal", "kind": "internal", "retryable": False, "message": "BridgeError", "params": {}}

    @pytest.mark.parametrize(
        ("params", "kept"),
        [
            ({"field": "plan.criteria.subs", "problem": "missing"}, {"field": "plan.criteria.subs", "problem": "missing"}),
            ({"field": "item_ids[3]", "problem": "empty"}, {"field": "item_ids[3]", "problem": "empty"}),
            ({"field": "plan.FieldC5g", "problem": "missing"}, {"problem": "missing"}),
            ({"field": "item_ids[C5g]", "problem": "empty"}, {"problem": "empty"}),
            ({"field": "kind", "problem": "ProblemC5g"}, {"field": "kind"}),
            ({"field": "kind", "expected": ["wifi", "ItemC5g"]}, {"field": "kind"}),
            ({"field": "kind", "expected": ["wifi", 1]}, {"field": "kind"}),
            ({"field": "kind", "expected": ["wifi", "offline"]}, {"field": "kind", "expected": ["wifi", "offline"]}),
            ({"field": "max", "limit": True, "minimum": math.nan}, {"field": "max"}),
            ({"field": "max", "limit": 500, "minimum": 1}, {"field": "max", "limit": 500, "minimum": 1}),
            ({"field": "selection.numbers", "numbers": [1.0, math.inf]}, {"field": "selection.numbers"}),
            ({"field": "selection.numbers", "numbers": [1.0, 5.5]}, {"field": "selection.numbers", "numbers": [1.0, 5.5]}),
        ],
    )
    def test_bad_request(self, params, kept):
        error = describe(BridgeError("bad_request", "TextC5g", **params))
        assert error["params"] == kept
        assert carriers(error, "C5g") == []
        json.dumps(error, allow_nan=False)


def _open(client) -> tuple[str, list[dict]]:
    data = client.data("open_episode", episode=client.episode)
    return data["session_id"], data["sources"]


def _xhr_reply(client, status: int, stage: str = "player_load") -> None:
    client.transport.route(
        lambda request: f"/{stage}" in request.url, FakeResponse(status_code=status, headers=RETRY_120, text=XHR_BODY)
    )


class TestXhr:
    def test_unknown_api_code_in_an_error(self, client):
        session_id, sources = _open(client)
        _xhr_reply(client, 429)
        error = client.error("resolve", session_id=session_id, online_id=sources[0]["online_id"])
        assert (carriers(error, CODE), carriers(error, HIDDEN)) == ([], [])
        assert (error["code"], error["kind"], error["retryable"]) == ("xhr_access_blocked", "unavailable", False)
        assert error["params"] == {
            "stage": "player_load",
            "api_code": None,
            "http_status": 429,
            "retry_after": 120,
            "reason": "api_error",
        }
        assert "HTTP 429" in error["message"] and "120 s" in error["message"]

    def test_unknown_api_code_in_a_successful_probe(self, client):
        session_id, _sources = _open(client)
        _xhr_reply(client, 503, "player_show")
        stopped = client.data("probe_hosts", session_id=session_id)["stopped"]
        assert (carriers(stopped, CODE), carriers(stopped, HIDDEN)) == ([], [])
        assert (stopped["code"], stopped["retryable"]) == ("xhr_service_unavailable", True)
        assert (stopped["params"]["stage"], stopped["params"]["http_status"]) == ("player_show", 503)

    @pytest.mark.parametrize("stage", ["player_load", "player_show"])
    @pytest.mark.parametrize(
        ("status", "code", "retryable"),
        [
            (403, "xhr_access_blocked", False),
            (429, "xhr_access_blocked", False),
            (404, "sources_exhausted", False),
            (410, "sources_exhausted", False),
            (503, "xhr_service_unavailable", True),
        ],
    )
    def test_an_http_status_enum_is_the_same_status(self, client, stage, status, code, retryable):
        session_id, sources = _open(client)
        errors = []
        for value in (status, HTTPStatus(status)):
            _xhr_reply(client, value, stage)
            errors.append(client.error("resolve", session_id=session_id, online_id=sources[0]["online_id"]))
        assert errors[0] == errors[1]
        assert (errors[1]["code"], errors[1]["retryable"]) == (code, retryable)
        if code != "sources_exhausted":
            assert errors[1]["params"]["http_status"] == status

    def test_unsafe_fields_of_a_hand_built_error(self):
        exc = core_errors.ShindenXhrError(
            "TextC5g",
            stage="StageC5g",
            category="CategoryC5g",
            reason="ReasonC5g",
            http_status="StatusC5g",
            api_code=["CodeC5g"],
            retry_after="RetryC5g",
        )
        error = describe(exc)
        assert carriers(error, "C5g") == []
        assert (error["code"], set(error["params"].values())) == ("xhr_api_protocol_error", {None})

    def test_next_player_reports_the_attempt_and_the_source_event(self, client):
        session_id, sources = _open(client)
        _xhr_reply(client, 404)
        error = client.error("resolve", session_id=session_id, online_id=sources[0]["online_id"])
        assert error["code"] == "sources_exhausted"
        assert error["params"]["attempts"] == [{"online_id": sources[0]["online_id"], "host": None, "error": "ShindenXhrError"}]
        assert carriers(error, CODE) == []


class TestHttpStatus:
    def test_an_enum_status(self):
        forbidden = describe(HttpStatusError(HTTPStatus.FORBIDDEN))
        assert (forbidden["code"], forbidden["params"]) == ("access_blocked", {"block": "http_403"})
        unavailable = describe(HttpStatusError(HTTPStatus.SERVICE_UNAVAILABLE))
        assert (unavailable["code"], unavailable["retryable"]) == ("http_status", True)
        assert type(unavailable["params"]["status"]) is int and unavailable["params"] == {"status": 503}

    @pytest.mark.parametrize("status", [True, "503", 503.0, 99, 1000, None, [503]])
    def test_anything_else_is_no_status(self, status):
        error = describe(HttpStatusError(status))
        assert (error["code"], error["retryable"], error["params"]) == ("http_status", False, {})

    def test_a_stored_job_status(self, v2):
        stored = _job_with(v2, JobError("transfer.http_error", (("http_status", HTTPStatus.BAD_GATEWAY), ("retries", 1))))
        assert stored["last_error"]["params"] == {"http_status": 502, "retries": 1}


class TestAttempts:
    def test_every_element_is_checked(self):
        source = PlayerEntry(online_id="OnlineC5g", player="PlayerC5g", lang_audio="jp", lang_subs="pl", max_res=None)
        attempts = (
            SourceAttempt(source=source, host="h/HostC5g", error="ErrorC5g"),
            SourceAttempt(source=replace(source, online_id="42"), host="host.example", error="NoStreamError"),
        )
        error = describe(core_errors.SourcesExhaustedError("TextC5g", attempts=attempts))
        assert carriers(error, "C5g") == []
        assert error["params"]["attempts"] == [
            {"online_id": None, "host": None, "error": "ShindenError"},
            {"online_id": "42", "host": "host.example", "error": "NoStreamError"},
        ]


def _job_with(v2, error: JobError, wait_reason: WaitReason | None = None) -> dict:
    (job,) = v2.data("queue_snapshot")["jobs"] or v2.enqueue()
    (runtime,) = v2.bridge._runtimes.values()
    stored = replace(runtime.state.queue.get(job["job_id"]), last_error=error, wait_reason=wait_reason)
    with patch.object(SqliteDownloadQueue, "get", return_value=stored):
        return call(v2, "queue_job", json.dumps({"engine_id": v2.engine_id, "job_id": job["job_id"]}))["data"]["job"]


class TestJobErrors:
    def test_stored_error_and_interaction(self, v2):
        params = (("KeyC5g", 1), ("host", "https://h/?s=HostC5g"), ("online_id", "IdC5g"), ("scope", "ScopeC5g"))
        job = _job_with(v2, JobError("interaction.required", params), WaitReason.INTERACTION)
        assert carriers(job, "C5g") == []
        assert job["last_error"] == {"code": "interaction.required", "params": {}}
        assert job["interaction"] == {"scope": None, "host": None, "online_id": None}

    def test_unknown_stored_code(self, v2):
        job = _job_with(v2, JobError("CodeC5g", (("category", "ValueC5g"),)))
        assert carriers(job, "C5g") == []
        assert job["last_error"] == {"code": "unknown", "params": {}}

    def test_known_values_survive(self, v2):
        params = (("host", "host.example"), ("online_id", "42"), ("scope", "host"))
        job = _job_with(v2, JobError("interaction.required", params), WaitReason.INTERACTION)
        assert job["last_error"] == {"code": "interaction.required", "params": dict(params)}
        assert job["interaction"] == dict(params)
        assert _job_with(v2, JobError("transfer.http_error", (("http_status", 503), ("retries", 3))))["last_error"] == {
            "code": "transfer.http_error",
            "params": {"http_status": 503, "retries": 3},
        }


@pytest.mark.parametrize(
    ("code", "shown"), [("storage.in_use", "storage.in_use"), ("missing", "missing"), ("CodeC5g", "unknown"), (None, None)]
)
def test_batch_result_codes(code, shown):
    (result,) = batch([ItemResult(JOB_ID, ResultKind.FAILED, code)])["results"]
    assert result == {"item_id": JOB_ID, "result": "failed", "code": shown}


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Cookie: sid=CookieC5g", "Cookie: <redacted>"),
        ("Basic dXNlcjpwYXNz", "Basic <redacted>"),
        ('password="Open SecretC5g" część 2', "password=<redacted> część 2"),
        ("//cdn.example/PathC5g?BareC5g#FragC5g", "<redacted>"),
        ("Łowcy & Smoki", "Łowcy & Smoki"),
    ],
)
def test_source_failed_event_and_exact_source_name(v2, name, shown):
    page = episode_html().replace('"player": "Byse"', f'"player": {json.dumps(name)}')
    v2.transport.route(EPISODE_URL, page)
    cursor = v2.head()
    session_id, sources = _open(v2)
    chosen = next(s for s in sources if s["player"] == name)
    with patch.object(episode_session.extract, "resolve", side_effect=core_errors.NoStreamError("no stream")):
        v2.error("resolve", session_id=session_id, online_id=chosen["online_id"])
    events, _ = v2.drain(cursor)
    (failed,) = [e for e in events if e["type"] == "engine.source_failed"]
    assert failed["data"] == {"player": shown, "episode": 1.0}

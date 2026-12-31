"""curl_cffi adapter: exception translation, URL-free error text and one curl session per opened profile."""

import json
import sys
import threading
import traceback
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
from curl_cffi.requests import exceptions as cffi_exceptions

from alt_ani_core.rules.failure import classify_exception, http_status_of
from alt_ani_core.transport.api import (
    EXTRACTOR_PROFILE,
    DecodeError,
    HttpStatusError,
    NetworkError,
    SessionProfile,
    TransportError,
    TransportTimeout,
)
from alt_ani_core.transport.curl import CurlResponse, CurlSession, CurlTransport

_SECRET = "SECRETTOKEN123"
_URL = f"https://shinden.pl/xhr/42/player_load?auth={_SECRET}"
_FINAL_SECRET, _BODY_SECRET, _CURL_SECRET = "FINALSECRET4", "BODYSECRET5", "CURLSECRET6"
_HEADER_SECRET, _OUTER_SECRET = "HEADERSECRET7", "OUTERSECRET8"
_BROKEN_JSON = f'{{"token": "{_BODY_SECRET}"'
_PROFILE = SessionProfile(name="shinden", headers={"Referer": "https://shinden.pl/"}, cookies={"_rnd": "1"}, timeout=12.5)


def _http_error(status: int) -> cffi_exceptions.HTTPError:
    return cffi_exceptions.HTTPError(f"HTTP {status} for {_URL}", response=MagicMock(status_code=status))


def _raw(status_code: int = 200, text: str = "", headers: dict | None = None, url: str = _URL) -> MagicMock:
    raw = MagicMock(status_code=status_code, text=text, headers=headers or {}, url=url)
    raw.json.return_value = {"ok": True}
    return raw


def _curl_error(cls: type[cffi_exceptions.RequestException]) -> cffi_exceptions.RequestException:
    final_url = f"https://other.example/{_FINAL_SECRET}"
    response = _raw(status_code=503, text=_BODY_SECRET, headers={"X-Trace": _HEADER_SECRET}, url=final_url)
    return cls(f"{_CURL_SECRET} for {_URL}", response=response)


def _json_error() -> json.JSONDecodeError:
    with pytest.raises(json.JSONDecodeError) as exc_info:
        json.loads(_BROKEN_JSON)
    return exc_info.value


def _raised_while_handling(outer: RuntimeError, call: Callable[[], object]) -> TransportError:
    try:
        raise outer
    except RuntimeError:
        with pytest.raises(TransportError) as exc_info:
            call()
        assert sys.exception() is outer
    return exc_info.value


def _leaks(err: TransportError) -> list[str]:
    """``url`` is left out: it is the one field allowed to hold the requested address."""
    fields = {name: value for name, value in vars(err).items() if name != "url"}
    shown = f"{err} {err!r} {err.args!r} {fields!r}" + "".join(traceback.format_exception(err))
    secrets = (_SECRET, _FINAL_SECRET, _BODY_SECRET, _CURL_SECRET, _HEADER_SECRET, _OUTER_SECRET)
    return [secret for secret in secrets if secret in shown]


@pytest.fixture
def session_cls():
    """Each Session(...) call returns its own mock, so sessions can be told apart."""
    with patch("alt_ani_core.transport.curl.cffi_requests.Session", side_effect=lambda **kw: MagicMock()) as cls:
        yield cls


@pytest.fixture
def opened(session_cls):
    session = CurlTransport().open(_PROFILE)
    return session, session._session


@pytest.mark.unit
class TestExceptionTranslation:
    @pytest.mark.parametrize(
        ("make", "expected", "text", "category"),
        [
            (lambda: cffi_exceptions.Timeout(f"timed out: {_URL}"), TransportTimeout, "timeout", "timeout"),
            (lambda: cffi_exceptions.ConnectTimeout(f"connect timed out: {_URL}"), TransportTimeout, "timeout", "timeout"),
            (lambda: cffi_exceptions.DNSError(f"could not resolve {_URL}"), NetworkError, "network_error", "network_error"),
            (lambda: cffi_exceptions.ConnectionError(f"refused {_URL}"), NetworkError, "network_error", "network_error"),
            (lambda: cffi_exceptions.RequestException(f"failed {_URL}"), NetworkError, "network_error", "network_error"),
            (
                lambda: cffi_exceptions.JSONDecodeError("Expecting value", "<html>", 0),
                DecodeError,
                "decode_error",
                "parser_drift",
            ),
            (lambda: _http_error(503), HttpStatusError, "HTTP 503", "http_error"),
        ],
        ids=["timeout", "connect-timeout", "dns", "connection", "generic", "json", "http"],
    )
    @pytest.mark.parametrize("method", ["get", "post"])
    def test_curl_exception_becomes_a_transport_error(self, opened, make, expected, text, category, method):
        session, raw_session = opened
        getattr(raw_session, method).side_effect = make()
        with pytest.raises(TransportError) as exc_info:
            getattr(session, method)(_URL)
        err = exc_info.value
        assert type(err) is expected
        assert err.url == _URL
        assert (str(err), err.args) == (text, (text,))
        assert classify_exception(err) == category
        assert http_status_of(err) == (503 if expected is HttpStatusError else None)
        assert (err.__cause__, err.__context__) == (None, None)
        assert err.__suppress_context__ is True
        getattr(raw_session, method).assert_called_once_with(_URL)

    @pytest.mark.parametrize("cls", [cffi_exceptions.ConnectionError, cffi_exceptions.HTTPError])
    def test_curl_error_and_its_response_are_left_behind(self, opened, cls):
        session, raw_session = opened
        foreign = _curl_error(cls)
        assert _CURL_SECRET in str(foreign.args)
        assert (foreign.response.text, foreign.response.headers) == (_BODY_SECRET, {"X-Trace": _HEADER_SECRET})
        raw_session.get.side_effect = foreign
        with pytest.raises(TransportError) as exc_info:
            session.get(_URL)
        err = exc_info.value
        assert err.url == _URL
        assert set(vars(err)) == ({"url", "status"} if cls is cffi_exceptions.HTTPError else {"url"})
        assert (err.__cause__, err.__context__) == (None, None)
        assert _leaks(err) == []

    @pytest.mark.parametrize("method", ["get", "post"])
    def test_only_the_callers_own_exception_stays_as_context(self, opened, method):
        session, raw_session = opened
        getattr(raw_session, method).side_effect = _curl_error(cffi_exceptions.ConnectionError)
        outer = RuntimeError(_OUTER_SECRET)
        err = _raised_while_handling(outer, lambda: getattr(session, method)(_URL))
        assert type(err) is NetworkError
        assert err.__context__ is outer
        assert (outer.__cause__, outer.__context__) == (None, None)
        assert (err.__cause__, err.__suppress_context__) == (None, True)
        assert _leaks(err) == []

    def test_http_error_keeps_the_response_status(self, opened):
        session, raw_session = opened
        raw_session.get.side_effect = _http_error(429)
        with pytest.raises(HttpStatusError) as exc_info:
            session.get(_URL)
        assert exc_info.value.status == 429

    def test_http_error_without_a_response_has_status_zero(self, opened):
        session, raw_session = opened
        raw_session.get.side_effect = cffi_exceptions.HTTPError("no response")
        with pytest.raises(HttpStatusError) as exc_info:
            session.get(_URL)
        assert (exc_info.value.status, str(exc_info.value)) == (0, "HTTP 0")
        assert (classify_exception(exc_info.value), http_status_of(exc_info.value)) == ("http_error", 0)

    def test_non_curl_exception_is_not_swallowed(self, opened):
        session, raw_session = opened
        bug = RuntimeError("bug")
        raw_session.get.side_effect = bug
        with pytest.raises(RuntimeError) as exc_info:
            session.get(_URL)
        assert exc_info.value is bug


@pytest.mark.unit
class TestNoUrlInErrorText:
    @pytest.mark.parametrize(
        "err",
        [
            TransportError(url=_URL),
            TransportTimeout(url=_URL),
            NetworkError(url=_URL),
            DecodeError(url=_URL),
            HttpStatusError(403, url=_URL),
        ],
        ids=["base", "timeout", "network", "decode", "http"],
    )
    def test_constructed_error_text_has_no_url(self, err):
        assert _URL not in str(err)
        assert _URL not in repr(err)
        assert _SECRET not in str(err)
        assert _SECRET not in repr(err)

    @pytest.mark.parametrize(
        "exc",
        [
            cffi_exceptions.Timeout(f"timed out: {_URL}"),
            cffi_exceptions.ConnectionError(f"refused {_URL}"),
            _http_error(403),
        ],
        ids=["timeout", "connection", "http"],
    )
    def test_translated_error_text_has_no_url(self, opened, exc):
        session, raw_session = opened
        raw_session.get.side_effect = exc
        with pytest.raises(TransportError) as exc_info:
            session.get(_URL)
        assert _SECRET not in str(exc_info.value)
        assert _SECRET not in repr(exc_info.value)

    def test_status_error_text_is_the_status_only(self):
        assert str(HttpStatusError(503, url=_URL)) == "HTTP 503"

    def test_response_errors_have_no_url(self):
        raw = _raw(status_code=500)
        raw.json.side_effect = ValueError(f"bad json from {_URL}")
        response = CurlResponse(raw, _URL)
        for call in (response.raise_for_status, response.json):
            with pytest.raises(TransportError) as exc_info:
                call()
            assert _SECRET not in str(exc_info.value)
            assert _SECRET not in repr(exc_info.value)
            assert exc_info.value.__cause__ is None


@pytest.mark.unit
class TestCurlResponse:
    @pytest.mark.parametrize("status", [400, 403, 404, 429, 500, 503])
    def test_raise_for_status_raises_from_400_up(self, status):
        with pytest.raises(HttpStatusError) as exc_info:
            CurlResponse(_raw(status_code=status), _URL).raise_for_status()
        assert (exc_info.value.status, exc_info.value.url) == (status, _URL)

    @pytest.mark.parametrize("status", [200, 204, 302, 399])
    def test_raise_for_status_passes_below_400(self, status):
        assert CurlResponse(_raw(status_code=status), _URL).raise_for_status() is None

    def test_exposes_status_text_headers_and_url(self):
        response = CurlResponse(_raw(status_code=201, text="body", headers={"Retry-After": "5"}), _URL)
        assert (response.status_code, response.text, response.headers, response.url) == (
            201,
            "body",
            {"Retry-After": "5"},
            _URL,
        )

    def test_json_returns_the_decoded_body(self):
        assert CurlResponse(_raw(), _URL).json() == {"ok": True}

    @pytest.mark.parametrize("body", [{"a": [1]}, None], ids=["object", "null"])
    def test_json_result_is_passed_through_unchanged(self, body):
        raw = _raw()
        raw.json.return_value = body
        assert CurlResponse(raw, _URL).json() is body

    @pytest.mark.parametrize("make", [lambda: ValueError(_BODY_SECRET), _json_error], ids=["value-error", "json-error"])
    def test_invalid_json_is_a_decode_error_without_the_decoder(self, make):
        raw, foreign = _raw(), make()
        assert _BODY_SECRET in getattr(foreign, "doc", str(foreign))
        raw.json.side_effect = foreign
        with pytest.raises(DecodeError) as exc_info:
            CurlResponse(raw, _URL).json()
        err = exc_info.value
        assert vars(err) == {"url": _URL}
        assert (str(err), err.args, classify_exception(err)) == ("decode_error", ("decode_error",), "parser_drift")
        assert (err.__cause__, err.__context__, err.__suppress_context__) == (None, None, True)
        assert _leaks(err) == []
        raw.json.assert_called_once_with()

    def test_invalid_json_keeps_only_the_callers_own_exception_as_context(self):
        raw, outer = _raw(), RuntimeError(_OUTER_SECRET)
        raw.json.side_effect = _json_error()
        err = _raised_while_handling(outer, CurlResponse(raw, _URL).json)
        assert type(err) is DecodeError
        assert err.__context__ is outer
        assert (outer.__cause__, outer.__context__) == (None, None)
        assert (err.__cause__, err.__suppress_context__) == (None, True)
        assert _leaks(err) == []

    def test_other_json_failure_is_not_swallowed(self):
        raw, bug = _raw(), RuntimeError("bug")
        raw.json.side_effect = bug
        with pytest.raises(RuntimeError) as exc_info:
            CurlResponse(raw, _URL).json()
        assert exc_info.value is bug


@pytest.mark.unit
class TestCurlTransportOpen:
    def test_each_open_builds_a_separate_session(self, session_cls):
        transport = CurlTransport()
        first = transport.open(_PROFILE)
        second = transport.open(_PROFILE)
        assert session_cls.call_count == 2
        assert first is not second
        assert first._session is not second._session

    def test_session_gets_the_profile_headers_cookies_and_timeout(self, session_cls):
        CurlTransport().open(_PROFILE)
        kwargs = session_cls.call_args.kwargs
        assert kwargs["headers"] == {"Referer": "https://shinden.pl/"}
        assert kwargs["cookies"] == {"_rnd": "1"}
        assert kwargs["timeout"] == 12.5
        assert kwargs["impersonate"] == "chrome"
        assert kwargs["allow_redirects"] is True

    def test_profiles_do_not_share_headers_or_cookies(self, session_cls):
        transport = CurlTransport()
        transport.open(_PROFILE)
        transport.open(EXTRACTOR_PROFILE)
        shinden_kwargs, extractor_kwargs = (call.kwargs for call in session_cls.call_args_list)
        assert extractor_kwargs["headers"] == {}
        assert extractor_kwargs["cookies"] == {}
        assert shinden_kwargs["cookies"] == {"_rnd": "1"}

    def test_session_gets_copies_not_the_profile_mappings(self, session_cls):
        CurlTransport().open(_PROFILE)
        kwargs = session_cls.call_args.kwargs
        assert kwargs["headers"] is not _PROFILE.headers
        assert kwargs["cookies"] is not _PROFILE.cookies


@pytest.mark.unit
class TestCurlSession:
    def test_get_forwards_only_the_given_arguments(self, opened):
        session, raw_session = opened
        raw_session.get.return_value = _raw(text="ok")
        response = session.get(_URL, params={"strona": 2})
        raw_session.get.assert_called_once_with(_URL, params={"strona": 2})
        assert isinstance(response, CurlResponse)
        assert (response.text, response.url) == ("ok", _URL)

    def test_post_forwards_headers_json_and_data(self, opened):
        session, raw_session = opened
        raw_session.post.return_value = _raw()
        session.post(_URL, headers={"X": "1"}, json={"a": 1})
        raw_session.post.assert_called_once_with(_URL, headers={"X": "1"}, json={"a": 1})
        session.post(_URL, data="k=v")
        assert raw_session.post.call_args.kwargs == {"data": "k=v"}

    def test_context_manager_closes_the_curl_session(self, session_cls):
        with CurlSession(_PROFILE) as session:
            raw_session = session._session
            raw_session.close.assert_not_called()
        raw_session.close.assert_called_once_with()


_PATH_SECRET, _NAMED_SECRET, _BARE_SECRET = "PATHSECRET1", "NAMEDSECRET2", "BARESECRET3"
_SECRET_TARGET = f"/end/{_PATH_SECRET}?{_BARE_SECRET}&sig={_NAMED_SECRET}"


class _Site(ThreadingHTTPServer):
    """``routes`` maps a path to (status, Location or body)."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SiteHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"
        self.routes: dict[str, tuple[int, str]] = {}
        self.log: list[tuple[str, str, bytes]] = []


class _SiteHandler(BaseHTTPRequestHandler):
    server: _Site

    def log_message(self, *_args) -> None:
        pass

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.log.append((self.command, self.path, body))
        status, value = self.server.routes.get(self.path.split("?")[0], (200, "ok"))
        redirect = 300 <= status < 400
        reply = b"" if redirect else value.encode()
        self.send_response(status)
        if redirect:
            self.send_header("Location", value)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_GET = do_POST = _answer


@pytest.fixture
def sites() -> Iterator[tuple[_Site, _Site]]:
    pair = (_Site(), _Site())
    for site in pair:
        threading.Thread(target=site.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield pair
    for site in pair:
        site.shutdown()
        site.server_close()


@pytest.fixture
def client() -> Iterator[CurlSession]:
    with CurlTransport().open(SessionProfile(name="loopback", timeout=5.0)) as session:
        yield session


@pytest.mark.unit
@pytest.mark.loopback
class TestFinalUrl:
    """Real curl_cffi: only libcurl knows where a redirect ended."""

    def test_without_a_redirect_both_addresses_are_equal(self, sites, client):
        site, _ = sites
        response = client.get(f"{site.url}/plain?a=1")
        assert (response.url, response.final_url) == (f"{site.url}/plain?a=1", f"{site.url}/plain?a=1")
        assert len(site.log) == 1

    def test_params_are_only_in_the_final_url(self, sites, client):
        site, _ = sites
        response = client.get(f"{site.url}/list?a=1", params={"strona": 2, "q": "ż x"})
        assert response.url == f"{site.url}/list?a=1"
        assert response.final_url == f"{site.url}/list?a=1&strona=2&q=%C5%BC+x"
        assert [path for _, path, _ in site.log] == ["/list?a=1&strona=2&q=%C5%BC+x"]

    def test_relative_location_is_resolved(self, sites, client):
        site, _ = sites
        site.routes["/embed/a"] = (302, "../player/v2/a")
        response = client.get(f"{site.url}/embed/a")
        assert (response.url, response.final_url) == (f"{site.url}/embed/a", f"{site.url}/player/v2/a")
        assert [path for _, path, _ in site.log] == ["/embed/a", "/player/v2/a"]

    def test_chain_to_another_origin_keeps_the_last_query_as_sent(self, sites, client):
        site, other = sites
        site.routes["/one"] = (301, "/two")
        site.routes["/two"] = (302, f"{other.url}/three")
        other.routes["/three"] = (307, "/end?b=%2F2&a=1&flag")
        response = client.get(f"{site.url}/one")
        assert (response.url, response.final_url) == (f"{site.url}/one", f"{other.url}/end?b=%2F2&a=1&flag")
        assert [path for _, path, _ in site.log] == ["/one", "/two"]
        assert [path for _, path, _ in other.log] == ["/three", "/end?b=%2F2&a=1&flag"]

    @pytest.mark.parametrize(("status", "followed_by"), [(302, ("GET", b"")), (307, ("POST", b"k=v"))])
    def test_redirected_post(self, sites, client, status, followed_by):
        site, other = sites
        site.routes["/api"] = (status, f"{other.url}/api/v2")
        response = client.post(f"{site.url}/api", data="k=v")
        assert (response.url, response.final_url) == (f"{site.url}/api", f"{other.url}/api/v2")
        assert site.log == [("POST", "/api", b"k=v")]
        assert other.log == [(followed_by[0], "/api/v2", followed_by[1])]

    @pytest.mark.parametrize(
        ("status", "call", "expected"),
        [(403, "raise_for_status", HttpStatusError), (200, "json", DecodeError)],
        ids=["http-403", "bad-json"],
    )
    def test_errors_keep_the_requested_url_and_hide_the_final_one(self, sites, client, status, call, expected):
        site, other = sites
        site.routes["/start"] = (302, f"{other.url}{_SECRET_TARGET}")
        other.routes[f"/end/{_PATH_SECRET}"] = (status, _BROKEN_JSON)
        response = client.get(f"{site.url}/start")
        assert (response.url, response.final_url) == (f"{site.url}/start", f"{other.url}{_SECRET_TARGET}")
        assert response.text == _BROKEN_JSON
        with pytest.raises(expected) as exc_info:
            getattr(response, call)()
        err = exc_info.value
        assert err.url == f"{site.url}/start"
        assert (err.__cause__, err.__context__) == (None, None)
        shown = f"{err} {err!r} {err.args!r} {vars(err)!r} {response!r}" + "".join(traceback.format_exception(err))
        assert [s for s in (_PATH_SECRET, _NAMED_SECRET, _BARE_SECRET, _BODY_SECRET) if s in shown] == []
        assert (len(site.log), len(other.log)) == (1, 1)

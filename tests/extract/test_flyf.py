"""Tests for extract/flyf.py — single-step api.flyfile.app raw stream URL resolver."""

import traceback

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import ExtractError
from alt_ani_core.extract.flyf import resolve
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import StreamProtocol
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, HttpStatusError

_EMBED = "https://flyf.lat/embed/Gdbv8BEkZhOFZ2O"
_REFERER = "https://shinden.pl/"

_ASSIGN_RESPONSE = {"url": "https://s1.flyfile.app", "token": "streamtok"}
_RAW_URL = "https://s1.flyfile.app/raw/streamtok"


@pytest.mark.unit
class TestResolveFlyf:
    def test_happy_path_resolves_to_raw(self, fake_session):
        session = fake_session(get=[_ASSIGN_RESPONSE])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == _RAW_URL
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers.get("Referer") == _EMBED
        assert stream.labels == ()

    def test_assign_failure_raises(self, fake_session):
        session = fake_session(get=[HttpStatusError(500)])
        with pytest.raises(HttpStatusError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.status == 500

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(get=[_ASSIGN_RESPONSE])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_get_request_url_and_custom_headers(self, fake_session):
        session = fake_session(get=[_ASSIGN_RESPONSE])
        resolve(_EMBED, _REFERER, session.transport)

        session.get.assert_called_once()
        call = session.get.call_args
        assert call.args == ("https://api.flyfile.app/api/streaming/assign/Gdbv8BEkZhOFZ2O",)
        headers = call.kwargs["headers"]
        assert headers["Referer"] == _EMBED
        assert headers["X-FlyFile-View"] == "embed"
        assert headers["X-Embed-Referrer"] == _EMBED
        assert headers["X-Adblock-Detected"] == "0"

    def test_missing_url_or_token_raises_value_error(self, fake_session):
        session = fake_session(get=[{"url": "https://s1.flyfile.app"}])
        with pytest.raises(ValueError, match="flyf") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "no_stream_url"

    def test_non_dict_response_raises_value_error(self, fake_session):
        session = fake_session(get=[["unexpected"]])
        with pytest.raises(ValueError, match="flyf") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "no_stream_url"

    def test_bad_embed_url_raises_before_http(self, fake_session):
        session = fake_session(get=[_ASSIGN_RESPONSE])
        with pytest.raises(ValueError, match="flyf") as exc_info:
            resolve("not-a-url", _REFERER, session.transport)
        session.transport.open.assert_not_called()
        session.get.assert_not_called()
        assert exc_info.value.category == "parser_drift"


@pytest.mark.unit
class TestResolveFlyfFixture:
    _EMBED = "https://flyf.example/embed/testfilecode"

    def test_assign_fixture_resolves_to_raw_file(self, fake_session, load_fixture):
        session = fake_session(get=[load_fixture("flyf_assign.json")])
        stream = resolve(self._EMBED, _REFERER, session.transport)

        assert stream.default.url == "https://cdn.example/raw/testtoken0000"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers["Referer"] == self._EMBED
        assert "User-Agent" in stream.default.headers

        call = session.get.call_args
        assert call.args == ("https://api.flyfile.app/api/streaming/assign/testfilecode",)
        headers = call.kwargs["headers"]
        assert headers["Referer"] == self._EMBED
        assert headers["X-FlyFile-View"] == "embed"
        assert headers["X-Embed-Referrer"] == self._EMBED
        assert headers["X-Adblock-Detected"] == "0"


_BASE = "https://cdn.example"
_NOT_TEXT = [None, True, 7, ["tok"], {"tok": 1}, ""]


@pytest.mark.unit
class TestFlyfStreamUrlContract:
    @pytest.mark.parametrize(
        ("base", "url"),
        [
            ("https://cdn.example", "https://cdn.example/raw/tok"),
            ("https://cdn.example/", "https://cdn.example/raw/tok"),
            ("https://cdn.example/base", "https://cdn.example/base/raw/tok"),
            ("https://cdn.example/base/", "https://cdn.example/base/raw/tok"),
            ("https://cdn.example/a//b", "https://cdn.example/a//b/raw/tok"),
            ("https://cdn.example/a//", "https://cdn.example/a//raw/tok"),
            ("https://cdn.example:8443/media/v2/", "https://cdn.example:8443/media/v2/raw/tok"),
            ("https://[2001:db8::1]:8443/media", "https://[2001:db8::1]:8443/media/raw/tok"),
            ("https://cdn.example/a%2Fb%3Fc%23d", "https://cdn.example/a%2Fb%3Fc%23d/raw/tok"),
            ("http://cdn.example", "http://cdn.example/raw/tok"),
            ("HTTPS://CDN.example/Base", "HTTPS://CDN.example/Base/raw/tok"),
            ("https://cdn.example/hls/v.m3u8", "https://cdn.example/hls/v.m3u8/raw/tok"),
        ],
    )
    def test_base_path_is_kept(self, fake_session, base, url):
        session = fake_session(get=[{"url": base, "token": "tok"}])
        (variant,) = resolve(_EMBED, _REFERER, session.transport).variants
        assert (variant.url, variant.protocol, variant.container) == (url, StreamProtocol.PROGRESSIVE, "mp4")
        assert variant.headers == {"Referer": _EMBED, "User-Agent": USER_AGENT}
        session.get.assert_called_once()

    @pytest.mark.parametrize(
        "token",
        ["abc-123_xyz", "abc.def", "abc+def==", "abc%2Fdef", "abc%3Fdef%23ghi", "abc%20def", "abc%2fDEF", "abc@def", "..."],
    )
    def test_token_is_kept_unchanged(self, fake_session, token):
        session = fake_session(get=[{"url": _BASE, "token": token}])
        assert resolve(_EMBED, _REFERER, session.transport).default.url == f"{_BASE}/raw/{token}"

    def _assert_refused(self, fake_session, body):
        session = fake_session(get=[body])
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)

        exc = exc_info.value
        assert type(exc) is ExtractError and exc.category == "no_stream_url"
        assert str(exc) == MESSAGES["flyf"]["no_stream_url"].format(embed_url=repr(_EMBED))
        assert exc.__cause__ is None and exc.__context__ is None
        assert "SECRET" not in repr(exc) + "".join(traceback.format_exception(exc))
        session.get.assert_called_once()

    @pytest.mark.parametrize("value", _NOT_TEXT, ids=repr)
    @pytest.mark.parametrize("name", ["url", "token"])
    def test_field_that_is_not_text_is_refused(self, fake_session, name, value):
        self._assert_refused(fake_session, {"url": _BASE, "token": "tok"} | {name: value})

    @pytest.mark.parametrize("body", [{"url": _BASE}, {"token": "tok"}, {}], ids=repr)
    def test_missing_field_is_refused(self, fake_session, body):
        self._assert_refused(fake_session, body)

    @pytest.mark.parametrize(
        "base",
        [
            "/PATH_SECRET",
            "cdn.example",
            "//cdn.example",
            "ftp://cdn.example",
            "https://",
            "https:///PATH_SECRET",
            "https://USER_SECRET@cdn.example",
            "https://USER_SECRET:PASS_SECRET@cdn.example",
            "https://cdn.example:0",
            "https://cdn.example:",
            "https://cdn.example:PORT_SECRET",
            "https://cdn.example:65536",
            "https://[2001:db8::1",
            " https://cdn.example",
            "https://cdn.example/PATH SECRET",
            "https://cdn.example\\PATH_SECRET",
            "https://cdn.example/\r\nPATH_SECRET",
            "https://cdn.example/\x00",
            "https://cdn.example?a=1",
            "https://cdn.example/base?sig=QUERY_SECRET",
            "https://cdn.example/base?",
            "https://cdn.example/base#FRAGMENT_SECRET",
            "https://cdn.example/base#",
            "https://cdn.example/base?a=QUERY_SECRET#FRAGMENT_SECRET",
        ],
        ids=ascii,
    )
    def test_unusable_base_is_refused(self, fake_session, base):
        self._assert_refused(fake_session, {"url": base, "token": "tok"})

    @pytest.mark.parametrize(
        "token",
        [
            " ",
            "\t\n",
            "TOKEN SECRET",
            "TOKEN_SECRET\r\n",
            "\x00TOKEN_SECRET",
            "/",
            "/TOKEN_SECRET",
            "a/TOKEN_SECRET",
            "TOKEN_SECRET/",
            "a\\TOKEN_SECRET",
            "a?TOKEN_SECRET",
            "TOKEN_SECRET?",
            "a#TOKEN_SECRET",
            "TOKEN_SECRET#",
            ".",
            "..",
            "TOKEN_SECRET\ud800",
        ],
        ids=ascii,
    )
    def test_token_that_is_not_one_path_segment_is_refused(self, fake_session, token):
        self._assert_refused(fake_session, {"url": _BASE, "token": token})

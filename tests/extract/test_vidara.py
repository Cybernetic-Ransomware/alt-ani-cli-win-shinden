"""Tests for extract/vidara.py — stream URL resolver."""

import traceback

import pytest

from alt_ani_core.extract.common import ExtractError
from alt_ani_core.extract.vidara import resolve
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import StreamProtocol
from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

_EMBED = "https://vidara.to/e/gGnwW3ekLDWQX"
_REFERER = "https://shinden.pl/"

_HLS_URL = "https://s25-wyl4.97bf1.com/hls/abc/master.m3u8?token=deadbeef-1783876903"

_API_RESPONSE = {
    "default_sub_lang": "Polish",
    "filecode": "gGnwW3ekLDWQX",
    "streaming_url": _HLS_URL,
    "subtitles": None,
    "title": "",
}


@pytest.mark.unit
class TestResolveVidara:
    def test_happy_path_url_headers_and_ext(self, fake_session):
        session = fake_session(post=[_API_RESPONSE])
        stream = resolve(_EMBED, _REFERER, session.transport)

        assert stream.default.url == _HLS_URL
        assert stream.default.headers.get("Referer") == _EMBED
        assert stream.default.headers.get("Origin") == "https://vidara.to"
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None

    def test_api_request_url_payload_and_headers(self, fake_session):
        session = fake_session(post=[_API_RESPONSE])
        resolve(_EMBED, _REFERER, session.transport)

        call = session.post.call_args
        assert call.args == ("https://vidara.to/api/stream",)
        assert call.kwargs["json"] == {"filecode": "gGnwW3ekLDWQX", "device": "web"}
        assert call.kwargs["headers"]["Origin"] == "https://vidara.to"
        assert call.kwargs["headers"]["Referer"] == _EMBED

    def test_missing_streaming_url_raises_value_error(self, fake_session):
        session = fake_session(post=[{"status": 404}])
        with pytest.raises(ValueError, match="vidara") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "no_stream_url"

    def test_non_dict_response_raises_value_error(self, fake_session):
        session = fake_session(post=[["unexpected"]])
        with pytest.raises(ValueError, match="vidara") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "no_stream_url"

    def test_bad_embed_url_raises_before_http(self, fake_session):
        session = fake_session(post=[_API_RESPONSE])
        with pytest.raises(ValueError, match="vidara") as exc_info:
            resolve("not-a-url", _REFERER, session.transport)
        session.transport.open.assert_not_called()
        session.post.assert_not_called()
        assert exc_info.value.category == "parser_drift"

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(post=[_API_RESPONSE])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_extensionless_streaming_url_is_progressive_mp4(self, fake_session):
        session = fake_session(post=[{**_API_RESPONSE, "streaming_url": "https://cdn.example.com/v/abc?name=master.m3u8"}])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_hls_directory_without_m3u8_suffix_is_hls(self, fake_session):
        session = fake_session(post=[{**_API_RESPONSE, "streaming_url": "https://cdn.example.com/hls/abc/master.txt"}])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None

    def test_mp4_streaming_url_gets_mp4_ext(self, fake_session):
        session = fake_session(post=[{**_API_RESPONSE, "streaming_url": "https://cdn.example.com/video.mp4"}])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_works_with_alternate_host_viewdara(self, fake_session):
        embed = "https://viewdara.com/e/gGnwW3ekLDWQX"
        session = fake_session(post=[_API_RESPONSE])
        resolve(embed, _REFERER, session.transport)

        call = session.post.call_args
        assert call.args == ("https://viewdara.com/api/stream",)
        assert call.kwargs["headers"]["Origin"] == "https://viewdara.com"


@pytest.mark.unit
class TestResolveVidaraFixture:
    @pytest.mark.parametrize("host", ["vidara.to", "iosbgaigo.com"])
    def test_stream_api_fixture_is_host_agnostic(self, fake_session, load_fixture, host):
        embed = f"https://{host}/e/testfilecode"
        session = fake_session(post=[load_fixture("vidara_stream.json")])
        stream = resolve(embed, _REFERER, session.transport)

        assert stream.default.url == "https://cdn.example/hls/testfilecode/master.m3u8?t=testtoken&e=1700000000"
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None
        assert stream.default.headers["Referer"] == embed
        assert stream.default.headers["Origin"] == f"https://{host}"

        call = session.post.call_args
        assert call.args == (f"https://{host}/api/stream",)
        assert call.kwargs["json"] == {"filecode": "testfilecode", "device": "web"}
        assert call.kwargs["headers"]["Origin"] == f"https://{host}"
        assert call.kwargs["headers"]["Referer"] == embed


@pytest.mark.unit
class TestVidaraStreamUrlContract:
    @pytest.mark.parametrize(
        "value",
        [
            {"url": "https://cdn.example/v.mp4"},
            ["https://cdn.example/v.mp4"],
            True,
            7,
            "  ",
            " https://cdn.example/v.mp4",
            "/PATH_SECRET/video.mp4?t=QUERY_SECRET",
            "//cdn.example/PATH_SECRET/video.mp4",
            "--script=PATH_SECRET",
            "ftp://cdn.example/PATH_SECRET.mp4",
            "https://cdn.example:PORT_SECRET/v.mp4",
            "https://USER_SECRET:PASS_SECRET@cdn.example/v.mp4",
            "https://[2001:db8::1/v?f=QUERY_SECRET.m3u8",
        ],
    )
    def test_unusable_value_is_reported_without_repeating_it(self, fake_session, value):
        session = fake_session(post=[{"streaming_url": value}])
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)

        exc = exc_info.value
        assert type(exc) is ExtractError and exc.category == "no_stream_url"
        assert str(exc) == MESSAGES["vidara"]["no_stream_url"].format(embed_url=repr(_EMBED))
        assert exc.__cause__ is None and exc.__context__ is None
        assert "SECRET" not in repr(exc) + "".join(traceback.format_exception(exc))
        session.post.assert_called_once()

    @pytest.mark.parametrize(
        ("url", "protocol"),
        [
            ("HTTPS://CDN.example:8443//A/@u/master.m3u8?b=2&a=1&b=1&sig=x%2Fy%3D&e=", StreamProtocol.HLS),
            ("http://[2001:db8::1]:8080/manifest.mpd?t=1", StreamProtocol.DASH),
        ],
    )
    def test_valid_address_is_returned_unchanged(self, fake_session, url, protocol):
        stream = resolve(_EMBED, _REFERER, fake_session(post=[{"streaming_url": url}]).transport)
        assert (stream.default.url, stream.default.protocol) == (url, protocol)

    def test_relative_address_is_not_resolved_against_a_redirect_target(self):
        reply = FakeResponse('{"streaming_url": "/media/video.mp4"}', final_url="https://b.example/api/end")
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, FakeTransport().script(reply))
        assert exc_info.value.category == "no_stream_url"

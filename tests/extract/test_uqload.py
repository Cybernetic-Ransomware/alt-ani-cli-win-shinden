"""Tests for extract/uqload.py — stream URL resolver."""

import traceback

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import CATEGORY_PARSER_DRIFT, ExtractError
from alt_ani_core.extract.uqload import resolve
from alt_ani_core.models import StreamProtocol
from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

_EMBED = "https://uqload.is/e/mhq7xbccftp5"
_REFERER = "https://shinden.pl/"


_UNPACKED_BODY = '<script>var player = {file: "https://cdn.uqload.is/video.mp4"};</script>'

_NO_MATCH = "<html><body>no video here</body></html>"


def _packed(source: str) -> str:
    keys = [*(f"k{i}" for i in range(36)), "file", source]
    return (
        "<script>eval(function(p,a,c,k,e,d){e=function(c){return c};return p}"
        f"('A:\"B\"',62,{len(keys)},'{'|'.join(keys)}'.split('|')))"
        "</script>"
    )


_PACKED_BODY = _packed("https://cdn.uqload.is/packed.mp4")


@pytest.mark.unit
class TestResolveUqload:
    def test_happy_path_unpacked_body(self, fake_session):
        session = fake_session(post=[_UNPACKED_BODY])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://cdn.uqload.is/video.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers.get("Referer") == _EMBED

    def test_base_62_packed_body_decodes_end_to_end(self, fake_session):
        session = fake_session(post=[_PACKED_BODY])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://cdn.uqload.is/packed.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(post=[_UNPACKED_BODY])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_extensionless_url_is_progressive_mp4(self, fake_session):
        session = fake_session(post=['<script>var player = {file: "https://cdn.uqload.is/d/abc?src=list.m3u8"};</script>'])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://cdn.uqload.is/d/abc?src=list.m3u8"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_dl_request_form_payload_and_headers(self, fake_session):
        session = fake_session(post=[_UNPACKED_BODY])
        resolve(_EMBED, _REFERER, session.transport)

        call = session.post.call_args
        assert call.args == ("https://uqload.is/dl",)
        assert call.kwargs["data"] == {
            "op": "embed",
            "file_code": "mhq7xbccftp5",
            "auto": "0",
            "referer": _EMBED,
        }
        assert call.kwargs["headers"]["Referer"] == _EMBED

    def test_no_match_raises_value_error(self, fake_session):
        session = fake_session(post=[_NO_MATCH])
        with pytest.raises(ValueError, match="uqload") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "parser_drift"

    def test_bad_embed_url_raises_before_http(self, fake_session):
        session = fake_session(post=[_UNPACKED_BODY])
        with pytest.raises(ValueError, match="uqload") as exc_info:
            resolve("not-a-url", _REFERER, session.transport)
        session.transport.open.assert_not_called()
        session.post.assert_not_called()
        assert exc_info.value.category == "parser_drift"

    def test_m3u8_url_gets_m3u8_ext(self, fake_session):
        html = '<script>var player = {file: "https://cdn.uqload.is/video.m3u8"};</script>'
        session = fake_session(post=[html])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None


@pytest.mark.unit
class TestResolveUqloadFixture:
    def test_packed_dl_fixture_resolves_after_unpacking(self, fake_session, load_fixture):
        body = load_fixture("uqload_dl_packed.html")
        assert "v.mp4" not in body
        session = fake_session(post=[body])
        stream = resolve(_EMBED, _REFERER, session.transport)

        assert stream.default.url == "https://cdn.example/3rfktestfilecode/v.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers["Referer"] == _EMBED

        call = session.post.call_args
        assert call.args == ("https://uqload.is/dl",)
        assert call.kwargs["data"] == {"op": "embed", "file_code": "mhq7xbccftp5", "auto": "0", "referer": _EMBED}
        assert call.kwargs["headers"]["Referer"] == _EMBED


_REDIRECTED_EMBED = "https://uqload.is/e/abc?in=EMBED_SECRET"
_FINAL = "https://b.example:8443/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"
_PROGRESSIVE = (StreamProtocol.PROGRESSIVE, "mp4")
_HLS = (StreamProtocol.HLS, None)
_DASH = (StreamProtocol.DASH, None)


def _file(source: str) -> str:
    return f'<script>var player = {{file: "{source}"}};</script>'


@pytest.mark.unit
class TestResolveAgainstFinalDocument:
    @pytest.mark.parametrize(
        ("final_url", "source", "expected", "kind"),
        [
            pytest.param("", "media/v.mp4", "https://uqload.is/media/v.mp4", _PROGRESSIVE, id="no-redirect-uses-dl-not-embed"),
            pytest.param(_FINAL, "/media/v.mp4", "https://b.example:8443/media/v.mp4", _PROGRESSIVE, id="root"),
            pytest.param(_FINAL, "media/v.mp4", "https://b.example:8443/player/v2/media/v.mp4", _PROGRESSIVE, id="directory"),
            pytest.param(
                _FINAL,
                "../media//a%2Fb/v.mp4?x=1&flag&x=%2F2&t=MEDIA_TOKEN",
                "https://b.example:8443/player/media//a%2Fb/v.mp4?x=1&flag&x=%2F2&t=MEDIA_TOKEN",
                _PROGRESSIVE,
                id="parent-directory-keeps-encoding",
            ),
            pytest.param(_FINAL, "//cdn.example/v.mp4", "https://cdn.example/v.mp4", _PROGRESSIVE, id="scheme-relative-https"),
            pytest.param(
                "http://b.example/dl",
                "//cdn.example/v.mp4",
                "http://cdn.example/v.mp4",
                _PROGRESSIVE,
                id="scheme-relative-http",
            ),
            pytest.param(
                _FINAL, r"\/hls\/master.m3u8", "https://b.example:8443/hls/master.m3u8", _HLS, id="escaped-slashes-hls"
            ),
            pytest.param(
                _FINAL, "https://cdn.example/v.mp4?t=a%2Fb", "https://cdn.example/v.mp4?t=a%2Fb", _PROGRESSIVE, id="absolute"
            ),
            pytest.param(_FINAL, "dash/v.mpd", "https://b.example:8443/player/v2/dash/v.mpd", _DASH, id="dash"),
            pytest.param(
                "https://b.example/hls/v2/index.html",
                "master?x=1",
                "https://b.example/hls/v2/master?x=1",
                _HLS,
                id="hls-known-only-from-the-final-path",
            ),
            pytest.param(
                "https://b.example/hls/v2/index.html",
                "video.mp4",
                "https://b.example/hls/v2/video.mp4",
                _PROGRESSIVE,
                id="mp4-in-an-hls-directory",
            ),
            pytest.param(
                "https://b.example/hls/v2/index.html",
                "manifest.mpd",
                "https://b.example/hls/v2/manifest.mpd",
                _DASH,
                id="dash-in-an-hls-directory",
            ),
        ],
    )
    def test_source(self, final_url, source, expected, kind):
        transport = FakeTransport().script(FakeResponse(_file(source), final_url=final_url))
        stream = resolve(_REDIRECTED_EMBED, _REFERER, transport)

        assert len(stream.variants) == 1
        assert stream.default.url == expected
        assert (stream.default.protocol, stream.default.container) == kind
        assert stream.default.headers == {"Referer": _REDIRECTED_EMBED, "User-Agent": USER_AGENT}
        (request,) = transport.requests
        assert (request.method, request.url, request.profile) == ("POST", "https://uqload.is/dl", EXTRACTOR_PROFILE.name)
        assert request.data == {"op": "embed", "file_code": "abc", "auto": "0", "referer": _REDIRECTED_EMBED}
        assert request.headers == {"Referer": _REDIRECTED_EMBED, "User-Agent": USER_AGENT}

    def test_packed_source(self):
        body = _packed("../media/packed.mp4?t=a%2Fb")
        transport = FakeTransport().script(FakeResponse(body, final_url=_FINAL))
        stream = resolve(_REDIRECTED_EMBED, _REFERER, transport)
        assert stream.default.url == "https://b.example:8443/player/media/packed.mp4?t=a%2Fb"
        assert (stream.default.protocol, stream.default.container) == _PROGRESSIVE

    @pytest.mark.parametrize(
        ("body", "final_url"),
        [
            pytest.param(_file("ftp://cdn.example/v.mp4?t=MEDIA_TOKEN"), _FINAL, id="scheme"),
            pytest.param(_file("https://cdn.example:MEDIA_TOKEN/v.mp4"), _FINAL, id="bad-port"),
            pytest.param(_file("/v.mp4?t=MEDIA_TOKEN"), "https://user:DOC_SECRET@b.example/dl", id="inherited-login"),
            pytest.param(_file("#MEDIA_TOKEN"), _FINAL, id="fragment"),
            pytest.param(
                _file("https://cdn.example:MEDIA_TOKEN/v.mp4") + _file("https://cdn.example/trailer.mp4"),
                _FINAL,
                id="later-file-is-no-substitute",
            ),
        ],
    )
    def test_unusable_source_is_parser_drift_without_secrets(self, body, final_url):
        transport = FakeTransport().script(FakeResponse(body, final_url=final_url))
        with pytest.raises(ExtractError, match="uqload: cannot find video URL") as exc_info:
            resolve(_REDIRECTED_EMBED, _REFERER, transport)
        assert type(exc_info.value) is ExtractError
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT
        assert len(transport.requests) == 1
        shown = "".join(traceback.format_exception(exc_info.value))
        assert [s for s in ("EMBED_SECRET", "DOC_SECRET", "DOC_FRAGMENT", "MEDIA_TOKEN", "b.example") if s in shown] == []

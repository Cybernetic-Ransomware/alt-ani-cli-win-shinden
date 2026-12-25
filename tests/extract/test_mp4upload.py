"""Tests for extract/mp4upload.py — stream URL resolver."""

import base64
import traceback

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import CATEGORY_PARSER_DRIFT, ExtractError
from alt_ani_core.extract.mp4upload import resolve
from alt_ani_core.models import StreamProtocol
from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

_EMBED = "https://www.mp4upload.com/embed-abc123.html"
_REFERER = "https://shinden.pl/"


@pytest.mark.unit
class TestResolveMp4upload:
    def test_player_src_pattern(self, fake_session):
        session = fake_session(get=["<script>player.src('https://cdn.mp4upload.com/v/video.mp4');</script>"])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://cdn.mp4upload.com/v/video.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_file_key_pattern(self, fake_session):
        session = fake_session(get=['<script>var player = {file: "https://cdn.mp4upload.com/v/video.mp4"};</script>'])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://cdn.mp4upload.com/v/video.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE

    def test_m3u8_ext_detection(self, fake_session):
        session = fake_session(get=["<script>player.src('https://cdn.mp4upload.com/v/playlist.m3u8');</script>"])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None

    def test_base64_encoded_url(self, fake_session):
        raw_url = "https://cdn.mp4upload.com/v/encoded_video.mp4"
        encoded = base64.b64encode(raw_url.encode()).decode()
        session = fake_session(get=[f'<script>var player = {{"file": "{encoded}"}};</script>'])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == raw_url
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_base64_extensionless_url_is_progressive_mp4(self, fake_session):
        raw_url = "https://cdn.mp4upload.com/d/testtoken0000/stream"
        encoded = base64.b64encode(raw_url.encode()).decode()
        session = fake_session(get=[f'<script>var player = {{"file": "{encoded}"}};</script>'])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == raw_url
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_base64_m3u8_url_is_hls(self, fake_session):
        raw_url = "https://cdn.mp4upload.com/v/encoded/master.m3u8"
        encoded = base64.b64encode(raw_url.encode()).decode()
        session = fake_session(get=[f'<script>var player = {{"file": "{encoded}"}};</script>'])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(get=["<script>player.src('https://cdn.mp4upload.com/v/video.mp4');</script>"])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_raises_when_no_url_found(self, fake_session):
        session = fake_session(get=["<html><body>no video here</body></html>"])
        with pytest.raises(ValueError, match="mp4upload") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "parser_drift"

    def test_referer_in_stream_headers(self, fake_session):
        session = fake_session(get=["<script>player.src('https://cdn.mp4upload.com/v/video.mp4');</script>"])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.headers.get("Referer") == _EMBED


@pytest.mark.unit
class TestResolveMp4uploadFixture:
    def test_videojs_object_src_fixture_resolves(self, fake_session, load_fixture):
        session = fake_session(get=[load_fixture("mp4upload_embed.html")])
        stream = resolve(_EMBED, _REFERER, session.transport)

        assert stream.default.url == "https://cdn.example:183/d/testfilecodetesttoken/video.mp4"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers["Referer"] == _EMBED
        assert "User-Agent" in stream.default.headers

        call = session.get.call_args
        assert call.args == (_EMBED,)
        assert call.kwargs["headers"]["Referer"] == _REFERER


_REDIRECTED_EMBED = "https://a.example/embed/x"
_FINAL = "https://b.example:8443/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"
_SOURCE = "../media/video.mp4?b=%2F2&a=1"


def _base64_page(url: str) -> str:
    return f'{{"file": "{base64.b64encode(url.encode()).decode()}"}}'


@pytest.mark.unit
class TestResolveRelativeSource:
    @pytest.mark.parametrize(
        ("body", "final_url", "expected", "protocol", "container"),
        [
            pytest.param(
                f"player.src('{_SOURCE}')",
                _FINAL,
                "https://b.example:8443/player/media/video.mp4?b=%2F2&a=1",
                StreamProtocol.PROGRESSIVE,
                "mp4",
                id="player-src",
            ),
            pytest.param(
                f'var cfg = {{file: "{_SOURCE}"}};',
                _FINAL,
                "https://b.example:8443/player/media/video.mp4?b=%2F2&a=1",
                StreamProtocol.PROGRESSIVE,
                "mp4",
                id="file",
            ),
            pytest.param(
                f'player.src({{type: "video/mp4", src: "{_SOURCE}"}});',
                _FINAL,
                "https://b.example:8443/player/media/video.mp4?b=%2F2&a=1",
                StreamProtocol.PROGRESSIVE,
                "mp4",
                id="src",
            ),
            pytest.param(
                r"player.src('\/hls\/master.m3u8')",
                _FINAL,
                "https://b.example:8443/hls/master.m3u8",
                StreamProtocol.HLS,
                None,
                id="hls-escaped-slashes",
            ),
            pytest.param(
                f"player.src('{_SOURCE}')",
                "",
                "https://a.example/media/video.mp4?b=%2F2&a=1",
                StreamProtocol.PROGRESSIVE,
                "mp4",
                id="no-redirect",
            ),
            pytest.param(
                "player.src('https://cdn.example:183/v/video.mp4?b=%2F2&a=1')",
                _FINAL,
                "https://cdn.example:183/v/video.mp4?b=%2F2&a=1",
                StreamProtocol.PROGRESSIVE,
                "mp4",
                id="absolute-unchanged",
            ),
        ],
    )
    def test_source_is_resolved_against_the_final_document(self, body, final_url, expected, protocol, container):
        transport = FakeTransport().script(FakeResponse(body, final_url=final_url))
        stream = resolve(_REDIRECTED_EMBED, _REFERER, transport)

        assert len(stream.variants) == 1
        assert stream.default.url == expected
        assert (stream.default.protocol, stream.default.container) == (protocol, container)
        assert stream.default.headers == {"Referer": _REDIRECTED_EMBED, "User-Agent": USER_AGENT}
        (request,) = transport.requests
        assert (request.method, request.url, request.profile) == ("GET", _REDIRECTED_EMBED, EXTRACTOR_PROFILE.name)
        assert request.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.9"}

    @pytest.mark.parametrize(
        ("body", "final_url"),
        [
            ("player.src('#preview.mp4')", _FINAL),
            ('var cfg = {file: "/media/video.mp4"};', "https://user:DOC_SECRET@b.example/player"),
            ("player.src('https://cdn.example:URL_SECRET/video.mp4')", _FINAL),
            ("player.src('https:///URL_SECRET/video.mp4')", _FINAL),
            ("player.src('#preview.mp4');" + _base64_page("https://cdn.example/other/video.mp4"), _FINAL),
        ],
        ids=["fragment", "inherited-login", "bad-port", "missing-host", "base64-is-no-substitute"],
    )
    def test_unusable_source_is_parser_drift_without_secrets(self, body, final_url):
        transport = FakeTransport().script(FakeResponse(body, final_url=final_url))
        with pytest.raises(ExtractError) as exc_info:
            resolve(_REDIRECTED_EMBED, _REFERER, transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT
        assert len(transport.requests) == 1
        shown = "".join(traceback.format_exception(exc_info.value))
        assert [s for s in ("DOC_SECRET", "DOC_FRAGMENT", "URL_SECRET", "b.example") if s in shown] == []

    @pytest.mark.parametrize("url", ["/media/archive/episode-0006.mp4", "//cdn.example/media/episode-0006.mp4"])
    def test_relative_base64_url_stays_rejected(self, url):
        transport = FakeTransport().script(FakeResponse(_base64_page(url), final_url=_FINAL))
        with pytest.raises(ExtractError) as exc_info:
            resolve(_REDIRECTED_EMBED, _REFERER, transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT

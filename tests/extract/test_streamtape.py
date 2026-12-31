"""Tests for extract/streamtape.py — stream URL resolver."""

import traceback

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import CATEGORY_PARSER_DRIFT, ExtractError
from alt_ani_core.extract.streamtape import resolve
from alt_ani_core.models import StreamProtocol
from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

_EMBED = "https://streamtape.com/e/abc123"
_REFERER = "https://shinden.pl/"


_ROBOTLINK_PROTO_REL = """
<script>
var robotlink = document.getElementById('robotlink');
robotlink.innerHTML = '//streamtape.com/get_video?id=abc' + '&expires=1&ip=x&token=tok';
</script>
"""

_ROBOTLINK_RELATIVE = """
<script>
var robotlink = document.getElementById('robotlink');
robotlink.innerHTML = '/get_video?id=a' + '&t=b';
</script>
"""

_DIRECT_URL = """
<script>
var url = "https://streamtape.com/get_video?id=zz&token=tt";
</script>
"""

_NO_MATCH = "<html><body>no video here</body></html>"


@pytest.mark.unit
class TestResolveStreamtape:
    def test_robotlink_protocol_relative_takes_the_document_scheme(self, fake_session):
        session = fake_session(get=[_ROBOTLINK_PROTO_REL])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://streamtape.com/get_video?id=abc&expires=1&ip=x&token=tok"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers.get("Referer") == _EMBED

    def test_robotlink_relative_path_takes_the_document_origin(self, fake_session):
        session = fake_session(get=[_ROBOTLINK_RELATIVE])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://streamtape.com/get_video?id=a&t=b"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(get=[_ROBOTLINK_RELATIVE])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_direct_url_fallback(self, fake_session):
        session = fake_session(get=[_DIRECT_URL])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == "https://streamtape.com/get_video?id=zz&token=tt"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers.get("Referer") == _EMBED

    def test_no_match_raises_value_error(self, fake_session):
        session = fake_session(get=[_NO_MATCH])
        with pytest.raises(ValueError, match="streamtape") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == "parser_drift"


@pytest.mark.unit
class TestResolveStreamtapeFixture:
    def test_robotlink_concatenation_fixture_ignores_decoy_div(self, fake_session, load_fixture):
        session = fake_session(get=[load_fixture("streamtape_embed.html")])
        stream = resolve(_EMBED, _REFERER, session.transport)

        assert stream.default.url == (
            "https://streamtape.example/get_video?id=testfilecode&expires=1700000000&ip=TESTIP0000&token=testtoken0000"
        )
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers["Referer"] == _EMBED

        call = session.get.call_args
        assert call.args == (_EMBED,)
        assert call.kwargs["headers"]["Referer"] == _REFERER


_REDIRECTED_EMBED = "https://streamtape.com/e/abc?in=EMBED_SECRET"
_FINAL = "https://b.example:8443/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"
_OTHER_DIRECT = 'var other = "https://streamtape.com/get_video?id=other&token=OTHER";'


def _robotlink(first: str, second: str) -> str:
    return f"document.getElementById('robotlink').innerHTML = \"{first}\" + '{second}';"


@pytest.mark.unit
class TestResolveAgainstFinalDocument:
    @pytest.mark.parametrize(
        ("final_url", "first", "second", "expected"),
        [
            pytest.param(
                "https://streamtape.to/e/abc", "/get_video?id=a", "&t=b", "https://streamtape.to/get_video?id=a&t=b", id="root"
            ),
            pytest.param(
                "https://streamtape.xyz/e/abc",
                "get_video?id=a",
                "&t=b",
                "https://streamtape.xyz/e/get_video?id=a&t=b",
                id="directory",
            ),
            pytest.param(
                _FINAL,
                "../get_video?id=%2Fa&x=1&flag",
                "&x=2&token=MEDIA_TOKEN ",
                "https://b.example:8443/player/get_video?id=%2Fa&x=1&flag&x=2&token=MEDIA_TOKEN",
                id="parent-directory",
            ),
            pytest.param(
                "https://b.example/e/x",
                "//cdn.example/a//get_video?id=a",
                "&t=b",
                "https://cdn.example/a//get_video?id=a&t=b",
                id="scheme-relative-https",
            ),
            pytest.param(
                "http://b.example/e/x",
                "//cdn.example/get_video?id=a",
                "&t=b",
                "http://cdn.example/get_video?id=a&t=b",
                id="scheme-relative-http",
            ),
            pytest.param(
                _FINAL,
                "https://cdn.example/get_video?id=a",
                "&t=b",
                "https://cdn.example/get_video?id=a&t=b",
                id="absolute-unchanged",
            ),
            pytest.param(
                _FINAL, "//cdn.exam", "ple/get_video?id=a", "https://cdn.example/get_video?id=a", id="host-split-between-parts"
            ),
            pytest.param("", "get_video?id=a", "&t=b", "https://streamtape.com/e/get_video?id=a&t=b", id="no-redirect"),
        ],
    )
    def test_robotlink(self, final_url, first, second, expected):
        transport = FakeTransport().script(FakeResponse(_robotlink(first, second), final_url=final_url))
        stream = resolve(_REDIRECTED_EMBED, _REFERER, transport)

        assert len(stream.variants) == 1
        assert stream.default.url == expected
        assert (stream.default.protocol, stream.default.container) == (StreamProtocol.PROGRESSIVE, "mp4")
        assert stream.default.headers == {"Referer": _REDIRECTED_EMBED, "User-Agent": USER_AGENT}
        (request,) = transport.requests
        assert (request.method, request.url, request.profile) == ("GET", _REDIRECTED_EMBED, EXTRACTOR_PROFILE.name)
        assert request.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT, "Accept": "text/html,*/*;q=0.9"}

    @pytest.mark.parametrize(
        ("first", "final_url"),
        [
            ("https:///URL_SECRET/get_video?id=a", _FINAL),
            ("https://cdn.example:URL_SECRET/get_video?id=a", _FINAL),
            ("/get_video?id=URL_SECRET", "https://user:DOC_SECRET@b.example/e/x"),
            ("ftp://cdn.example/get_video?id=URL_SECRET", _FINAL),
        ],
        ids=["missing-host", "bad-port", "inherited-login", "scheme"],
    )
    @pytest.mark.parametrize("rest", ["", _OTHER_DIRECT], ids=["alone", "direct-url-is-no-substitute"])
    def test_unusable_robotlink_is_parser_drift_without_secrets(self, first, final_url, rest):
        body = _robotlink(first, "&token=MEDIA_TOKEN") + rest
        transport = FakeTransport().script(FakeResponse(body, final_url=final_url))
        with pytest.raises(ExtractError) as exc_info:
            resolve(_REDIRECTED_EMBED, _REFERER, transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT
        assert len(transport.requests) == 1
        shown = "".join(traceback.format_exception(exc_info.value))
        secrets = ("EMBED_SECRET", "DOC_SECRET", "DOC_FRAGMENT", "URL_SECRET", "MEDIA_TOKEN", "b.example")
        assert [s for s in secrets if s in shown] == []


@pytest.mark.unit
class TestPatternPrecedence:
    def test_robotlink_wins_over_an_earlier_direct_url(self):
        body = _OTHER_DIRECT + _robotlink("/get_video?id=a", "&t=b")
        transport = FakeTransport().script(FakeResponse(body, final_url="https://streamtape.to/e/abc"))
        assert resolve(_EMBED, _REFERER, transport).default.url == "https://streamtape.to/get_video?id=a&t=b"

    def test_absolute_first_part_keeps_the_parameters_of_the_second(self):
        body = _robotlink("https://streamtape.com/get_video?id=a", "&expires=1&token=tok")
        transport = FakeTransport().script(FakeResponse(body, final_url=_FINAL))
        assert resolve(_EMBED, _REFERER, transport).default.url == ("https://streamtape.com/get_video?id=a&expires=1&token=tok")

    def test_unusable_direct_url_is_parser_drift(self):
        transport = FakeTransport().script(FakeResponse('"https://streamtape.com/get_video?id=a\nb"', final_url=_FINAL))
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT

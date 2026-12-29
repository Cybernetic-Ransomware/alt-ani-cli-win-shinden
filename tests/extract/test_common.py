"""Tests for extract/common.py — URL normalization, protocol sniffing and container choice shared by the extractors."""

import pytest

from alt_ani_core.extract.common import (
    CATEGORY_PARSER_DRIFT,
    ExtractError,
    container_of,
    normalize_stream_url,
    single_stream,
    sniff_protocol,
)
from alt_ani_core.models import StreamProtocol
from alt_ani_core.rules.stream_url import is_stream_url

_DOCUMENT = "https://b.example:8443/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"
_DOCUMENT_WITH_LOGIN = "https://user:DOC_PASSWORD@b.example/player/v2/index.html"


@pytest.mark.unit
class TestNormalizeStreamUrl:
    def test_unescapes_json_escaped_slashes(self):
        url = normalize_stream_url(r"https:\/\/cdn.example\/foo.m3u8", "https://morencius.com/embed/abc")
        assert url == "https://cdn.example/foo.m3u8"

    def test_resolves_relative_path_against_embed_url(self):
        url = normalize_stream_url(r"\/foo\/master.m3u8", "https://morencius.com/embed/abc")
        assert url == "https://morencius.com/foo/master.m3u8"

    def test_absolute_url_without_escaping_is_unchanged(self):
        url = normalize_stream_url("https://cdn.example/foo.m3u8", "https://morencius.com/embed/abc")
        assert url == "https://cdn.example/foo.m3u8"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("/media/video.mp4", "https://b.example:8443/media/video.mp4"),
            ("media/video.mp4", "https://b.example:8443/player/v2/media/video.mp4"),
            ("../media/master.m3u8", "https://b.example:8443/player/media/master.m3u8"),
            ("//cdn.example/video.mp4", "https://cdn.example/video.mp4"),
            ("//cdn.example:183/video.mp4", "https://cdn.example:183/video.mp4"),
            ("?file=video.mp4", "https://b.example:8443/player/v2/index.html?file=video.mp4"),
            ("../v.mp4?b=%2F2&a=1&flag#t=5", "https://b.example:8443/player/v.mp4?b=%2F2&a=1&flag#t=5"),
            ("my%20video.mp4", "https://b.example:8443/player/v2/my%20video.mp4"),
            ("media//v.mp4", "https://b.example:8443/player/v2/media//v.mp4"),
            ("../media///v.mp4", "https://b.example:8443/player/media///v.mp4"),
            ("media//../v.mp4?u=//x", "https://b.example:8443/player/v2/media/v.mp4?u=//x"),
            ("/media//v.mp4", "https://b.example:8443/media//v.mp4"),
        ],
    )
    def test_reference_is_resolved_against_the_document(self, url, expected):
        assert normalize_stream_url(url, _DOCUMENT) == expected

    @pytest.mark.parametrize("document", [_DOCUMENT, _DOCUMENT_WITH_LOGIN, "http://b.example/e/x"])
    @pytest.mark.parametrize(
        "url", ["https://cdn.example:183/a/v.mp4?b=%2F2&a=1&x=%C5%BC+y&flag", "http://cdn.example/v.mp4?next=user@host"]
    )
    def test_absolute_url_does_not_depend_on_the_document(self, url, document):
        assert normalize_stream_url(url, document) == url

    @pytest.mark.parametrize(
        ("url", "expected"),
        [("v.mp4", "https://b.example/a//b/v.mp4"), ("../v.mp4", "https://b.example/a//v.mp4")],
    )
    def test_empty_segments_of_the_document_path_are_kept(self, url, expected):
        assert normalize_stream_url(url, "https://b.example/a//b/index.html") == expected

    def test_scheme_relative_url_takes_the_document_scheme(self):
        assert normalize_stream_url("//cdn.example/video.mp4", "http://b.example/e/x") == "http://cdn.example/video.mp4"

    @pytest.mark.parametrize("url", ["", " \t\n", "#preview.mp4", " #preview.mp4", "https:#preview.mp4", "?#preview.mp4", "//"])
    def test_reference_that_would_repeat_the_document_address_is_rejected(self, url):
        assert normalize_stream_url(url, _DOCUMENT) is None

    @pytest.mark.parametrize("document", [_DOCUMENT, "http://b.example/e/x"])
    @pytest.mark.parametrize(
        "url",
        [
            "https:///v.mp4",
            "http:///v.mp4",
            "https:/v.mp4",
            "https:v.mp4",
            "///v.mp4",
            "/\t//v.mp4",
            r"https:\/\/\/v.mp4",
            "https://cdn example/movie.mp4",
            "//cdn example/movie.mp4",
            "https://cdn\u00a0example/movie.mp4",
            "https://cdn\t.example/movie.mp4",
        ],
    )
    def test_missing_or_malformed_host_is_not_taken_from_the_document(self, url, document):
        assert normalize_stream_url(url, document) is None

    @pytest.mark.parametrize(
        ("url", "document"),
        [
            ("/media/video.mp4", _DOCUMENT_WITH_LOGIN),
            ("video.mp4", "https://user@b.example/e/x"),
            ("https://user:URL_PASSWORD@cdn.example/video.mp4", _DOCUMENT),
        ],
        ids=["inherited", "inherited-user-only", "own"],
    )
    def test_login_data_is_rejected(self, url, document):
        assert normalize_stream_url(url, document) is None

    @pytest.mark.parametrize(
        ("url", "document"),
        [
            ("ftp://cdn.example/video.mp4", _DOCUMENT),
            ("blob:https://cdn.example/video.mp4", _DOCUMENT),
            ("https://:443/video.mp4", _DOCUMENT),
            ("https://cdn.example:PORT/video.mp4", _DOCUMENT),
            ("https://cdn.example:99999/video.mp4", _DOCUMENT),
            ("https://[bad/video.mp4", _DOCUMENT),
            ("/media/video.mp4", ""),
        ],
    )
    def test_unusable_address_is_rejected(self, url, document):
        assert normalize_stream_url(url, document) is None

    @pytest.mark.parametrize(
        ("url", "document"),
        [
            pytest.param("my video.mp4", _DOCUMENT, id="relative-inner-space"),
            pytest.param("https://cdn.example/episode 6.mp4", _DOCUMENT, id="absolute-inner-space"),
            pytest.param("video.mp4", "https://b.example/my dir/index.html", id="inherited-space"),
            pytest.param("https://cdn.example:0/video.mp4", _DOCUMENT, id="port-zero"),
            pytest.param("https://cdn.example:/video.mp4", _DOCUMENT, id="port-empty"),
            pytest.param("//cdn.example:0/video.mp4", _DOCUMENT, id="scheme-relative-port-zero"),
            pytest.param("/video.mp4", "https://b.example:0/e/x", id="inherited-port-zero"),
            pytest.param("/video.mp4", "https://b.example:/e/x", id="inherited-port-empty"),
            pytest.param("/video.mp4", "https://b.example:PORT/e/x", id="inherited-port-text"),
            pytest.param("https://bad|host.example/video.mp4", _DOCUMENT, id="host-character"),
            pytest.param(r"https://cdn.example/a\video.mp4", _DOCUMENT, id="absolute-backslash"),
            pytest.param(r"media\video.mp4", _DOCUMENT, id="relative-backslash"),
            pytest.param("https://cdn.example/v\x9b.mp4", _DOCUMENT, id="c1-control"),
            pytest.param("https://cdn.example/v\0.mp4", _DOCUMENT, id="nul"),
        ],
    )
    def test_address_refused_by_the_shared_stream_rule_is_rejected(self, url, document):
        assert normalize_stream_url(url, document) is None

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://cdn.example/a%20b%2Fc%3f.mp4", "https://cdn.example/a%20b%2Fc%3f.mp4"),
            ("http://[2001:db8::1]:8080/v.mp4", "http://[2001:db8::1]:8080/v.mp4"),
            ("//[2001:db8::1]/v.mp4", "https://[2001:db8::1]/v.mp4"),
            (
                "../a//b%20c/v.mp4?sig=A%2Fb%3D+x&x=1&x=2&flag&empty=#t=10",
                "https://b.example:8443/player/a//b%20c/v.mp4?sig=A%2Fb%3D+x&x=1&x=2&flag&empty=#t=10",
            ),
        ],
        ids=["encoded", "ipv6-port", "scheme-relative-ipv6", "signed-relative"],
    )
    def test_valid_address_passes_the_shared_stream_rule_unchanged(self, url, expected):
        result = normalize_stream_url(url, _DOCUMENT)
        assert result == expected
        assert is_stream_url(result)


@pytest.mark.unit
class TestSniffProtocol:
    @pytest.mark.parametrize(
        ("url", "protocol"),
        [
            ("https://cdn.example/v/master.m3u8", StreamProtocol.HLS),
            ("https://cdn.example/v/MASTER.M3U8?token=abc", StreamProtocol.HLS),
            ("https://cdn.example/hls/abc/master.txt?t=1", StreamProtocol.HLS),
            ("https://cdn.example/v/m3u8/abc", StreamProtocol.HLS),
            ("https://cdn.example/v/manifest.mpd?t=1", StreamProtocol.DASH),
            ("https://cdn.example/v/video.mp4", StreamProtocol.PROGRESSIVE),
            ("https://cdn.example/get_video?id=abc", StreamProtocol.PROGRESSIVE),
            ("https://cdn.example/hls/v2/master", StreamProtocol.HLS),
            ("https://cdn.example/hls/v2/movie.avi", StreamProtocol.HLS),
            ("https://cdn.example/raw/token", StreamProtocol.PROGRESSIVE),
        ],
    )
    def test_decided_by_the_path(self, url, protocol):
        assert sniff_protocol(url) is protocol

    @pytest.mark.parametrize(
        ("path", "protocol", "container"),
        [
            ("/hls/v2/master.m3u8", StreamProtocol.HLS, None),
            ("/hls/v2/manifest.mpd", StreamProtocol.DASH, None),
            ("/m3u8/manifest.MPD", StreamProtocol.DASH, None),
            ("/hls/v2/video.mp4", StreamProtocol.PROGRESSIVE, "mp4"),
            ("/hls/v2/movie.MKV", StreamProtocol.PROGRESSIVE, "mkv"),
            ("/m3u8/movie.webm", StreamProtocol.PROGRESSIVE, "webm"),
            ("/v/master.m3u8.mp4", StreamProtocol.PROGRESSIVE, "mp4"),
            ("/v/video.mp4/master.m3u8", StreamProtocol.HLS, None),
        ],
    )
    def test_known_extension_outranks_hls_path_hints(self, path, protocol, container):
        url = f"https://cdn.example{path}"
        assert sniff_protocol(url) is protocol
        assert container_of(url, sniff_protocol(url)) == container

    @pytest.mark.parametrize(
        "url",
        [
            "https://cdn.example/dl/abc?next=list.m3u8",
            "https://cdn.example/dl/abc?manifest=x.mpd",
            "https://cdn.example/dl/abc?dir=/hls/",
            "https://cdn.example/dl/abc#master.m3u8",
        ],
    )
    def test_query_and_fragment_are_never_consulted(self, url):
        assert sniff_protocol(url) is StreamProtocol.PROGRESSIVE

    @pytest.mark.parametrize(
        ("url", "protocol"),
        [
            ("https://cdn.example/media/movie.mp4?source=master.m3u8", StreamProtocol.PROGRESSIVE),
            ("https://cdn.example/video.mp4#master.m3u8", StreamProtocol.PROGRESSIVE),
            ("https://cdn.example/video/manifest.mpd?playlist=m3u8", StreamProtocol.DASH),
            ("https://cdn.example/hls/v2/master?file=video.mp4", StreamProtocol.HLS),
            ("https://m3u8.example/get_video", StreamProtocol.PROGRESSIVE),
        ],
    )
    def test_only_the_path_decides_between_conflicting_hints(self, url, protocol):
        assert sniff_protocol(url) is protocol


@pytest.mark.unit
class TestContainerOf:
    @pytest.mark.parametrize("protocol", [StreamProtocol.HLS, StreamProtocol.DASH])
    def test_segmented_streams_have_no_container(self, protocol):
        assert container_of("https://cdn.example/v/video.mp4", protocol) is None

    @pytest.mark.parametrize(
        ("url", "container"),
        [
            ("https://cdn.example/v/video.mp4?t=1", "mp4"),
            ("https://cdn.example/v/video.MKV", "mkv"),
            ("https://cdn.example/v/video.webm", "webm"),
            ("https://cdn.example/get_video?name=video.mkv", "mp4"),
            ("https://cdn.example/v/video.avi", "mp4"),
        ],
    )
    def test_progressive_container_follows_the_path_suffix(self, url, container):
        assert container_of(url, StreamProtocol.PROGRESSIVE) == container

    def test_fallback_is_configurable(self):
        assert container_of("https://cdn.example/raw/token", StreamProtocol.PROGRESSIVE, fallback="mkv") == "mkv"


@pytest.mark.unit
class TestSingleStream:
    def test_progressive_stream_carries_headers_and_container(self):
        stream = single_stream(
            "https://cdn.example/v/video.mkv", {"Referer": "https://host.example/"}, StreamProtocol.PROGRESSIVE
        )
        assert len(stream.variants) == 1
        assert stream.default.url == "https://cdn.example/v/video.mkv"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mkv"
        assert stream.default.headers == {"Referer": "https://host.example/"}
        assert stream.default.label == ""

    def test_explicit_protocol_is_kept_even_when_the_url_disagrees(self):
        stream = single_stream("https://cdn.example/v/video.mp4", {}, StreamProtocol.HLS)
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.container is None


@pytest.mark.unit
class TestExtractError:
    def test_is_a_value_error_with_category_and_status(self):
        err = ExtractError("bad shape", CATEGORY_PARSER_DRIFT, 404)
        assert isinstance(err, ValueError)
        assert (str(err), err.category, err.http_status) == ("bad shape", "parser_drift", 404)

"""Tests for extract/ytdlp_resolver.py."""

import copy
import io
import sys
import traceback
from types import MappingProxyType
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError, ExtractorError, LazyList, RegexNotFoundError, UnsupportedError
from yt_dlp.utils.networking import HTTPHeaderDict

from alt_ani_core.config import USER_AGENT, ExtractOptions
from alt_ani_core.errors import OperationCancelled, StaleSessionError
from alt_ani_core.extract.common import ExtractError
from alt_ani_core.extract.ytdlp_resolver import _classify_ytdlp_error, extraction_error, resolve
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import StreamProtocol
from alt_ani_core.rules.stream_url import is_stream_url

_EMBED = "https://example.com/embed/abc"
_REFERER = "https://shinden.pl/"


def _patch_ydl(info):
    ydl = MagicMock()
    ydl.__enter__.return_value = ydl
    ydl.__exit__.return_value = False
    ydl.extract_info.return_value = info
    return patch("yt_dlp.YoutubeDL", return_value=ydl)


def _labelled(stream):
    return {v.label: v.url for v in stream.variants}


@pytest.mark.unit
class TestResolveYtdlp:
    def test_happy_path_picks_highest_quality_format(self):
        info = {
            "ext": "mp4",
            "formats": [
                {"url": "https://cdn.example.com/480p.mp4", "height": 480},
                {"url": "https://cdn.example.com/1080p.mp4", "height": 1080},
            ],
        }
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.url == "https://cdn.example.com/1080p.mp4"
        assert stream.default.label == "1080p"
        assert _labelled(stream) == {"480p": "https://cdn.example.com/480p.mp4", "1080p": "https://cdn.example.com/1080p.mp4"}
        assert stream.labels == ("480p", "1080p")
        assert all(v.protocol is StreamProtocol.PROGRESSIVE and v.container == "mp4" for v in stream.variants)

    def test_headers_default_to_referer_and_user_agent(self):
        info = {"formats": [{"url": "https://cdn.example.com/720p.mp4", "height": 720}]}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT}

    def test_headers_reported_by_ytdlp_win(self):
        info = {"url": "https://cdn.example.com/v.mp4", "http_headers": {"Referer": "https://host.example/", "X-Key": "1"}}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.headers == {"Referer": "https://host.example/", "X-Key": "1", "User-Agent": USER_AGENT}

    @pytest.mark.parametrize(
        ("fmt", "protocol", "container"),
        [
            ({"protocol": "m3u8_native", "ext": "mp4"}, StreamProtocol.HLS, None),
            ({"protocol": "m3u8", "ext": "mp4"}, StreamProtocol.HLS, None),
            ({"protocol": "http_dash_segments", "ext": "mp4"}, StreamProtocol.DASH, None),
            ({"protocol": "https", "ext": "mp4"}, StreamProtocol.PROGRESSIVE, "mp4"),
            ({"protocol": "http", "ext": "webm"}, StreamProtocol.PROGRESSIVE, "webm"),
            ({"protocol": "https"}, StreamProtocol.PROGRESSIVE, "mp4"),
        ],
    )
    def test_format_protocol_comes_from_ytdlp_not_the_url(self, fmt, protocol, container):
        info = {"formats": [{"url": "https://cdn.example.com/play/abc?sig=1", "height": 720, **fmt}]}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.protocol is protocol
        assert stream.default.container == container

    def test_progressive_protocol_wins_over_an_m3u8_looking_url(self):
        info = {"formats": [{"url": "https://cdn.example.com/hls/abc.m3u8", "height": 720, "protocol": "https", "ext": "mp4"}]}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    @pytest.mark.parametrize(
        ("url", "protocol", "container"),
        [
            ("https://cdn.example.com/v/master.m3u8?sig=1", StreamProtocol.HLS, None),
            ("https://cdn.example.com/v/manifest.mpd", StreamProtocol.DASH, None),
            ("https://cdn.example.com/v/video.mkv", StreamProtocol.PROGRESSIVE, "mkv"),
            ("https://cdn.example.com/hls/v2/video.mkv", StreamProtocol.PROGRESSIVE, "mkv"),
            ("https://cdn.example.com/play/abc?file=x.m3u8", StreamProtocol.PROGRESSIVE, "mp4"),
        ],
    )
    def test_url_is_sniffed_only_when_ytdlp_names_no_protocol(self, url, protocol, container):
        with _patch_ydl({"formats": [{"url": url, "height": 720}]}):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.protocol is protocol
        assert stream.default.container == container

    def test_formats_may_mix_protocols(self):
        info = {
            "formats": [
                {"url": "https://cdn.example.com/a/480", "height": 480, "protocol": "https", "ext": "mp4"},
                {"url": "https://cdn.example.com/a/1080", "height": 1080, "protocol": "m3u8_native", "ext": "mp4"},
            ]
        }
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.label == "1080p"
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.select("480p").protocol is StreamProtocol.PROGRESSIVE
        assert stream.select("480p").container == "mp4"

    def test_format_without_url_uses_its_manifest_url(self):
        info = {"formats": [{"manifest_url": "https://cdn.example.com/a/manifest", "height": 720, "protocol": "m3u8_native"}]}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.url == "https://cdn.example.com/a/manifest"
        assert stream.default.protocol is StreamProtocol.HLS

    @pytest.mark.parametrize(
        ("info", "protocol", "container"),
        [
            ({"url": "https://cdn.example.com/play/abc", "protocol": "m3u8_native", "ext": "mp4"}, StreamProtocol.HLS, None),
            ({"url": "https://cdn.example.com/play/abc", "protocol": "http_dash_segments"}, StreamProtocol.DASH, None),
            ({"url": "https://cdn.example.com/play/abc", "protocol": "https", "ext": "mp4"}, StreamProtocol.PROGRESSIVE, "mp4"),
            ({"manifest_url": "https://cdn.example.com/play/abc.m3u8"}, StreamProtocol.HLS, None),
        ],
    )
    def test_info_without_sized_formats_yields_one_unlabelled_variant(self, info, protocol, container):
        with _patch_ydl({**info, "formats": [{"url": "https://cdn.example.com/audio", "height": None}]}):
            stream = resolve(_EMBED, _REFERER)
        assert len(stream.variants) == 1
        assert stream.labels == ()
        assert stream.default.url == (info.get("url") or info["manifest_url"])
        assert stream.default.protocol is protocol
        assert stream.default.container == container

    def test_cookie_options_reach_ytdlp(self):
        options = ExtractOptions(cookies_file="/tmp/cookies.txt", cookies_browser="firefox")
        with _patch_ydl({"url": "https://cdn.example.com/v.mp4"}) as ydl_cls:
            resolve(_EMBED, _REFERER, options)
        opts = ydl_cls.call_args.args[0]
        assert opts["cookiefile"] == "/tmp/cookies.txt"
        assert opts["cookiesfrombrowser"] == ("firefox",)
        assert opts["http_headers"]["Referer"] == _REFERER

    def test_no_cookie_options_by_default(self):
        with _patch_ydl({"url": "https://cdn.example.com/v.mp4"}) as ydl_cls:
            resolve(_EMBED, _REFERER)
        opts = ydl_cls.call_args.args[0]
        assert "cookiefile" not in opts and "cookiesfrombrowser" not in opts

    def test_no_info_raises_no_stream_url_category(self):
        with _patch_ydl(None), pytest.raises(ValueError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value.category == "no_stream_url"

    def test_no_usable_url_raises_no_stream_url_category(self):
        with _patch_ydl({"formats": []}), pytest.raises(ValueError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value.category == "no_stream_url"

    def test_unrecognised_extract_info_exception_is_wrapped_as_unknown(self):
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.__exit__.return_value = False
        ydl.extract_info.side_effect = RuntimeError("boom")
        with patch("yt_dlp.YoutubeDL", return_value=ydl), pytest.raises(ValueError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert str(exc_info.value) == MESSAGES["ytdlp"]["unknown"]
        assert exc_info.value.category == "unknown"
        assert exc_info.value.http_status is None

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_engine_interrupt_is_not_wrapped(self, interrupt):
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.__exit__.return_value = False
        ydl.extract_info.side_effect = interrupt()
        with patch("yt_dlp.YoutubeDL", return_value=ydl), pytest.raises(interrupt):
            resolve(_EMBED, _REFERER)


_HTML = {"url": "https://host.example/page.html", "protocol": "https", "ext": "html"}
_VIDEO = {"url": "https://cdn.example/v.mp4", "protocol": "https", "ext": "mp4"}
_STORYBOARD = {
    "url": "https://pics.example/thumbs",
    "height": 100,
    "protocol": "mhtml",
    "ext": "mhtml",
    "vcodec": "none",
    "acodec": "none",
}
_AUDIO_TRACK = {
    "url": "https://cdn.example/track.m4a",
    "protocol": "https",
    "ext": "m4a",
    "acodec": "mp4a",
    "vcodec": "none",
}
_VIDEO_TRACK = {**_VIDEO, "url": "https://cdn.example/video.mp4", "acodec": "none", "vcodec": "avc1", "fps": 60}
_SPLIT = {
    "requested_formats": [_VIDEO_TRACK, _AUDIO_TRACK],
    "protocol": "https+https",
    "ext": "mp4",
    "vcodec": "avc1",
    "acodec": "mp4a",
}


@pytest.mark.unit
class TestHtmlResults:
    @pytest.mark.parametrize(
        "info",
        [
            _HTML,
            {"formats": [{**_HTML, "height": 720}]},
            {"url": _HTML["url"], "protocol": "https", "formats": [{**_HTML, "height": 720}]},
            {**_HTML, "formats": [{"url": _HTML["url"], "height": 720}]},
            {**_HTML, "formats": [{"url": _HTML["url"]}]},
            {"formats": [{"url": _HTML["url"], "height": 720}, _HTML]},
            {"url": "https://host.example/hls/v2/video.mp4", "ext": "html"},
        ],
        ids=[
            "top-level",
            "formats",
            "rejected-format-repeated-at-top-level",
            "rejected-top-level-repeated-with-height",
            "rejected-top-level-repeated-without-height",
            "both-copies-in-formats",
            "unnamed-protocol-in-an-hls-directory",
        ],
    )
    def test_html_only_result_is_no_stream(self, info):
        with _patch_ydl(info), pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value.category == "no_stream_url"

    def test_best_quality_is_picked_after_html_is_dropped(self):
        formats = [
            {**_VIDEO, "url": "https://cdn.example/480.mp4", "height": 480},
            {**_VIDEO, "url": "https://cdn.example/720.mp4", "height": 720},
            {**_HTML, "height": 720},
            {**_HTML, "height": 1080},
        ]
        with _patch_ydl({**formats[-1], "formats": formats}):
            stream = resolve(_EMBED, _REFERER)
        assert _labelled(stream) == {"480p": "https://cdn.example/480.mp4", "720p": "https://cdn.example/720.mp4"}
        assert stream.default.label == "720p"

    def test_html_pick_does_not_hide_a_video_without_height(self):
        audio = {**_VIDEO, "url": "https://cdn.example/a.m4a", "ext": "m4a", "vcodec": "none"}
        with _patch_ydl({**_HTML, "height": 720, "formats": [_VIDEO, audio, {**_HTML, "height": 720}]}):
            stream = resolve(_EMBED, _REFERER)
        assert [v.url for v in stream.variants] == [_VIDEO["url"]]

    def test_video_without_height_is_picked_when_there_is_no_top_level_url(self):
        with _patch_ydl({"formats": [_VIDEO, _HTML]}):
            stream = resolve(_EMBED, _REFERER)
        assert [v.url for v in stream.variants] == [_VIDEO["url"]]

    def test_split_tracks_give_way_to_a_video_with_sound(self):
        movie = {**_VIDEO, "acodec": "mp4a", "vcodec": "avc1", "http_headers": {"X-Marker": "movie"}}
        with _patch_ydl({**_SPLIT, "formats": [_AUDIO_TRACK, movie, _VIDEO_TRACK]}):
            stream = resolve(_EMBED, _REFERER)
        assert [(v.url, v.headers.get("X-Marker")) for v in stream.variants] == [(movie["url"], "movie")]

    def test_split_tracks_alone_are_no_stream(self):
        with _patch_ydl({**_SPLIT, "formats": [_AUDIO_TRACK, _VIDEO_TRACK]}), pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value.category == "no_stream_url"

    @pytest.mark.parametrize("top", [_HTML, _STORYBOARD], ids=["html-top", "storyboard-top"])
    def test_storyboard_never_outranks_a_video_without_height(self, top):
        with _patch_ydl({**top, "formats": [_STORYBOARD, _VIDEO, _HTML]}):
            stream = resolve(_EMBED, _REFERER)
        assert [(v.url, v.label) for v in stream.variants] == [(_VIDEO["url"], "")]

    @pytest.mark.parametrize("size", [{}, {"height": 480}], ids=["without-height", "with-height"])
    @pytest.mark.parametrize(
        ("own", "expected"),
        [({"http_headers": {"X-Marker": "movie"}}, {"X-Marker": "movie"}), ({}, {})],
        ids=["own-headers", "no-headers"],
    )
    def test_headers_of_a_rejected_result_never_reach_another_url(self, size, own, expected):
        page = {**_HTML, "http_headers": {"X-Marker": "page", "X-Page-Only": "1"}}
        with _patch_ydl({**page, "formats": [{**_VIDEO, **size, **own}, page]}):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.url == _VIDEO["url"]
        assert stream.default.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT, **expected}

    def test_format_without_headers_inherits_them_from_a_usable_top_level(self):
        info = {"http_headers": {"X-Marker": "top"}, "formats": [{**_VIDEO, "height": 480}]}
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.headers["X-Marker"] == "top"

    def test_explicit_hls_copy_of_an_html_url_is_kept(self):
        hls = {"url": _HTML["url"], "protocol": "m3u8_native", "ext": "html", "height": 720}
        with _patch_ydl({**_HTML, "formats": [hls]}):
            stream = resolve(_EMBED, _REFERER)
        assert (stream.default.url, stream.default.protocol) == (_HTML["url"], StreamProtocol.HLS)

    @pytest.mark.parametrize(
        ("info", "protocol"),
        [
            ({"url": "https://host.example/e/sample", "protocol": "https"}, StreamProtocol.PROGRESSIVE),
            ({"url": "https://cdn.example/master.html", "protocol": "m3u8_native", "ext": "html"}, StreamProtocol.HLS),
            (
                {"manifest_url": "https://cdn.example/manifest.html", "protocol": "http_dash_segments", "ext": "html"},
                StreamProtocol.DASH,
            ),
        ],
        ids=["ambiguous-embed-path", "hls", "dash"],
    )
    def test_ambiguous_or_segmented_result_is_kept(self, info, protocol):
        with _patch_ydl(info):
            stream = resolve(_EMBED, _REFERER)
        assert stream.default.protocol is protocol


_BAD = "https://cdn.example:0/bad.mp4"
_INVALID = {
    "none": None,
    "empty": "",
    "blank": "  ",
    "inner-space": "https://cdn.example/a b.mp4",
    "outer-space": " https://cdn.example/v.mp4",
    "relative": "/v.mp4",
    "scheme-relative": "//cdn.example/video.mp4",
    "no-host": "https:///v.mp4",
    "ftp": "ftp://cdn.example/v.mp4",
    "rtmp": "rtmp://cdn.example/v",
    "login": "https://user:pass@cdn.example/v.mp4",
    "port-zero": _BAD,
    "empty-port": "https://cdn.example:/v.mp4",
    "text-port": "https://cdn.example:abc/v.mp4",
    "port-too-high": "https://cdn.example:65536/v.mp4",
    "broken-ipv6": "http://[2001:db8::1/v.mp4",
    "host-character": "https://cdn|n.example/v.mp4",
    "control-character": "https://cdn.example/v\x00.mp4",
    "backslash": "https://cdn.example\\v.mp4",
    "bool": True,
    "number": 7,
    "bytes": b"https://cdn.example/v.mp4",
    "list": ["https://cdn.example/v.mp4"],
    "dict": {"url": "https://cdn.example/v.mp4"},
}
_INVALID_SAMPLE = pytest.mark.parametrize(
    "bad", [_BAD, "/v.mp4", ["https://cdn.example/v.mp4"]], ids=["port", "relative", "list"]
)


def _mp4(url: object, height: int | None = None, **fields) -> dict:
    return {"url": url, "protocol": "https", "ext": "mp4", "height": height, **fields}


def _url(name: object) -> str:
    return f"https://cdn.example/{name}.mp4"


def _resolve_info(info: dict):
    with _patch_ydl(info):
        stream = resolve(_EMBED, _REFERER)
    assert all(is_stream_url(v.url) for v in stream.variants)
    return stream


@pytest.mark.unit
class TestInvalidAddresses:
    @pytest.mark.parametrize("bad", _INVALID.values(), ids=_INVALID)
    def test_invalid_best_quality_gives_way_to_a_valid_one(self, bad):
        stream = _resolve_info({"formats": [_mp4(_url(720), 720), _mp4(bad, 1080)]})
        assert [(v.label, v.url) for v in stream.variants] == [("720p", _url(720))]
        assert stream.default_index == 0

    @pytest.mark.parametrize(
        "url",
        [
            "http://cdn.example/v.mp4",
            "http://192.0.2.10:8080/v.mp4",
            "https://[2001:db8::1]:8443/v.mp4",
            "https://cdn.example/a%20b%2Fc%2fd.mp4",
            "https://cdn.example/stream/abc",
            "https://cdn.example//a///v.mp4?b=2&a=1&b=1&sig=x%2Fy%3D&empty=#t=10",
        ],
        ids=["http", "ipv4", "ipv6", "percent-encoding", "no-extension", "signed-query-and-fragment"],
    )
    def test_valid_address_is_returned_unchanged(self, url):
        assert _resolve_info({"formats": [_mp4(url, 720)]}).default.url == url
        assert _resolve_info(_mp4(url)).default.url == url

    @pytest.mark.parametrize(
        ("info", "expected", "default"),
        [
            ({"formats": [_mp4(_BAD, 720), _mp4(_url(1080), 1080)]}, {"1080p": _url(1080)}, "1080p"),
            ({"formats": [_mp4(_url("ok"), 720), _mp4(_BAD, 720)]}, {"720p": _url("ok")}, "720p"),
            ({"formats": [_mp4(_BAD, 720), _mp4(_url("ok"), 720)]}, {"720p": _url("ok")}, "720p"),
            ({"formats": [_mp4(_url("a"), 720), _mp4(_url("b"), 720)]}, {"720p": _url("b")}, "720p"),
            ({**_mp4(_url("top")), "formats": [_mp4(_BAD, 720), _mp4(_BAD)]}, {"": _url("top")}, ""),
            (
                {**_mp4(_BAD), "formats": [_mp4(_url(480), 480), _mp4(_url(720), 720)]},
                {"480p": _url(480), "720p": _url(720)},
                "720p",
            ),
            ({**_mp4(_BAD), "formats": [_mp4(_url("ok")), _mp4(_BAD)]}, {"": _url("ok")}, ""),
            ({**_mp4(_BAD, 1080), "formats": [_mp4(_url("ok")), _mp4(_BAD, 1080)]}, {"": _url("ok")}, ""),
        ],
        ids=[
            "invalid-alternative",
            "invalid-after-valid-of-the-same-quality",
            "invalid-before-valid-of-the-same-quality",
            "last-of-two-valid-of-the-same-quality",
            "valid-top-level-only",
            "invalid-top-level",
            "invalid-top-level-and-no-heights",
            "valid-without-height",
        ],
    )
    def test_ranking_sees_only_valid_addresses(self, info, expected, default):
        stream = _resolve_info(info)
        assert _labelled(stream) == expected
        assert stream.default.label == default

    def test_selection_after_invalid_qualities_are_dropped(self):
        formats = [_mp4(_BAD, 1080), _mp4(_url(720), 720), _mp4(_BAD, 360), _mp4(_url(480), 480), _mp4(_BAD, 720)]
        stream = _resolve_info({**formats[0], "formats": formats})
        assert (stream.labels, stream.default_index) == (("720p", "480p"), 0)
        picked = {quality: stream.select(quality).url for quality in ("best", "worst", "480p", "1080p")}
        assert picked == {"best": _url(720), "worst": _url(480), "480p": _url(480), "1080p": _url(720)}

    @_INVALID_SAMPLE
    @pytest.mark.parametrize("field", ["url", "manifest_url"])
    def test_only_invalid_addresses_are_no_stream(self, bad, field):
        entry = {field: bad, "protocol": "https", "ext": "mp4"}
        with _patch_ydl({**entry, "formats": [{**entry, "height": 720}, entry]}), pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value.category == "no_stream_url"
        assert str(exc_info.value) == MESSAGES["ytdlp"]["no_url"]

    @_INVALID_SAMPLE
    def test_invalid_address_marked_as_html_is_dropped_like_any_other(self, bad):
        page = _mp4(bad, 1080, ext="html")
        assert _labelled(_resolve_info({**page, "formats": [_mp4(_url(720), 720), page]})) == {"720p": _url(720)}


_MASTER = "https://cdn.example/master.m3u8"
_PLAYLIST = "https://cdn.example/720.m3u8"


@pytest.mark.unit
class TestManifestUrl:
    @pytest.mark.parametrize("missing", [{}, {"url": None}, {"url": ""}], ids=["absent", "none", "empty"])
    def test_stands_in_for_a_missing_url(self, missing):
        fmt = {**missing, "manifest_url": _MASTER, "protocol": "m3u8_native", "height": 720}
        assert _labelled(_resolve_info({"formats": [fmt]})) == {"720p": _MASTER}

    @pytest.mark.parametrize("bad", [_BAD, "  ", False, []], ids=["port", "blank", "bool", "empty-list"])
    def test_never_replaces_an_invalid_url(self, bad):
        fmt = {"url": bad, "manifest_url": _MASTER, "protocol": "m3u8_native", "height": 1080}
        good = {"url": _PLAYLIST, "manifest_url": _MASTER, "protocol": "m3u8_native", "height": 720}
        assert _labelled(_resolve_info({**fmt, "formats": [good, fmt]})) == {"720p": _PLAYLIST}

    @_INVALID_SAMPLE
    def test_unused_invalid_one_does_not_disqualify_the_url(self, bad):
        fmt = {"url": _PLAYLIST, "manifest_url": bad, "protocol": "m3u8_native", "height": 720}
        assert _labelled(_resolve_info({"formats": [fmt]})) == {"720p": _PLAYLIST}


@pytest.mark.unit
class TestHeadersNextToAnInvalidAddress:
    @pytest.mark.parametrize("size", [{}, {"height": 480}], ids=["without-height", "with-height"])
    @pytest.mark.parametrize(
        ("own", "expected"),
        [({"http_headers": {"X-Marker": "movie"}}, {"X-Marker": "movie"}), ({}, {})],
        ids=["own-headers", "no-headers"],
    )
    @pytest.mark.parametrize(
        "address",
        [{"url": _BAD}, {"url": ["x"]}, {"manifest_url": _BAD}, {"url": _BAD, "manifest_url": _MASTER}],
        ids=["url", "url-type", "manifest", "url-with-valid-manifest"],
    )
    def test_never_reach_another_url(self, address, own, expected, size):
        rejected = {**address, "protocol": "https", "http_headers": {"X-Marker": "rejected", "X-Page-Only": "1"}}
        stream = _resolve_info({**rejected, "formats": [{**_VIDEO, **size, **own}, {**rejected, "height": 1080}]})
        assert [v.url for v in stream.variants] == [_VIDEO["url"]]
        assert stream.default.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT, **expected}

    @pytest.mark.parametrize("address", [{}, {"url": None}, {"url": "", "manifest_url": None}, {"url": _url("top")}])
    def test_top_level_without_a_rejected_address_still_shares_them(self, address):
        info = {**address, "http_headers": {"X-Marker": "top"}, "formats": [{**_VIDEO, "height": 480}]}
        assert _resolve_info(info).default.headers["X-Marker"] == "top"


def _movie(name: object, height: int | None = None, **fields) -> dict:
    return _mp4(_url(name), height, **{"vcodec": "avc1", "acodec": "mp4a", **fields})


def _silent(name: object, height: int | None = None, **fields) -> dict:
    return _movie(name, height, **{"acodec": "none", **fields})


def _no_stream(info: dict) -> None:
    with _patch_ydl(info), pytest.raises(ExtractError) as exc_info:
        resolve(_EMBED, _REFERER)
    assert exc_info.value.category == "no_stream_url"
    assert str(exc_info.value) == MESSAGES["ytdlp"]["no_url"]


_UNKNOWN_CODECS = pytest.mark.parametrize("codecs", [{}, {"vcodec": None, "acodec": None}], ids=["absent", "none-value"])


@pytest.mark.unit
class TestIsolatedTracks:
    def test_silent_best_quality_gives_way_to_a_film_with_sound(self):
        video = _silent("v", 1080)
        info = {"formats": [_AUDIO_TRACK, _movie("av", 360), video], "requested_formats": [video, _AUDIO_TRACK]}
        stream = _resolve_info(info)
        assert _labelled(stream) == {"360p": _url("av")}
        assert {stream.select(quality).url for quality in ("best", "worst", "1080p")} == {_url("av")}

    @pytest.mark.parametrize("silent_first", [True, False])
    def test_silent_copy_of_a_quality_never_replaces_the_film(self, silent_first):
        film = _movie("av", 720, http_headers={"X-Marker": "film"})
        silent = _silent("v", 720, http_headers={"X-Marker": "silent"})
        stream = _resolve_info({"formats": [silent, film] if silent_first else [film, silent]})
        assert [(v.label, v.url, v.headers["X-Marker"]) for v in stream.variants] == [("720p", _url("av"), "film")]

    def test_last_of_two_films_of_the_same_quality_wins_over_a_later_silent_one(self):
        formats = [_movie("a", 720), _movie("b", 720), _silent("v", 720)]
        assert _labelled(_resolve_info({"formats": formats})) == {"720p": _url("b")}

    def test_selection_among_the_remaining_qualities(self):
        formats = [_silent("v", 1080), _movie(720, 720), _movie(480, 480), _silent("low", 240)]
        stream = _resolve_info({**formats[0], "formats": formats})
        assert (stream.labels, stream.default_index) == (("720p", "480p"), 0)
        picked = {quality: stream.select(quality).url for quality in ("best", "worst", "480p", "1080p", "240p")}
        assert picked == {"best": _url(720), "worst": _url(480), "480p": _url(480), "1080p": _url(720), "240p": _url(720)}

    @pytest.mark.parametrize("height", [None, 1080])
    @pytest.mark.parametrize(
        "tracks",
        [[_silent("v")], [_AUDIO_TRACK], [_STORYBOARD], [_silent("v"), _AUDIO_TRACK]],
        ids=["picture", "sound", "storyboard", "split"],
    )
    def test_tracks_alone_are_no_stream(self, tracks, height):
        tracks = [{**track, "height": height} for track in tracks]
        _no_stream({"formats": tracks})
        _no_stream(tracks[0])
        _no_stream({**tracks[0], "formats": tracks})

    def test_film_without_height_is_picked_over_a_silent_quality(self):
        stream = _resolve_info({**_silent("v", 1080), "formats": [_movie("av"), _silent("v", 1080)]})
        assert [(v.label, v.url) for v in stream.variants] == [("", _url("av"))]

    def test_film_at_the_top_level_is_picked_over_a_silent_quality(self):
        stream = _resolve_info({**_movie("top"), "formats": [_movie("other"), _silent("v", 1080)]})
        assert [(v.label, v.url) for v in stream.variants] == [("", _url("top"))]

    @_UNKNOWN_CODECS
    @pytest.mark.parametrize("track", [_silent("v"), {**_AUDIO_TRACK, "url": _url("v")}], ids=["picture", "sound"])
    def test_copy_without_codecs_does_not_bring_a_track_back(self, track, codecs):
        copy = _mp4(_url("v"), 1080, **codecs)
        _no_stream({**copy, "formats": [track]})
        _no_stream({**track, "formats": [copy]})
        _no_stream({"formats": [track, copy]})
        _no_stream({"requested_formats": [track], "formats": [copy]})

    @pytest.mark.parametrize("formats", [[], [_silent("v", 1080), _AUDIO_TRACK]], ids=["requested-only", "listed"])
    def test_merged_codecs_do_not_vouch_for_the_address_of_one_track(self, formats):
        split = {"requested_formats": [_silent("v", 1080), _AUDIO_TRACK], "formats": formats}
        _no_stream({**_movie("v", 1080), **split})
        assert _resolve_info({**_movie("av", 1080), **split}).default.url == _url("av")

    def test_requested_tracks_are_never_variants(self):
        _no_stream({"requested_formats": [_movie("av", 720), _AUDIO_TRACK], "formats": []})

    def test_address_is_compared_with_its_query(self):
        film = {**_movie("v", 720), "url": _url("v") + "?itag=1"}
        silent = {**_silent("v", 1080), "url": _url("v") + "?itag=2"}
        assert _labelled(_resolve_info({"formats": [film, silent]})) == {"720p": film["url"]}

    @_UNKNOWN_CODECS
    def test_unknown_codecs_do_not_exclude_a_format(self, codecs):
        formats = [_AUDIO_TRACK, _mp4(_url(480), 480, **codecs), _mp4(_url(720), 720, **codecs)]
        stream = _resolve_info({"formats": formats, "requested_formats": [_AUDIO_TRACK]})
        assert _labelled(stream) == {"480p": _url(480), "720p": _url(720)}
        assert _resolve_info({**_mp4(_url("top"), **codecs), "formats": [_AUDIO_TRACK]}).default.url == _url("top")

    @pytest.mark.parametrize("known", [{"vcodec": "avc1"}, {"acodec": "mp4a"}, {"acodec": "unknown_audio"}])
    def test_partly_known_codecs_do_not_exclude_or_demote_a_format(self, known):
        formats = [_movie(480, 480), _mp4(_url(720), 720, **known)]
        assert _resolve_info({"formats": formats}).default.url == _url(720)

    def test_html_and_invalid_addresses_are_still_dropped_next_to_tracks(self):
        formats = [_AUDIO_TRACK, _movie(480, 480), _movie(720, 720), _silent("v", 1080), {**_HTML, "height": 1440}]
        stream = _resolve_info({**_HTML, "formats": [*formats, _mp4(_BAD, 2160)]})
        assert _labelled(stream) == {"480p": _url(480), "720p": _url(720)}
        assert stream.default.label == "720p"

    @pytest.mark.parametrize("height", [None, 480])
    @pytest.mark.parametrize("own", [{"X-Marker": "film"}, None], ids=["own-headers", "no-headers"])
    @pytest.mark.parametrize(
        "top",
        [_silent("v", 1080), _AUDIO_TRACK, {**_movie("v", 1080), "requested_formats": [_silent("v"), _AUDIO_TRACK]}],
        ids=["picture", "sound", "merged"],
    )
    def test_headers_of_a_rejected_track_never_reach_the_film(self, top, own, height):
        top = {**top, "http_headers": {"X-Marker": "track", "X-Track-Only": "1"}}
        stream = _resolve_info({**top, "formats": [_movie("av", height, http_headers=own)]})
        assert stream.default.url == _url("av")
        assert stream.default.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT, **(own or {})}

    def test_merged_result_without_an_address_still_shares_its_headers(self):
        info = {**_SPLIT, "http_headers": {"X-Marker": "common"}, "formats": [_movie("av", 480), _VIDEO_TRACK]}
        assert _resolve_info(info).default.headers["X-Marker"] == "common"


def _hls(name: str, **fields) -> dict:
    return {"url": f"https://cdn.example/{name}.m3u8", "manifest_url": _MASTER, "protocol": "m3u8_native", **fields}


_HLS_SOUND = _hls("audio", vcodec="none", acodec=None)
_HLS_SILENT = _hls("1080", height=1080, vcodec="avc1", acodec="none")


@pytest.mark.unit
class TestIsolatedHlsTracks:
    def test_master_does_not_stand_in_for_split_playlists(self):
        split = [_HLS_SILENT, _HLS_SOUND]
        _no_stream({"manifest_url": _MASTER, "protocol": "m3u8_native", "requested_formats": split, "formats": split})
        _no_stream({"formats": [{**_HLS_SILENT, "url": None}, _HLS_SOUND]})

    def test_playlist_with_sound_is_kept(self):
        film = _hls("360", height=360, vcodec="avc1", acodec="mp4a")
        stream = _resolve_info({"formats": [_HLS_SOUND, film, _HLS_SILENT]})
        assert _labelled(stream) == {"360p": film["url"]}

    @pytest.mark.parametrize("codecs", [{}, {"vcodec": "avc1", "acodec": "mp4a"}], ids=["unknown", "stated"])
    def test_master_is_never_offered_as_a_quality_of_its_split_playlists(self, codecs):
        master = {"manifest_url": _MASTER, "protocol": "m3u8_native", "height": 1080, **codecs}
        film = _hls("360", height=360, vcodec="avc1", acodec="mp4a")
        _no_stream({"formats": [_HLS_SILENT, _HLS_SOUND, master]})
        assert _labelled(_resolve_info({"formats": [_HLS_SILENT, _HLS_SOUND, film, master]})) == {"360p": film["url"]}


_MPD = "https://cdn.example/manifest?sig=1"


def _dash(**fields) -> dict:
    return {"url": _MPD, "manifest_url": _MPD, "protocol": "http_dash_segments", "ext": "mp4", **fields}


_DASH_VIDEO = _dash(height=1080, vcodec="avc1", acodec="none")
_DASH_AUDIO = _dash(ext="m4a", height=None, vcodec="none", acodec="mp4a")
_DASH_THUMBNAILS = _dash(protocol="mhtml", ext="mhtml", vcodec="none", acodec="none")


@pytest.mark.unit
class TestWholeMpd:
    @pytest.mark.parametrize(
        "info",
        [
            {"formats": [_DASH_AUDIO, _DASH_VIDEO, _dash(height=720, vcodec="avc1", acodec="none")]},
            {"formats": [_DASH_VIDEO, _dash(height=720)], "requested_formats": [_DASH_VIDEO, _DASH_AUDIO]},
            {"formats": [{**_DASH_AUDIO, "url": _url("a")}, _DASH_VIDEO, _dash(height=720)]},
            {"formats": [_DASH_AUDIO, _dash(height=1080), _dash(height=720)]},
        ],
        ids=["listed-sound", "requested-sound", "sound-in-its-own-file", "unknown-video-codec"],
    )
    def test_every_quality_of_a_document_with_sound_is_kept(self, info):
        stream = _resolve_info(info)
        assert _labelled(stream) == {"1080p": _MPD, "720p": _MPD}
        assert (stream.default.label, stream.default.protocol, stream.default.container) == ("1080p", StreamProtocol.DASH, None)

    def test_document_without_heights_is_kept_at_the_top_level(self):
        video = {**_DASH_VIDEO, "height": None, "http_headers": {"X-Marker": "mpd"}}
        stream = _resolve_info({**video, "formats": [_DASH_AUDIO, video]})
        assert [(v.label, v.url, v.headers["X-Marker"]) for v in stream.variants] == [("", _MPD, "mpd")]

    @pytest.mark.parametrize(
        "formats",
        [
            [_DASH_VIDEO],
            [_DASH_AUDIO],
            [_DASH_VIDEO, _AUDIO_TRACK],
            [_DASH_VIDEO, _dash(vcodec="none", acodec="none")],
            [_DASH_VIDEO, {**_DASH_AUDIO, "url": f"{_MPD}0", "manifest_url": f"{_MPD}0"}],
            [_DASH_AUDIO, {**_DASH_VIDEO, "url": _url("v"), "protocol": "https"}],
            [_DASH_AUDIO, {**_DASH_VIDEO, "url": _url("v")}],
            [_AUDIO_TRACK, {**_DASH_VIDEO, "url": "https://cdn.example/v.mpd", "manifest_url": None}],
            [{**_DASH_AUDIO, "protocol": "ism"}, {**_DASH_VIDEO, "protocol": "ism"}],
        ],
        ids=[
            "no-sound",
            "sound-only",
            "sound-from-elsewhere",
            "storyboard-is-not-sound",
            "sound-of-another-signed-document",
            "video-in-its-own-file",
            "dash-fragments-in-their-own-file",
            "mpd-extension-only",
            "smooth-streaming-manifest",
        ],
    )
    def test_anything_less_than_a_document_with_sound_is_no_stream(self, formats):
        _no_stream({"formats": formats})
        _no_stream({**formats[-1], "formats": formats})

    def test_copy_without_codecs_does_not_bring_back_a_sound_only_document(self):
        _no_stream({**_dash(), "formats": [_DASH_AUDIO]})
        _no_stream({**_dash(format_note="DASH audio"), "formats": [_DASH_AUDIO]})

    def test_picture_named_only_by_the_parser_note_is_enough(self):
        video = _dash(format_note="DASH video, dvh1.08.07")
        assert _resolve_info({"formats": [_DASH_AUDIO, video]}).default.url == _MPD

    def test_muxed_representation_survives_a_silent_one_in_the_same_document(self):
        muxed = _dash(height=360, vcodec="avc1", acodec="mp4a")
        assert _labelled(_resolve_info({"formats": [muxed, _DASH_VIDEO]})) == {"360p": _MPD}

    def test_manifest_url_stands_in_for_a_muxed_representation_next_to_a_silent_one(self):
        muxed = _dash(url=None, height=360, vcodec="avc1", acodec="mp4a")
        assert _labelled(_resolve_info({"formats": [muxed, _DASH_VIDEO]})) == {"360p": _MPD}

    @pytest.mark.parametrize("own", [True, False], ids=["listed", "top-level-only"])
    def test_muxed_top_level_qualifies_like_a_listed_format(self, own):
        muxed = _dash(height=360, vcodec="avc1", acodec="mp4a")
        info = {**muxed, "http_headers": {"X-Marker": "mpd"}, "formats": [*([muxed] if own else []), _DASH_VIDEO]}
        stream = _resolve_info(info)
        assert [(v.label, v.url) for v in stream.variants] == [("360p" if own else "", _MPD)]
        assert stream.default.headers["X-Marker"] == "mpd"

    def test_merged_codecs_do_not_vouch_for_a_silent_document(self):
        merged = _dash(height=1080, vcodec="avc1", acodec="mp4a", requested_formats=[_DASH_VIDEO, _AUDIO_TRACK])
        _no_stream({**merged, "formats": [_DASH_VIDEO, _AUDIO_TRACK]})

    def test_manifest_url_stands_in_for_a_document_with_sound_in_its_own_file(self):
        video = {**_DASH_VIDEO, "url": None}
        assert _labelled(_resolve_info({"formats": [{**_DASH_AUDIO, "url": _url("a")}, video]})) == {"1080p": _MPD}

    def test_thumbnails_do_not_disqualify_a_picture_with_unknown_codecs(self):
        stream = _resolve_info({**_dash(height=720), "formats": [_DASH_THUMBNAILS, _dash(ext="m4a"), _dash(height=720)]})
        assert _labelled(stream) == {"720p": _MPD}

    @pytest.mark.parametrize("track", [None, _DASH_VIDEO, _DASH_AUDIO], ids=["alone", "silent-picture", "sound"])
    def test_thumbnails_do_not_make_a_document_complete(self, track):
        formats = [_DASH_THUMBNAILS, *([track] if track else [])]
        _no_stream({"formats": formats})
        _no_stream({**_dash(), "formats": formats})

    def test_copy_of_thumbnails_outside_dash_is_still_dropped(self):
        _no_stream({"formats": [_STORYBOARD, _mp4(_STORYBOARD["url"], 720)]})


_BAD_HEIGHTS = {
    "none": None,
    "zero": 0,
    "negative": -1,
    "negative-float": -720.0,
    "true": True,
    "false": False,
    "fraction": 720.5,
    "nan": float("nan"),
    "inf": float("inf"),
    "minus-inf": float("-inf"),
    "digits": "720",
    "label": "720p",
    "bytes": b"720",
    "list": [720],
    "dict": {"height": 720},
}
if 0 < sys.get_int_max_str_digits() <= 5000:
    _BAD_HEIGHTS["too-long-to-print"] = 10**5000
_BAD_HEIGHT = pytest.mark.parametrize("bad", _BAD_HEIGHTS.values(), ids=_BAD_HEIGHTS)
_NOT_TEXT = pytest.mark.parametrize("bad", [[], ["dash"], {"dash": 1}, True, 7, b"dash", "", "  "], ids=repr)


def _shown(info: object) -> list[tuple[str, str]]:
    return [(v.label, v.url) for v in _resolve_info(info).variants]


@pytest.mark.unit
class TestHeights:
    @_BAD_HEIGHT
    def test_film_with_an_unusable_height_is_kept_without_a_label(self, bad):
        assert _shown({"formats": [_movie("v", bad)]}) == [("", _url("v"))]
        assert _shown({**_movie("top", bad), "formats": [_movie("v", bad)]}) == [("", _url("top"))]

    @_BAD_HEIGHT
    @pytest.mark.parametrize("bad_first", [True, False])
    def test_unusable_height_never_joins_the_ranking(self, bad, bad_first):
        entries = [_movie("bad", bad), _movie(480, 480)]
        stream = _resolve_info({"formats": entries if bad_first else entries[::-1]})
        assert _labelled(stream) == {"480p": _url(480)}
        assert {stream.select(quality).url for quality in ("best", "worst", "720p")} == {_url(480)}

    @pytest.mark.parametrize("heights", [(480, 720.0), (720.0, 480), (480.0, 720)], ids=str)
    def test_selection_agrees_with_heights_given_as_whole_floats(self, heights):
        stream = _resolve_info({"formats": [_movie(int(height), height) for height in heights]})
        assert stream.labels == tuple(f"{int(height)}p" for height in heights)
        assert [v.height for v in stream.variants] == list(heights)
        assert (stream.default.label, stream.default.url) == ("720p", _url(720))
        picked = {quality: stream.select(quality).url for quality in ("best", "worst", "480p", "720p", "1080p")}
        assert picked == {"best": _url(720), "worst": _url(480), "480p": _url(480), "720p": _url(720), "1080p": _url(720)}

    @pytest.mark.parametrize("heights", [(720, 720.0), (720.0, 720)], ids=str)
    def test_both_notations_are_one_quality_taken_from_the_last_usable_variant(self, heights):
        first = _movie("a", heights[0], http_headers={"X-Marker": "a"})
        last = {"url": _PLAYLIST, "protocol": "m3u8_native", "height": heights[1], "http_headers": {"X-Marker": "b"}}
        stream = _resolve_info({"formats": [first, _movie(480, 480), last, _mp4(_BAD, heights[1])]})
        assert (stream.labels, stream.default_index) == (("720p", "480p"), 0)
        assert (stream.default.url, stream.default.protocol, stream.default.container) == (_PLAYLIST, StreamProtocol.HLS, None)
        assert stream.default.headers["X-Marker"] == "b"

    @pytest.mark.parametrize("height", [1, 8640, 10**30], ids=str)
    def test_height_has_no_upper_limit_of_its_own(self, height):
        assert _shown({"formats": [_movie("v", height)]}) == [(f"{height}p", _url("v"))]

    def test_without_a_height_the_last_usable_format_replaces_a_rejected_top_level(self):
        formats = [_movie("a", True), _movie("b", "720"), _silent("v", float("nan")), _mp4(_BAD, -1)]
        assert _shown({**_mp4(_BAD, 1080), "formats": formats}) == [("", _url("b"))]

    def test_height_of_the_top_level_alone_makes_no_label(self):
        assert _shown({**_movie("top", 1080), "formats": [_movie("v", True)]}) == [("", _url("top"))]


_NOT_A_COLLECTION = {
    "text": "https://cdn.example/v.mp4",
    "bytes": b"abc",
    "single-format": _movie("lone", 1080),
    "number": 7,
    "bool": True,
    "bad-entries": [None, "bad", 7, b"x", [_movie("nested", 2160)]],
}


@pytest.mark.unit
class TestMalformedCollections:
    @pytest.mark.parametrize(
        "info", [None, {}, [], "text", 7, True, [_movie("v")], (_movie("v"),)], ids=lambda v: type(v).__name__
    )
    def test_result_that_is_not_a_mapping_is_no_info(self, info):
        with _patch_ydl(info), pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER)
        assert (exc_info.value.category, exc_info.value.http_status) == ("no_stream_url", None)
        assert str(exc_info.value) == MESSAGES["ytdlp"]["no_info"]

    @pytest.mark.parametrize("bad", _NOT_A_COLLECTION.values(), ids=_NOT_A_COLLECTION)
    def test_malformed_collection_provides_nothing(self, bad):
        assert _shown({**_movie("top"), "formats": bad}) == [("", _url("top"))]
        assert _shown({"formats": [_movie("v", 720)], "requested_formats": bad}) == [("720p", _url("v"))]
        _no_stream({"formats": bad})
        _no_stream({"formats": bad, "requested_formats": bad})

    def test_malformed_entries_leave_their_neighbours_in_order(self):
        formats = [None, _movie(720, 720), "bad", [_movie("nested", 2160)], _movie(480, 480), 7]
        assert _shown({"formats": formats, "requested_formats": ["bad", None]}) == [("720p", _url(720)), ("480p", _url(480))]

    @pytest.mark.parametrize("wrap", [tuple, LazyList, lambda items: [MappingProxyType(item) for item in items]])
    def test_any_sequence_of_mappings_is_read_in_every_pass(self, wrap):
        info = {"formats": wrap([_movie(480, 480), _silent("v", 1080)]), "requested_formats": wrap([_silent(480)])}
        _no_stream(info)
        info = {"formats": wrap([_movie(480, 480), _silent("v", 1080), _movie(720, 720), _HTML])}
        assert _shown(MappingProxyType(info)) == [("480p", _url(480)), ("720p", _url(720))]

    @pytest.mark.parametrize("plan", [["bad"], [None, _AUDIO_TRACK]], ids=["nothing-left", "sound-left"])
    def test_damaged_merge_plan_still_means_the_codecs_are_merged(self, plan):
        merged = _dash(height=1080, vcodec="avc1", acodec="mp4a", requested_formats=plan)
        _no_stream({**merged, "formats": [_DASH_VIDEO]})
        assert _shown({**merged, "requested_formats": [], "formats": [_DASH_VIDEO]}) == [("", _MPD)]

    def test_input_is_not_modified(self):
        info = {
            **_movie("top", "720", protocol=["dash"], http_headers={1: "x", "X-OK": "1"}),
            "formats": [None, _movie("v", 720.0, ext=[], vcodec=True, http_headers=["x"]), _movie("w", True)],
            "requested_formats": ("bad", _silent("s", -1)),
        }
        before = copy.deepcopy(info)
        assert _shown(info) == [("720p", _url("v"))]
        assert info == before
        assert repr(info) == repr(before)


@pytest.mark.unit
class TestMalformedText:
    @_NOT_TEXT
    def test_page_is_not_a_manifest_because_of_a_malformed_protocol(self, bad):
        page = {"url": "https://host.example/page", "protocol": bad, "ext": "html"}
        _no_stream(page)
        _no_stream({**page, "formats": [{**page, "ext": bad, "height": 720}]})

    @_NOT_TEXT
    @pytest.mark.parametrize(
        ("url", "protocol", "container"),
        [
            (_url("v"), StreamProtocol.PROGRESSIVE, "mp4"),
            ("https://cdn.example/v.webm", StreamProtocol.PROGRESSIVE, "webm"),
            (_MASTER, StreamProtocol.HLS, None),
            ("https://cdn.example/v.mpd", StreamProtocol.DASH, None),
        ],
        ids=["mp4", "webm", "hls", "dash"],
    )
    def test_malformed_protocol_and_ext_leave_the_decision_to_the_url(self, bad, url, protocol, container):
        variant = _resolve_info({"formats": [{"url": url, "protocol": bad, "ext": bad, "height": 720}]}).default
        assert (variant.protocol, variant.container) == (protocol, container)

    @_NOT_TEXT
    def test_malformed_codec_neither_excludes_a_film_nor_hides_a_missing_track(self, bad):
        assert _shown({"formats": [_movie("v", 720, vcodec=bad, acodec=bad)]}) == [("720p", _url("v"))]
        _no_stream({"formats": [_movie("v", 720, vcodec=bad, acodec="none")]})
        _no_stream({"formats": [_movie("v", 720, vcodec="none", acodec=bad)]})


@pytest.mark.unit
class TestMalformedDashEvidence:
    @staticmethod
    def _never_a_film(track: dict, copy_: dict) -> None:
        _no_stream({"formats": [track, copy_]})
        _no_stream({**copy_, "formats": [track]})
        _no_stream({"formats": [track], "requested_formats": [copy_]})
        _no_stream({**_dash(), "formats": [track], "requested_formats": [copy_]})

    @_BAD_HEIGHT
    def test_malformed_height_is_no_picture_in_a_sound_only_document(self, bad):
        self._never_a_film(_DASH_AUDIO, _dash(height=bad))

    @_NOT_TEXT
    @pytest.mark.parametrize("field", ["vcodec", "format_note"])
    def test_malformed_text_is_no_picture_in_a_sound_only_document(self, field, bad):
        self._never_a_film(_DASH_AUDIO, _dash(**{field: bad}))

    @_NOT_TEXT
    def test_malformed_codec_is_no_sound_in_a_silent_document(self, bad):
        self._never_a_film(_DASH_VIDEO, _dash(vcodec="none", acodec=bad))

    @_NOT_TEXT
    @pytest.mark.parametrize("field", ["vcodec", "acodec"])
    def test_malformed_codec_does_not_make_a_representation_muxed(self, field, bad):
        muxed = _dash(height=360, **{"vcodec": "avc1", "acodec": "mp4a", field: bad})
        _no_stream({"formats": [_DASH_VIDEO, muxed]})
        _no_stream({**muxed, "formats": [_DASH_VIDEO]})

    @pytest.mark.parametrize("note", ["DASH video", "DASH video, dvh1.08.07"])
    def test_parser_note_still_names_a_picture_next_to_malformed_fields(self, note):
        picture = _dash(format_note=note, height=True, vcodec=[])
        assert _shown({"formats": [_DASH_AUDIO, picture]}) == [("", _MPD)]


_DEFAULT_HEADERS = {"Referer": _REFERER, "User-Agent": USER_AGENT}


@pytest.mark.unit
class TestMalformedHeaders:
    @pytest.mark.parametrize(
        ("own", "expected"),
        [
            (["x"], {}),
            ([("X-Pair", "1")], {}),
            ("X-Text: 1", {}),
            (7, {}),
            (False, {}),
            ({}, {}),
            ({1: "x", "X-Bad": 4}, {}),
            ({1: "x", "X-Bad": 4, b"X-Bytes": b"1", "X-None": None, "X-OK": "1"}, {"X-OK": "1"}),
            (
                HTTPHeaderDict({"X-OK": "1", "Referer": "https://film.example/"}),
                {"X-Ok": "1", "Referer": "https://film.example/"},
            ),
            (MappingProxyType({"X-OK": "", "User-Agent": "film"}), {"X-OK": "", "User-Agent": "film"}),
        ],
        ids=["list", "pairs", "text", "number", "false", "empty", "only-bad-pairs", "mixed", "ytdlp-type", "mapping"],
    )
    @pytest.mark.parametrize("height", [None, 480])
    def test_only_text_pairs_are_kept_and_nothing_is_inherited(self, own, expected, height):
        info = {"http_headers": {"X-Top": "1"}, "formats": [_movie("v", height, http_headers=own)]}
        assert _resolve_info(info).default.headers == {**_DEFAULT_HEADERS, **expected}
        assert _resolve_info(_movie("top", http_headers=own)).default.headers == {**_DEFAULT_HEADERS, **expected}

    @pytest.mark.parametrize("own", [{}, {"http_headers": None}], ids=["absent", "none"])
    def test_format_without_headers_inherits_only_the_text_pairs(self, own):
        info = {"http_headers": {"X-Top": "1", "X-Bad": 4, 1: "x"}, "formats": [{**_VIDEO, "height": 480, **own}]}
        assert _resolve_info(info).default.headers == {**_DEFAULT_HEADERS, "X-Top": "1"}
        assert _resolve_info({**info, "http_headers": ["x"]}).default.headers == _DEFAULT_HEADERS

    def test_neighbours_do_not_share_headers(self):
        formats = [_movie(480, 480, http_headers={"X-Low": "1", "X-Bad": 4}), _movie(720, 720, http_headers=["x"])]
        stream = _resolve_info({"formats": formats})
        assert [v.headers for v in stream.variants] == [{**_DEFAULT_HEADERS, "X-Low": "1"}, _DEFAULT_HEADERS]


_NO_FORMATS = "No video formats found!"


def _download_error(inner: BaseException, msg: str = "wrapped") -> DownloadError:
    return DownloadError(msg, exc_info=(type(inner), inner, None))


@pytest.mark.unit
class TestClassifyYtdlpError:
    @pytest.mark.parametrize(
        ("inner", "expected"),
        [
            (
                ExtractorError("x", cause=HTTPError(Response(io.BytesIO(b""), "https://e.invalid/", {}, status=404))),
                ("http_error", 404),
            ),
            (ExtractorError("x", cause=TransportError(cause=TimeoutError("t"))), ("timeout", None)),
            (ExtractorError("x", cause=TransportError(cause=ConnectionResetError("r"))), ("network_error", None)),
            (UnsupportedError("https://e.invalid/"), ("unsupported_host", None)),
            (RegexNotFoundError("Unable to extract title"), ("parser_drift", None)),
            (ExtractorError("Video unavailable", expected=True), ("unknown", None)),
        ],
    )
    def test_category_from_real_ytdlp_exception_chain(self, inner, expected):
        assert _classify_ytdlp_error(_download_error(inner)) == expected

    def test_cyclic_cause_chain_terminates(self):
        a = ExtractorError("a")
        b = ExtractorError("b", cause=a)
        a.cause = b
        assert _classify_ytdlp_error(a) == ("unknown", None)

    @pytest.mark.parametrize(
        "inner",
        [
            ExtractorError(_NO_FORMATS, ie="Sibnet"),
            ExtractorError(_NO_FORMATS, ie="Sibnet", cause=ExtractorError("x", ie="CDA")),
            ExtractorError(_NO_FORMATS, ie="CDA", expected=True),
            ExtractorError("This video is DRM protected", ie="CDA", expected=True),
            ExtractorError(f"{_NO_FORMATS} Log in", ie="CDA"),
        ],
        ids=["other-extractor", "fields-on-two-errors", "expected", "drm", "longer-message"],
    )
    def test_error_other_than_plain_cda_no_formats_stays_unknown(self, inner):
        assert _classify_ytdlp_error(_download_error(inner)) == ("unknown", None)

    def test_no_formats_text_of_the_outer_error_alone_stays_unknown(self):
        outer = _download_error(ExtractorError("x", ie="CDA"), f"[CDA] abc123: {_NO_FORMATS}")
        assert _classify_ytdlp_error(outer) == ("unknown", None)

    @pytest.mark.parametrize(
        ("cause", "expected"),
        [
            (HTTPError(Response(io.BytesIO(b""), "https://e.invalid/", {}, status=403)), ("http_error", 403)),
            (RegexNotFoundError("Unable to extract title"), ("parser_drift", None)),
        ],
        ids=["http-403", "parser-drift"],
    )
    def test_specific_cause_wins_over_cda_no_formats(self, cause, expected):
        assert _classify_ytdlp_error(_download_error(ExtractorError(_NO_FORMATS, ie="CDA", cause=cause))) == expected


_MARKED_EMBED = "https://embed.example/e/EmbedPathC5b?sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b"
_FINAL_URL = "https://UserC5b:PassC5b@final-c5.example/PathC5b/LastC5b?sig=NamedC5b&BareC5b#FragC5b"
_COOKIE_OPTIONS = ExtractOptions(cookies_file="/home/CookieFileC5b.txt")
_RAW_TEXT = f"FreeC5b {_FINAL_URL} LastC5b Cookie: sid=CookieC5b Authorization: Bearer AuthC5b /home/CookieFileC5b.txt"


def _http(status: int) -> HTTPError:
    return HTTPError(
        Response(io.BytesIO(b"BodyC5b"), _FINAL_URL, {"Set-Cookie": "CookieC5b"}, status=status, reason="ReasonC5b")
    )


def _http_without_status() -> HTTPError:
    exc = _http(500)
    exc.status = None
    return exc


def _with_cause(exc: BaseException, cause: BaseException) -> BaseException:
    exc.__cause__ = cause
    return exc


def _extractor_error(cause: BaseException) -> DownloadError:
    return _download_error(ExtractorError(_RAW_TEXT, cause=cause, video_id="IdC5b"), _RAW_TEXT)


_FAILURES = {
    "http-403": (_extractor_error(_http(403)), "http_error", 403, "http_error"),
    "http-404-as-python-cause": (_with_cause(RuntimeError(_RAW_TEXT), _http(404)), "http_error", 404, "http_error"),
    "http-503": (_extractor_error(_http(503)), "http_error", 503, "http_error"),
    "http-without-status": (_extractor_error(_http_without_status()), "http_error", None, "http_error_no_status"),
    "timeout": (_extractor_error(TransportError(_RAW_TEXT, cause=TimeoutError(_RAW_TEXT))), "timeout", None, "timeout"),
    "transport": (
        _extractor_error(TransportError(_RAW_TEXT, cause=ConnectionResetError(_RAW_TEXT))),
        "network_error",
        None,
        "network_error",
    ),
    "unsupported": (_download_error(UnsupportedError(_FINAL_URL), _RAW_TEXT), "unsupported_host", None, "unsupported_host"),
    "regex": (_download_error(RegexNotFoundError(_RAW_TEXT), _RAW_TEXT), "parser_drift", None, "parser_drift"),
    "cda-no-formats": (
        _download_error(ExtractorError(_NO_FORMATS, ie="CDA", video_id="IdC5b"), _RAW_TEXT),
        "no_stream_url",
        None,
        "no_stream_url",
    ),
    "plain": (RuntimeError(_RAW_TEXT), "unknown", None, "unknown"),
}

# factories, because raising an exception leaves a traceback on it
_DEFERRED = {
    "unsupported": (lambda: UnsupportedError(_FINAL_URL), "unsupported_host", None),
    "http-404": (lambda: _http(404), "http_error", 404),
    "nested-http-503": (lambda: _download_error(_http(503), _RAW_TEXT), "http_error", 503),
    "timeout": (lambda: TimeoutError(_RAW_TEXT), "timeout", None),
    "foreign": (lambda: RuntimeError(_RAW_TEXT), "unknown", None),
}
_COLLECTIONS = pytest.mark.parametrize("collection", ["formats", "requested_formats"])


def _broken_info(collection: str, exc: BaseException, started: list[str], *entries: dict) -> dict:
    """``started`` proves that the failing collection was really read."""

    def _read():
        started.append(collection)
        yield from entries
        raise exc

    return {**_movie("top"), "formats": [_movie(720, 720)], collection: LazyList(_read())}


@pytest.mark.unit
class TestErrorsStayInsideTheAdapter:
    @staticmethod
    def _failure(ydl_cls: MagicMock) -> ExtractError:
        with patch("yt_dlp.YoutubeDL", ydl_cls), pytest.raises(ExtractError) as exc_info:
            resolve(_MARKED_EMBED, _REFERER, _COOKIE_OPTIONS)
        assert type(exc_info.value) is ExtractError
        return exc_info.value

    @pytest.mark.parametrize(("exc", "category", "status", "key"), _FAILURES.values(), ids=_FAILURES)
    def test_library_error_becomes_a_category_a_status_and_our_own_text(self, exc, category, status, key, leaked_markers):
        ydl_cls = MagicMock()
        ydl_cls.return_value.__enter__.return_value.extract_info.side_effect = exc
        ydl_cls.return_value.__exit__.return_value = False

        err = self._failure(ydl_cls)

        assert (err.category, err.http_status) == (category, status)
        assert leaked_markers(err) == []
        assert (err.__cause__, err.__context__) == (None, None)
        assert str(err) == MESSAGES["ytdlp"][key].format(status=status)

    @pytest.mark.parametrize("stage", ["construction", "closing"])
    def test_failure_around_the_extraction_is_reported_the_same_way(self, stage, leaked_markers):
        ydl_cls = MagicMock()
        ydl_cls.return_value.__enter__.return_value.extract_info.return_value = {"url": "https://cdn.example/v.mp4"}
        failing = ydl_cls if stage == "construction" else ydl_cls.return_value.__exit__
        failing.side_effect = _extractor_error(_http(403))

        err = self._failure(ydl_cls)

        assert (err.category, err.http_status) == ("http_error", 403)
        assert leaked_markers(err) == []
        assert (err.__cause__, err.__context__) == (None, None)

    @pytest.mark.parametrize(
        ("info", "key"),
        [(None, "no_info"), ({"id": "IdC5b", "formats": [{"url": "/PathC5b"}]}, "no_url")],
        ids=["no-info", "no-playable-format"],
    )
    def test_useless_result_does_not_quote_the_embed(self, info, key, leaked_markers):
        ydl_cls = MagicMock()
        ydl_cls.return_value.__enter__.return_value.extract_info.return_value = info
        ydl_cls.return_value.__exit__.return_value = False

        err = self._failure(ydl_cls)

        assert (err.category, err.http_status) == ("no_stream_url", None)
        assert leaked_markers(err) == []
        assert (err.__cause__, err.__context__) == (None, None)
        assert str(err) == MESSAGES["ytdlp"][key]

    @_COLLECTIONS
    @pytest.mark.parametrize(("make", "category", "status"), _DEFERRED.values(), ids=_DEFERRED)
    def test_error_while_reading_the_result_equals_one_from_the_extraction(
        self, make, category, status, collection, leaked_markers
    ):
        ydl_cls, started = MagicMock(), []
        ydl_cls.return_value.__exit__.return_value = False
        extract_info = ydl_cls.return_value.__enter__.return_value.extract_info
        extract_info.side_effect = [make(), _broken_info(collection, make(), started, _movie(480, 480))]

        errors = [self._failure(ydl_cls), self._failure(ydl_cls)]

        assert started == [collection]
        for err in errors:
            assert leaked_markers(err) == []
            assert (err.category, err.http_status) == (category, status)
            assert (err.__cause__, err.__context__) == (None, None)
            assert str(err) == MESSAGES["ytdlp"][category].format(status=status)

    @_COLLECTIONS
    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_interrupt_while_reading_the_result_is_not_wrapped(self, collection, interrupt):
        started: list[str] = []
        exc = interrupt()
        with _patch_ydl(_broken_info(collection, exc, started)), pytest.raises(interrupt) as exc_info:
            resolve(_EMBED, _REFERER)
        assert exc_info.value is exc
        assert started == [collection]

    @pytest.mark.parametrize("category", ["PathC5b", "no_info", "no_url", "http_error_no_status"])
    def test_only_known_categories_are_reported(self, category):
        err = extraction_error(category, 404)
        assert (err.category, err.http_status, str(err)) == ("unknown", 404, MESSAGES["ytdlp"]["unknown"])


@pytest.mark.unit
class TestLeakedMarkers:
    def test_project_path_and_session_name_are_not_leaks(self, leaked_markers):
        code = compile("raise RuntimeError('safe')", "/src/project-C5b/extract/ytdlp_resolver.py", "exec")
        with pytest.raises(RuntimeError) as exc_info:
            exec(code)
        assert "project-C5b" in "".join(traceback.format_exception(exc_info.value))
        assert leaked_markers(exc_info.value, "session_f2c5bd26.log", "c5b") == []

    @pytest.mark.parametrize(
        "marker", ["pAtHc5B", "BareC5b", "EmbedNamedC5b", "EmbedBareC5b", "EMBED_SECRET", "AuthC5b", "FINAL-c5.example"]
    )
    def test_a_single_marker_is_found(self, marker, leaked_markers):
        assert leaked_markers(RuntimeError(f"before/{marker}?after")) == [marker.lower()]

    def test_an_extra_marker_is_found_in_a_hidden_file_error(self, leaked_markers):
        with pytest.raises(ValueError) as exc_info:
            try:
                raise PermissionError(13, "denied", "safe.part", None, "NewC5h.part.bak")
            except PermissionError:
                raise ValueError("safe") from None
        assert leaked_markers(exc_info.value) == []
        assert leaked_markers(exc_info.value, extra=("NewC5h", "OtherC5h")) == ["newc5h"]
        assert leaked_markers("session_c5h.log", "/src/project-C5h/", extra=("NewC5h", "OtherC5h")) == []

    def test_ytdlp_error_is_found_in_a_suppressed_context(self, leaked_markers):
        with pytest.raises(ValueError) as exc_info:
            try:
                raise ExtractorError("plain")
            except ExtractorError:
                raise ValueError("safe") from None
        assert leaked_markers(exc_info.value) == ["ExtractorError"]

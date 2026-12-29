"""Tests for extract/ytdlp_resolver.py."""

import io
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError, ExtractorError, RegexNotFoundError, UnsupportedError

from alt_ani_core.config import USER_AGENT, ExtractOptions
from alt_ani_core.errors import OperationCancelled, StaleSessionError
from alt_ani_core.extract.common import ExtractError
from alt_ani_core.extract.ytdlp_resolver import _classify_ytdlp_error, resolve
from alt_ani_core.models import StreamProtocol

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
        with patch("yt_dlp.YoutubeDL", return_value=ydl), pytest.raises(ValueError, match="boom") as exc_info:
            resolve(_EMBED, _REFERER)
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

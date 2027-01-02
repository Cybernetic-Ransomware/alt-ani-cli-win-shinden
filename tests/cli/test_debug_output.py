"""--debug rendering and playback reporting: URLs become hosts and header values are left out at display time only."""

import io
from unittest.mock import patch

import pytest
from rich.console import Console

from alt_ani_cli.args import CliOptions
from alt_ani_cli.playback import (
    episode_title,
    playback_confirmed,
    print_debug,
    report_playback,
    warn_unsupported_headers,
)
from alt_ani_cli.player import mpv
from alt_ani_cli.player.runner import PlayResult
from alt_ani_core.models import EmbedURL, Stream, StreamProtocol, StreamVariant
from alt_ani_core.testing import make_stream

_URL = "https://cdn.example/x.mp4?token=SECRET"
_QUALITIES = {"1080p": "https://cdn.example/x1080.mp4?sig=ABC"}
_HEADERS = {
    "Authorization": "Bearer VERY_SECRET",
    "Cookie": "session=VERY_SECRET_TOO",
    "Referer": "https://embed.example/e/1?token=REF_SECRET",
    "User-Agent": "test-agent",
}
_EMBED = EmbedURL(url="https://embed.example/e/1?token=EMBED_SECRET", referer="https://shinden.pl/")


def _stream() -> Stream:
    return make_stream(_URL, headers=dict(_HEADERS), qualities=dict(_QUALITIES), ext="mp4")


def _render(stream: Stream, variant: StreamVariant | None = None, embed: EmbedURL = _EMBED, width: int = 300) -> str:
    buf = io.StringIO()
    console = Console(file=buf, width=width, legacy_windows=False, highlight=False)
    with patch("alt_ani_cli.ui.progress._get", return_value=console):
        print_debug(stream, variant or stream.default, embed)
    return buf.getvalue()


_RAW_EMBED = "https://UserC5b:PassC5b@WWW.Player.Example:8443/EmbedPathC5b?sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b"
_EMBED_MARKERS = {"userc5b", "passc5b", "embedpathc5b", "embednamedc5b", "embedbarec5b", "embedfragc5b"}


def _marked(host: str, tag: str) -> str:
    return f"https://{tag}User:{tag}Pass@{host}:8443/{tag}Path/v.mp4?sig={tag}Named&{tag}Bare#{tag}Frag"


def _lines(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines()]


def _rows(out: str) -> list[list[str]]:
    """Body cells of the rendered tables; a finished table row is the only line with the light column borders."""
    return [[cell.strip() for cell in line.strip().strip("│").split("│")] for line in out.splitlines() if "│" in line]


@pytest.mark.unit
class TestPrintDebugHidesUrls:
    def test_control_every_embed_marker_is_detectable(self, leaked_markers):
        assert set(leaked_markers(_RAW_EMBED)) == _EMBED_MARKERS

    def test_embed_is_reduced_to_its_host(self, leaked_markers):
        out = _render(make_stream("https://cdn.example/v.mp4"), embed=EmbedURL(url=_RAW_EMBED, referer="https://shinden.pl/"))
        assert leaked_markers(out) == []
        assert "Embed host: www.player.example" in _lines(out)
        assert "8443" not in out

    @pytest.mark.parametrize("width", [300, 40], ids=["wide", "narrow"])
    @pytest.mark.parametrize("ext", ["mp4", "m3u8"])
    @pytest.mark.parametrize("hosts", [("a.example", "b.example", "c.example"), ("a.example",) * 3], ids=["hosts", "one-host"])
    def test_every_variant_is_reduced_to_its_host(self, hosts, ext, width):
        tags = ("DefaultTagC5e", "ChosenTagC5e", "OtherTagC5e")
        urls = [_marked(host, tag) for host, tag in zip(hosts, tags, strict=True)]
        stream = make_stream(urls[0], qualities=dict(zip(("1080p", "720p", "480p"), urls, strict=True)), ext=ext)

        out = _render(stream, stream.select("720p"), width=width)

        assert all(tag in url for tag, url in zip(tags, urls, strict=True))
        assert "tagc5e" not in out.lower()
        assert f"Stream host: {hosts[1]}" in _lines(out)
        assert "Quality: 720p" in _lines(out)
        assert _rows(out) == [["", "1080p", hosts[0]], ["", "480p", hosts[2]], ["*", "720p", hosts[1]]]

    def test_only_the_chosen_one_of_two_equal_labels_is_marked(self):
        first, second = (
            StreamVariant(url=f"https://cdn.example/{name}", protocol=StreamProtocol.HLS, label="720p") for name in "ab"
        )
        out = _render(Stream(variants=(first, second)), second)
        assert _rows(out) == [["", "720p", "cdn.example"], ["*", "720p", "cdn.example"]]

    def test_only_the_chosen_one_of_two_equal_variants_is_marked(self):
        class NamesOnly(dict):
            def __eq__(self, other):
                raise AssertionError("header values were compared")

            __hash__ = None

        first, second = (
            StreamVariant(
                url="https://cdn.example/v", protocol=StreamProtocol.HLS, headers=NamesOnly({"Origin": "v"}), label="720p"
            )
            for _ in range(2)
        )
        rows = _rows(_render(Stream(variants=(first, second)), second))
        assert rows == [["Origin"], ["", "720p", "cdn.example"], ["*", "720p", "cdn.example"]]

    @pytest.mark.parametrize(
        "url",
        [
            "https://[::1/PathC5b",
            "https://cdn.example:PathC5b/v.mp4",
            "https://cdn.example/\x1b]0;PathC5b\x07",
            "https:///PathC5b",
            "/e/PathC5b",
            "sig=NamedC5b",
            "BareC5b",
        ],
        ids=["ipv6", "port", "control", "no-host", "relative", "named", "bare"],
    )
    def test_unreadable_urls_become_a_placeholder(self, url, leaked_markers):
        stream = make_stream(url, qualities={"720p": url})
        out = _render(stream, embed=EmbedURL(url=url, referer="https://shinden.pl/"))
        assert leaked_markers(url) != []
        assert leaked_markers(out) == []
        assert "Embed host: unknown-host" in _lines(out)
        assert "Stream host: unknown-host" in _lines(out)
        assert _rows(out) == [["*", "720p", "unknown-host"]]

    def test_secret_path_without_a_query_is_hidden(self, leaked_markers):
        out = _render(make_stream("https://cdn.example/PathC5b/v.mp4"))
        assert leaked_markers(out) == []
        assert "Stream host: cdn.example" in _lines(out)


_HEADER_NAMES = (
    "Authorization",
    "Cookie",
    "Referer",
    "User-Agent",
    "Origin",
    "X-Access-Token",
    "X-Csrf-Token",
    "X-Amz-Security-Token",
    "X-Foreign",
)


_MALFORMED_HEADER_NAMES = (
    "X-\x1b[2JPathC5b",
    "X\r\nPathC5b",
    "Cookie: PathC5b",
    "sid=PathC5b",
    "//cdn.example/PathC5b?BareC5b#FragC5b",
    "cdn.example/PathC5b",
    "/PathC5b",
    "?BareC5b",
    "#FragC5b",
    "a&BareC5b",
    "UserC5b@cdn.example",
    "%2FPathC5b",
    "",
)


@pytest.mark.unit
class TestPrintDebugHeaders:
    def test_names_are_listed_without_any_value(self):
        headers = {name: f"HeaderValue{i}C5e" for i, name in enumerate(_HEADER_NAMES)}
        out = _render(make_stream(headers=headers))
        assert "headervalue" in str(headers).lower()
        assert "headervalue" not in out.lower()
        assert _rows(out) == [[name] for name in _HEADER_NAMES]

    def test_only_the_chosen_variant_headers_are_listed(self):
        default, chosen = (
            StreamVariant(url="https://cdn.example/v", protocol=StreamProtocol.HLS, headers={name: "v"}, label="")
            for name in ("X-Default", "X-Chosen")
        )
        assert _rows(_render(Stream(variants=(default, chosen)), chosen)) == [["X-Chosen"]]

    def test_values_are_never_read(self):
        class Unreadable:
            def __str__(self):
                raise AssertionError("a header value was formatted")

            __repr__ = __format__ = __str__

        variant = StreamVariant(url="https://cdn.example/v", protocol=StreamProtocol.HLS, headers={"X-Foreign": Unreadable()})
        assert _rows(_render(Stream(variants=(variant,)))) == [["X-Foreign"]]

    @pytest.mark.parametrize("name", _MALFORMED_HEADER_NAMES)
    def test_malformed_names_are_left_out_without_an_empty_table(self, name):
        assert "HTTP headers" not in _render(make_stream(headers={name: "v"}))
        assert _rows(_render(make_stream(headers={name: "v", "Origin": "v"}))) == [["Origin"]]


@pytest.mark.unit
class TestPrintDebugContent:
    def test_protocol_and_container_of_the_chosen_variant(self):
        out = _render(_stream())
        assert "Protocol: progressive" in out
        assert "Ext: mp4" in out

    def test_hls_variant_without_container_is_shown_as_m3u8(self):
        out = _render(make_stream("https://cdn.example/master.m3u8", ext="m3u8"))
        assert "Protocol: hls" in out
        assert "Ext: m3u8" in out

    def test_dash_variant_without_container_is_shown_as_mpd(self):
        out = _render(Stream.single("https://cdn.example/manifest.mpd", StreamProtocol.DASH))
        assert "Protocol: dash" in _lines(out)
        assert "Ext: mpd" in _lines(out)

    def test_progressive_variant_without_container_has_an_unknown_ext(self):
        out = _render(Stream.single("https://cdn.example/v", StreamProtocol.PROGRESSIVE))
        assert "Ext: unknown" in _lines(out)

    @pytest.mark.parametrize(
        "container",
        [
            "https://cdn.example/PathC5b?BareC5b#FragC5b",
            "//cdn.example/PathC5b",
            "mp4?BareC5b",
            "mp4\nPathC5b",
            "BareC5b",
        ],
    )
    def test_container_that_is_not_an_extension_is_hidden(self, container, leaked_markers):
        out = _render(make_stream("https://cdn.example/v", ext=container))
        assert leaked_markers(container) != []
        assert leaked_markers(out) == []
        assert "Ext: unknown" in _lines(out)

    @pytest.mark.parametrize("container", ["mp4", "webm", "mkv", "3gp", "m2ts", "MP4"])
    def test_ordinary_extensions_are_shown(self, container):
        assert f"Ext: {container}" in _lines(_render(make_stream(ext=container)))

    def test_quality_table_lists_labelled_variants_only(self):
        out = _render(_stream())
        assert "Available qualities" in out
        assert [row for row in _rows(out) if len(row) == 3] == [["", "1080p", "cdn.example"]]
        assert "Quality:" not in out

    def test_no_tables_without_headers_and_qualities(self):
        out = _render(make_stream("https://cdn.example/plain.mp4"))
        assert _lines(out) == [
            "",
            "Embed host: embed.example",
            "Stream host: cdn.example",
            "Protocol: progressive",
            "Ext: mp4",
        ]


@pytest.mark.unit
class TestPrintDebugRendersDataLiterally:
    def test_quality_labels_are_verbatim(self):
        url = "https://cdn.example/v.mp4"
        out = _render(make_stream(url, qualities={"[b]1080p[/b] :joy:": url}))
        assert "Quality: [b]1080p[/b] :joy:" in _lines(out)
        assert _rows(out) == [["*", "[b]1080p[/b] :joy:", "cdn.example"]]

    def test_labels_stay_bold(self):
        buf = io.StringIO()
        console = Console(file=buf, width=300, force_terminal=True, color_system="truecolor", highlight=False)
        with patch("alt_ani_cli.ui.progress._get", return_value=console):
            print_debug(_stream(), _stream().default, _EMBED)
        assert "\x1b[1mEmbed host:\x1b[0m embed.example" in buf.getvalue()


@pytest.mark.unit
class TestRedactionLeavesRuntimeDataIntact:
    def test_print_debug_does_not_mutate_stream(self):
        stream = _stream()
        _render(stream)
        assert stream.default.url == _URL
        assert {v.label: v.url for v in stream.variants if v.label} == _QUALITIES
        assert all(v.headers == _HEADERS for v in stream.variants)
        assert _EMBED.url == "https://embed.example/e/1?token=EMBED_SECRET"

    def test_player_command_still_gets_raw_url_and_headers(self):
        stream = _stream()
        _render(stream)
        with patch("alt_ani_cli.player.mpv._find", return_value="mpv"):
            cmd = mpv.build(stream.default, title="t")
        assert _URL in cmd
        assert "--referrer=https://embed.example/e/1?token=REF_SECRET" in cmd
        fields = next(a for a in cmd if a.startswith("--http-header-fields="))
        assert "Authorization: Bearer VERY_SECRET" in fields
        assert "Cookie: session=VERY_SECRET_TOO" in fields


@pytest.mark.unit
class TestPlaybackConfirmed:
    def test_detached_playback_always_counts(self):
        assert playback_confirmed(PlayResult(rc=0, elapsed=0.0), no_detach=False) is True
        assert playback_confirmed(PlayResult(rc=1, elapsed=0.0), no_detach=False) is True

    def test_attached_playback_counts_after_the_fast_exit_threshold(self):
        assert playback_confirmed(PlayResult(rc=0, elapsed=2.0), no_detach=True) is True

    def test_attached_fast_exit_does_not_count(self):
        assert playback_confirmed(PlayResult(rc=0, elapsed=1.9), no_detach=True) is False

    def test_attached_failure_does_not_count(self):
        assert playback_confirmed(PlayResult(rc=2, elapsed=60.0), no_detach=True) is False


@pytest.mark.unit
class TestReportPlayback:
    _TITLE = "Fate — Odcinek 3"

    def test_detached_reports_success_without_an_mpv_log(self, console, diag_events, no_mpv_log_access):
        report_playback(PlayResult(rc=0, elapsed=0.0), CliOptions(), self._TITLE)

        assert console.messages == [("success", f"Odtwarzam w mpv: {self._TITLE}")]
        assert diag_events == [
            ("playback_result", {"kind": "mpv", "rc": 0, "elapsed": "0.000", "confirmed": True, "mpv_log": None})
        ]

    @pytest.mark.parametrize(
        ("no_detach", "result", "level"),
        [
            (False, PlayResult(rc=0, elapsed=0.0), "success"),
            (True, PlayResult(rc=0, elapsed=5.0), "success"),
            (True, PlayResult(rc=0, elapsed=0.4), "warn"),
            (True, PlayResult(rc=2, elapsed=5.0), "error"),
        ],
        ids=["detached", "attached", "fast-exit", "failure"],
    )
    def test_requested_mpv_log_is_reported_whatever_the_outcome(
        self, console, cli_paths, diag_events, no_detach, result, level
    ):
        report_playback(result, CliOptions(no_detach=no_detach, mpv_log=True), self._TITLE)

        assert [kind for kind, _ in console.messages] == [level, "info"]
        assert console.of("info") == [f"Ścieżka logu mpv: {cli_paths.mpv_log}"]
        assert not cli_paths.mpv_log.exists()
        assert diag_events[0][1]["mpv_log"] == str(cli_paths.mpv_log)

    def test_attached_nonzero_exit_is_an_error(self, console, diag_events):
        report_playback(PlayResult(rc=3, elapsed=10.0), CliOptions(no_detach=True), self._TITLE)

        assert console.of("success") == []
        (error,) = console.of("error")
        assert "kodem 3" in error
        assert self._TITLE in error
        assert diag_events[0][1]["confirmed"] is False

    def test_attached_fast_exit_is_unconfirmed(self, console, diag_events):
        report_playback(PlayResult(rc=0, elapsed=0.4), CliOptions(no_detach=True), self._TITLE)

        assert console.of("success") == []
        (warning,) = console.of("warn")
        assert "0.4s" in warning
        assert diag_events[0][1]["confirmed"] is False

    def test_attached_long_playback_is_a_success(self, console, diag_events):
        report_playback(PlayResult(rc=0, elapsed=30.0), CliOptions(no_detach=True), self._TITLE)

        assert console.of("success") == [f"Odtwarzam w mpv: {self._TITLE}"]
        assert console.of("error") == console.of("warn") == []
        assert diag_events[0][1]["confirmed"] is True

    @pytest.mark.parametrize("mpv_log", [False, True])
    def test_vlc_has_no_mpv_log_hint(self, console, diag_events, no_mpv_log_access, mpv_log):
        report_playback(PlayResult(rc=0, elapsed=0.0), CliOptions(vlc=True, mpv_log=mpv_log), self._TITLE)

        assert console.of("success") == [f"Odtwarzam w vlc: {self._TITLE}"]
        assert console.of("info") == []
        assert diag_events[0][1]["kind"] == "vlc"
        assert diag_events[0][1]["mpv_log"] is None


@pytest.mark.unit
class TestEpisodeTitle:
    @pytest.mark.parametrize(("number", "expected"), [(3.0, "Fate — Odcinek 3"), (12.5, "Fate — Odcinek 12.5")])
    def test_whole_numbers_drop_the_fraction(self, number, expected):
        assert episode_title("Fate", number) == expected


@pytest.mark.unit
class TestWarnUnsupportedHeaders:
    _HEADERS = {"user-agent": "UA-VALUE", "Referer": "https://r.example/REF", "Origin": "https://o.example/ORIGIN"}

    def test_vlc_warns_with_header_names_only(self):
        variant = make_stream(headers=self._HEADERS).default
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            warn_unsupported_headers(variant, "vlc")
        [message] = [call.args[0] for call in mock_warn.call_args_list]
        assert "Origin" in message
        for value in ("o.example", "ORIGIN", "UA-VALUE", "REF", "user-agent", "Referer"):
            assert value not in message

    def test_vlc_warning_leaves_out_malformed_names(self, leaked_markers):
        variant = make_stream(headers=dict.fromkeys((*_MALFORMED_HEADER_NAMES, "Origin"), "v")).default
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            warn_unsupported_headers(variant, "vlc")
        [message] = [call.args[0] for call in mock_warn.call_args_list]
        assert "Origin" in message
        assert leaked_markers(message) == []

    def test_vlc_is_silent_when_every_header_is_supported(self):
        variant = make_stream(headers={"User-Agent": "u", "Referer": "r"}).default
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            warn_unsupported_headers(variant, "vlc")
        mock_warn.assert_not_called()

    def test_mpv_is_never_warned(self):
        variant = make_stream(headers=self._HEADERS).default
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            warn_unsupported_headers(variant, "mpv")
        mock_warn.assert_not_called()

"""Tests for player command builders — mpv and vlc."""

from unittest.mock import patch

import pytest

from alt_ani_cli.player import build_command, mpv
from alt_ani_cli.player.mpv import build as build_mpv
from alt_ani_cli.player.validation import InvalidStreamUrlError
from alt_ani_cli.player.vlc import build as build_vlc
from alt_ani_cli.player.vlc import unsupported_headers
from alt_ani_core.config import USER_AGENT
from alt_ani_core.models import StreamProtocol, StreamVariant


def _stream(**kw):
    defaults = dict(
        url="https://cdn.example.com/ep1.mp4",
        protocol=StreamProtocol.PROGRESSIVE,
        headers={"Referer": "https://shinden.pl/", "User-Agent": "TestUA"},
        container="mp4",
    )
    defaults.update(kw)
    return StreamVariant(**defaults)


@pytest.fixture(autouse=True)
def mock_find_player():
    with (
        patch("alt_ani_cli.player.mpv._find", return_value="mpv.exe"),
        patch("alt_ani_cli.player.vlc._find", return_value="vlc.exe"),
    ):
        yield


@pytest.mark.unit
class TestBuildMpv:
    def test_includes_referrer(self):
        cmd = build_mpv(_stream(), title="TestAnime ep1")
        assert any("--referrer=https://shinden.pl/" in arg for arg in cmd)

    def test_includes_title(self):
        cmd = build_mpv(_stream(), title="TestAnime ep1")
        assert any("TestAnime ep1" in arg for arg in cmd)

    def test_no_referrer_when_absent(self):
        cmd = build_mpv(_stream(url="https://cdn.example.com/ep.mp4", headers={}), title="X")
        assert not any("--referrer" in arg for arg in cmd)

    def test_passes_through_extra_headers(self):
        stream = _stream(headers={"Referer": "https://shinden.pl/", "User-Agent": "TestUA", "Origin": "https://playmate.to"})
        cmd = build_mpv(stream, title="X")
        assert any(arg == "--http-header-fields=Origin: https://playmate.to" for arg in cmd)

    def test_no_extra_header_flag_when_only_standard_headers(self):
        cmd = build_mpv(_stream(), title="X")
        assert not any("--http-header-fields" in arg for arg in cmd)

    def test_escapes_comma_in_extra_header_value(self):
        stream = _stream(headers={"Referer": "https://shinden.pl/", "User-Agent": "TestUA", "Cookie": "a=1, b=2"})
        cmd = build_mpv(stream, title="X")
        assert any(arg == "--http-header-fields=Cookie: a=1\\, b=2" for arg in cmd)

    def test_extra_header_lookup_is_case_insensitive_for_standard_headers(self):
        stream = _stream(headers={"referer": "https://shinden.pl/", "user-agent": "TestUA"})
        cmd = build_mpv(stream, title="X")
        assert not any("--http-header-fields" in arg for arg in cmd)
        assert "--user-agent=TestUA" in cmd
        assert "--referrer=https://shinden.pl/" in cmd

    def test_includes_reconnect_hardening(self):
        cmd = build_mpv(_stream(), title="X")
        assert "--stream-lavf-o=reconnect=1,reconnect_streamed=1" in cmd

    @pytest.mark.parametrize("no_detach", [True, False])
    def test_hls_appends_only_the_persistent_connection_override(self, no_detach):
        url = "https://cdn.example.com/stream/abc?token=T"
        cmd = build_mpv(_stream(url=url, protocol=StreamProtocol.HLS, container=None), title="X", no_detach=no_detach)
        assert [arg for arg in cmd if arg.startswith("--demuxer-lavf-o")] == ["--demuxer-lavf-o-append=http_persistent=0"]
        assert cmd.count("--stream-lavf-o=reconnect=1,reconnect_streamed=1") == 1
        assert cmd[1] == url

    @pytest.mark.parametrize(
        ("protocol", "url"),
        [
            (StreamProtocol.PROGRESSIVE, "https://cdn.example.com/ep1.mp4?from=master.m3u8"),
            (StreamProtocol.DASH, "https://cdn.example.com/manifest.mpd"),
        ],
    )
    def test_other_protocols_keep_persistent_connections(self, protocol, url):
        cmd = build_mpv(_stream(url=url, protocol=protocol), title="X")
        assert not any(arg.startswith("--demuxer-lavf-o") for arg in cmd)
        assert "--stream-lavf-o=reconnect=1,reconnect_streamed=1" in cmd

    def test_stream_url_is_passed_verbatim(self):
        cmd = build_mpv(_stream(url="https://cdn.example.com/master.m3u8?token=T", protocol=StreamProtocol.HLS), title="X")
        assert cmd[:2] == ["mpv.exe", "https://cdn.example.com/master.m3u8?token=T"]

    def test_log_file_lives_in_the_cli_cache_dir(self, cli_paths):
        assert mpv.log_file() == cli_paths.mpv_log
        assert cli_paths.mpv_log == cli_paths.cache_dir / "mpv-debug.log"

    def test_no_detach_omits_no_terminal_flag(self):
        cmd = build_mpv(_stream(), title="X", no_detach=True)
        assert "--no-terminal" not in cmd

    def test_detached_mode_adds_no_terminal_flag(self):
        cmd = build_mpv(_stream(), title="X", no_detach=False)
        assert "--no-terminal" in cmd


_HLS_OPTION = ["--demuxer-lavf-o-append=http_persistent=0"]


@pytest.mark.unit
class TestMpvLogOptIn:
    @pytest.fixture(params=[False, True], ids=["detached", "attached"])
    def no_detach(self, request):
        return request.param

    @pytest.fixture(
        params=[
            (StreamProtocol.PROGRESSIVE, "https://cdn.example.com/ep1.mp4", []),
            (StreamProtocol.HLS, "https://cdn.example.com/master.m3u8", _HLS_OPTION),
            (StreamProtocol.DASH, "https://cdn.example.com/manifest.mpd", []),
        ],
        ids=["mp4", "hls", "dash"],
    )
    def case(self, request, no_detach):
        protocol, url, extra = request.param
        base = [
            "mpv.exe",
            url,
            "--force-media-title=X",
            "--user-agent=TestUA",
            "--referrer=https://shinden.pl/",
            "--stream-lavf-o=reconnect=1,reconnect_streamed=1",
            *extra,
        ]
        return _stream(url=url, protocol=protocol), base, [] if no_detach else ["--no-terminal"]

    def test_default_command_has_no_logging_options(self, case, no_detach, no_mpv_log_access, cli_paths):
        stream, base, terminal = case
        assert build_mpv(stream, title="X", no_detach=no_detach) == [*base, *terminal]
        assert not cli_paths.cache_dir.exists()

    def test_flag_adds_exactly_one_log_file(self, case, no_detach, cli_paths):
        stream, base, terminal = case
        cmd = build_mpv(stream, title="X", no_detach=no_detach, mpv_log=True)
        assert cmd == [*base, f"--log-file={cli_paths.mpv_log}", *terminal]
        assert cli_paths.cache_dir.is_dir()
        assert not cli_paths.mpv_log.exists()

    def test_log_from_an_earlier_session_is_left_alone(self, no_detach, no_mpv_log_access, cli_paths):
        cli_paths.cache_dir.mkdir(parents=True)
        cli_paths.mpv_log.write_text("old session", encoding="utf-8")
        before = cli_paths.mpv_log.stat()
        build_mpv(_stream(), title="X", no_detach=no_detach)
        after = cli_paths.mpv_log.stat()
        assert cli_paths.mpv_log.read_text(encoding="utf-8") == "old session"
        assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)

    def test_path_with_spaces_stays_one_argument(self, tmp_path, monkeypatch):
        log = tmp_path / "my cache dir" / "mpv-debug.log"
        monkeypatch.setattr(mpv, "log_file", lambda: log)
        assert build_mpv(_stream(), title="X", mpv_log=True).count(f"--log-file={log}") == 1
        assert log.parent.is_dir()


@pytest.mark.unit
class TestFindMpv:
    # Overrides the module-level autouse fixture, which mocks out _find() itself —
    # these tests exercise the real _find() implementation.
    @pytest.fixture(autouse=True)
    def mock_find_player(self):
        yield

    def test_no_detach_prefers_mpv_com(self, monkeypatch):
        from alt_ani_cli.player.mpv import _find

        monkeypatch.delenv("ANI_CLI_PLAYER", raising=False)
        calls: list[str] = []

        def _which(name):
            calls.append(name)
            return f"C:\\{name}" if name == "mpv.com" else None

        with patch("alt_ani_cli.player.mpv.shutil.which", side_effect=_which):
            path = _find(no_detach=True)
        assert path == "C:\\mpv.com"
        assert calls[0] == "mpv.com"

    def test_detached_prefers_mpv_exe(self, monkeypatch):
        from alt_ani_cli.player.mpv import _find

        monkeypatch.delenv("ANI_CLI_PLAYER", raising=False)
        calls: list[str] = []

        def _which(name):
            calls.append(name)
            return f"C:\\{name}" if name == "mpv.exe" else None

        with patch("alt_ani_cli.player.mpv.shutil.which", side_effect=_which):
            path = _find(no_detach=False)
        assert path == "C:\\mpv.exe"
        assert calls[0] == "mpv.exe"


@pytest.mark.unit
class TestBuildVlc:
    def test_uses_http_referrer(self):
        cmd = build_vlc(_stream(), title="TestAnime ep1")
        assert any("--http-referrer=https://shinden.pl/" in arg for arg in cmd)

    def test_uses_meta_title(self):
        cmd = build_vlc(_stream(), title="TestAnime ep1")
        assert any("--meta-title=TestAnime ep1" in arg for arg in cmd)

    def test_play_and_exit(self):
        assert "--play-and-exit" in build_vlc(_stream(), title="X")

    def test_stream_url_is_passed_verbatim(self):
        cmd = build_vlc(_stream(url="https://cdn.example.com/master.m3u8?token=T", protocol=StreamProtocol.HLS), title="X")
        assert cmd[:2] == ["vlc.exe", "https://cdn.example.com/master.m3u8?token=T"]

    def test_uses_variant_user_agent(self):
        assert "--http-user-agent=TestUA" in build_vlc(_stream(), title="X")

    @pytest.mark.parametrize(
        ("ua_name", "referer_name"),
        [("user-agent", "referer"), ("USER-AGENT", "REFERER"), ("User-agent", "ReFeReR")],
    )
    def test_header_names_are_matched_case_insensitively(self, ua_name, referer_name):
        cmd = build_vlc(_stream(headers={ua_name: "UA1", referer_name: "https://r.example/"}), title="X")
        assert "--http-user-agent=UA1" in cmd
        assert "--http-referrer=https://r.example/" in cmd

    def test_default_user_agent_when_absent(self):
        cmd = build_vlc(_stream(headers={"Referer": "https://r.example/"}), title="X")
        assert f"--http-user-agent={USER_AGENT}" in cmd

    def test_no_referrer_when_absent(self):
        assert not any(arg.startswith("--http-referrer") for arg in build_vlc(_stream(headers={}), title="X"))

    def test_extra_headers_add_no_vlc_options(self):
        headers = {"user-agent": "UA1", "referer": "https://r.example/", "Origin": "https://o.example", "X-A": "1"}
        cmd = build_vlc(
            _stream(url="https://cdn.example.com/v.m3u8", protocol=StreamProtocol.HLS, headers=headers), title="Show [1]"
        )
        assert cmd == [
            "vlc.exe",
            "https://cdn.example.com/v.m3u8",
            "--play-and-exit",
            "--meta-title=Show [1]",
            "--http-user-agent=UA1",
            "--http-referrer=https://r.example/",
        ]

    def test_origin_is_never_sent_as_referrer(self):
        cmd = build_vlc(_stream(headers={"Origin": "https://o.example"}), title="X")
        assert not any("o.example" in arg for arg in cmd)


@pytest.mark.unit
class TestStreamUrlValidation:
    @pytest.mark.parametrize("build", [build_mpv, build_vlc], ids=["mpv", "vlc"])
    @pytest.mark.parametrize(
        "url",
        [
            "HTTPS://CDN.example:8443//a%2Fb/@x?b=2&a=1&b=1&sig=x%2Fy%3D",
            "http://[2001:db8::1]:8080/hls/stream",
        ],
        ids=["signed", "ipv6-hls-without-extension"],
    )
    def test_valid_url_stays_untouched(self, build, url):
        assert build(_stream(url=url, protocol=StreamProtocol.HLS), title="X")[1] == url

    @pytest.mark.parametrize("url", ["--script=/tmp/x.lua", "/home/user/v.mp4", "https://cdn.example:99999/v.mp4", None])
    @pytest.mark.parametrize(("build", "module"), [(build_mpv, "mpv"), (build_vlc, "vlc")], ids=["mpv", "vlc"])
    def test_invalid_url_is_refused_before_anything_else(self, build, module, url, cli_paths):
        with patch(f"alt_ani_cli.player.{module}._find", return_value="player") as find, pytest.raises(InvalidStreamUrlError):
            build(_stream(url=url), title="X")
        find.assert_not_called()
        assert not cli_paths.cache_dir.exists()

    def test_invalid_url_is_refused_before_the_log_directory_is_created(self, no_mpv_log_access, cli_paths):
        with patch("alt_ani_cli.player.mpv._find") as find, pytest.raises(InvalidStreamUrlError):
            build_mpv(_stream(url="--script=/tmp/x.lua"), title="X", mpv_log=True)
        find.assert_not_called()
        assert not cli_paths.cache_dir.exists()


@pytest.mark.unit
class TestVlcUnsupportedHeaders:
    def test_lists_only_headers_vlc_cannot_send(self):
        headers = {"USER-AGENT": "u", "referer": "r", "Origin": "o", "X-Token": "t"}
        assert unsupported_headers(headers) == ["Origin", "X-Token"]

    def test_empty_when_only_standard_headers(self):
        assert unsupported_headers({"User-Agent": "u", "Referer": "r"}) == []


@pytest.mark.unit
class TestBuildCommand:
    def test_mpv_kind_builds_mpv_command_for_the_variant(self):
        variant = _stream()
        assert build_command("mpv", variant, title="X", no_detach=True) == build_mpv(variant, title="X", no_detach=True)

    def test_vlc_kind_builds_vlc_command_for_the_variant(self):
        variant = _stream()
        assert build_command("vlc", variant, title="X") == build_vlc(variant, title="X")

    def test_mpv_log_reaches_the_mpv_builder(self, cli_paths):
        assert f"--log-file={cli_paths.mpv_log}" in build_command("mpv", _stream(), title="X", mpv_log=True)

    @pytest.mark.parametrize("no_detach", [True, False])
    def test_vlc_ignores_mpv_log(self, no_detach, no_mpv_log_access, cli_paths):
        cmd = build_command("vlc", _stream(), title="X", no_detach=no_detach, mpv_log=True)
        assert cmd == build_vlc(_stream(), title="X")
        assert not cli_paths.cache_dir.exists()

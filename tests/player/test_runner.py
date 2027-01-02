"""Tests for player/runner.py — subprocess launch and PlayResult reporting."""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from alt_ani_cli.content import CONTENT
from alt_ani_cli.player.runner import PlayResult, play
from alt_ani_cli.player.validation import InvalidStreamUrlError
from alt_ani_core.errors import PlayerNotFoundError
from alt_ani_core.models import StreamProtocol, StreamVariant


def _stream():
    return StreamVariant(url="https://cdn.example.com/v.m3u8", protocol=StreamProtocol.HLS)


@pytest.mark.unit
class TestPlay:
    def test_no_detach_returns_real_rc_and_measured_elapsed(self):
        with (
            patch("alt_ani_cli.player.runner.build_command", return_value=["mpv", "url"]) as build,
            patch("alt_ani_cli.player.runner.subprocess.run", return_value=MagicMock(returncode=7)) as run,
            patch("alt_ani_cli.player.runner.time.monotonic", side_effect=[10.0, 13.5]),
        ):
            result = play(_stream(), kind="mpv", title="X", no_detach=True)
        build.assert_called_once_with("mpv", _stream(), title="X", no_detach=True, mpv_log=False)
        run.assert_called_once_with(["mpv", "url"])
        assert result.rc == 7
        assert result.elapsed == 3.5

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    def test_detached_returns_rc_zero_elapsed_zero_without_waiting(self, platform):
        with (
            patch("alt_ani_cli.player.runner.build_command", return_value=["mpv", "url"]),
            patch("alt_ani_cli.player.runner.subprocess.Popen") as mock_popen,
            patch("alt_ani_cli.player.runner.subprocess.run") as run,
            patch("alt_ani_cli.player.runner.sys", SimpleNamespace(platform=platform)),
            patch.object(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True),
            patch.object(subprocess, "DETACHED_PROCESS", 0x8, create=True),
        ):
            result = play(_stream(), kind="mpv", title="X", no_detach=False)
        assert result.rc == 0
        assert result.elapsed == 0.0
        mock_popen.assert_called_once()
        args, kwargs = mock_popen.call_args
        assert args == (["mpv", "url"],)
        # the player must outlive the terminal and never write into it
        assert kwargs["stdout"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL
        if platform == "win32":
            assert kwargs["creationflags"] == 0x200 | 0x8 and "start_new_session" not in kwargs
        else:
            assert kwargs["start_new_session"] is True and "creationflags" not in kwargs
        run.assert_not_called()
        mock_popen.return_value.wait.assert_not_called()
        mock_popen.return_value.communicate.assert_not_called()


@pytest.mark.unit
class TestPlayThroughTheRealBuilders:
    @pytest.fixture
    def processes(self):
        with (
            patch("alt_ani_cli.player.mpv._find", return_value="mpv"),
            patch("alt_ani_cli.player.vlc._find", return_value="vlc"),
            patch("alt_ani_cli.player.runner.subprocess.run", return_value=MagicMock(returncode=0)) as run,
            patch("alt_ani_cli.player.runner.subprocess.Popen") as popen,
        ):
            yield SimpleNamespace(run=run, popen=popen)

    @pytest.mark.parametrize("no_detach", [True, False], ids=["attached", "detached"])
    @pytest.mark.parametrize("kind", ["mpv", "vlc"])
    def test_invalid_url_starts_no_process(self, processes, kind, no_detach):
        stream = StreamVariant(url="--script=/tmp/x.lua", protocol=StreamProtocol.HLS)
        with pytest.raises(InvalidStreamUrlError):
            play(stream, kind=kind, title="X", no_detach=no_detach)
        processes.run.assert_not_called()
        processes.popen.assert_not_called()

    @pytest.mark.parametrize(("kind", "no_detach"), [("mpv", False), ("vlc", True)])
    def test_valid_url_is_the_first_argument(self, processes, kind, no_detach):
        play(_stream(), kind=kind, title="X", no_detach=no_detach)
        started, idle = (processes.run, processes.popen) if no_detach else (processes.popen, processes.run)
        assert started.call_args.args[0][:2] == [kind, _stream().url]
        idle.assert_not_called()


_WARNING = CONTENT["progress"]["mpv_log_warning"]


@pytest.mark.unit
class TestMpvLogWarning:
    @pytest.fixture
    def order(self, player_processes, monkeypatch):
        """Warnings take time here, so a warning inside the measured span would show up in ``elapsed``."""
        seen: list[str] = []

        def warn(message):
            player_processes.now += 100.0
            seen.append(message)

        monkeypatch.setattr("alt_ani_cli.ui.progress.warn", warn)
        player_processes.on_start = lambda: seen.append("start")
        return seen

    @pytest.mark.parametrize(("no_detach", "elapsed"), [(True, 5.0), (False, 0.0)], ids=["attached", "detached"])
    def test_warns_once_right_before_the_process_starts(self, order, player_processes, cli_paths, no_detach, elapsed):
        result = play(_stream(), kind="mpv", title="X", no_detach=no_detach, mpv_log=True)
        assert order == [_WARNING, "start"]
        assert result == PlayResult(rc=0, elapsed=elapsed)
        assert player_processes.commands[0].count(f"--log-file={cli_paths.mpv_log}") == 1

    @pytest.mark.parametrize("no_detach", [True, False], ids=["attached", "detached"])
    @pytest.mark.parametrize(("kind", "flags"), [("mpv", {}), ("vlc", {}), ("vlc", {"mpv_log": True})])
    def test_silent_without_an_mpv_log(self, order, player_processes, no_mpv_log_access, cli_paths, kind, flags, no_detach):
        play(_stream(), kind=kind, title="X", no_detach=no_detach, **flags)
        assert order == ["start"]
        assert not any("log" in arg or "msg-level" in arg for arg in player_processes.commands[0])
        assert not cli_paths.cache_dir.exists()

    def test_silent_when_the_url_is_refused(self, order):
        with pytest.raises(InvalidStreamUrlError):
            play(StreamVariant(url="/v.mp4", protocol=StreamProtocol.HLS), kind="mpv", title="X", mpv_log=True)
        assert order == []

    def test_silent_when_mpv_is_missing(self, order, cli_paths):
        with (
            patch("alt_ani_cli.player.mpv._find", side_effect=PlayerNotFoundError("missing")),
            pytest.raises(PlayerNotFoundError),
        ):
            play(_stream(), kind="mpv", title="X", mpv_log=True)
        assert order == []
        assert not cli_paths.cache_dir.exists()

    def test_goes_to_stderr_without_stream_data(self, player_processes, capsys):
        stream = StreamVariant(
            url="https://cdn.example.com/SECRET.m3u8", protocol=StreamProtocol.HLS, headers={"Cookie": "a=SECRET"}
        )
        play(stream, kind="mpv", title="X", mpv_log=True)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert " ".join(_WARNING.split()) in " ".join(captured.err.split())
        assert "SECRET" not in captured.err and "cdn.example.com" not in captured.err

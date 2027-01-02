import shlex
from unittest.mock import MagicMock, patch

import pytest
from offline.servers import MARKED_PATH, Resource, ServerState, marked_variant, random_body, serve

from alt_ani_cli.args import CliOptions
from alt_ani_cli.content import CONTENT, EXCEPTIONS_PL
from alt_ani_cli.event_renderer import ConsoleEvents
from alt_ani_cli.flow.handlers import HANDLERS, handle_run_action
from alt_ani_cli.flow.state import BACK, Screen
from alt_ani_cli.player.runner import PlayResult
from alt_ani_core import diagnostics
from alt_ani_core.errors import DownloadFailedError, DownloadTargetError, PlayerNotFoundError
from alt_ani_core.models import EpisodeListing, Stream
from alt_ani_core.testing import make_stream

from .support import (
    EMBED,
    EP1,
    EP2,
    EP4,
    EP5,
    EP6,
    EP7,
    PLAYER,
    PLAYER2,
    SERIES_REF,
    STREAM,
    STREAM_B,
    FakeDownloads,
    batch_state,
    download_state,
    make_state,
    resolved_for,
    run_download,
)

_PROG = CONTENT["progress"]
_DOWNLOAD_RUN = "alt_ani_cli.flow.handlers.download.run"
_QUALITY_STREAM = make_stream(
    "https://cdn.example.com/v.m3u8",
    qualities={"480p": "https://cdn.example.com/480.m3u8", "1080p": "https://cdn.example.com/1080.m3u8"},
    ext="m3u8",
)


def _play_state(episode_action="play", **option_fields):
    return make_state(
        options=CliOptions(**option_fields),
        ref=SERIES_REF,
        targets=[EP1],
        ep_idx=0,
        resolved=resolved_for(PLAYER, STREAM, EMBED),
        episode_action=episode_action,
        players=[PLAYER],
        chosen_player=PLAYER,
    )


@pytest.mark.unit
class TestHandleRunActionPlaybackReporting:
    """no_detach's return code must actually be surfaced — see mpv.py --no-detach diagnostics."""

    def test_no_detach_nonzero_rc_reports_error_not_success(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=1, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.success") as mock_success,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            handle_run_action(state)
        mock_error.assert_called_once()
        mock_success.assert_not_called()
        mock_warn.assert_not_called()

    def test_no_detach_zero_rc_slow_exit_reports_success(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.success") as mock_success,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            handle_run_action(state)
        mock_success.assert_called_once()
        mock_error.assert_not_called()
        mock_warn.assert_not_called()

    def test_no_detach_zero_rc_fast_exit_reports_unconfirmed_not_success(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=0.1)),
            patch("alt_ani_cli.ui.progress.success") as mock_success,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            handle_run_action(state)
        mock_warn.assert_called_once()
        mock_success.assert_not_called()
        mock_error.assert_not_called()

    def test_detached_mode_ignores_rc_and_elapsed_reports_success(self):
        state = _play_state(no_detach=False)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=1, elapsed=0.0)),
            patch("alt_ani_cli.ui.progress.success") as mock_success,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            handle_run_action(state)
        mock_success.assert_called_once()
        mock_error.assert_not_called()
        mock_warn.assert_not_called()

    @pytest.mark.parametrize("no_detach", [True, False], ids=["attached", "detached"])
    @pytest.mark.parametrize(
        ("flags", "hinted"),
        [({}, False), ({"mpv_log": True}, True), ({"vlc": True}, False), ({"vlc": True, "mpv_log": True}, False)],
        ids=["mpv", "mpv-log", "vlc", "vlc-mpv-log"],
    )
    def test_log_path_hint_only_for_mpv_with_the_flag(self, no_detach, flags, hinted):
        state = _play_state(no_detach=no_detach, **flags)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.success"),
            patch("alt_ani_cli.ui.progress.info") as mock_info,
        ):
            handle_run_action(state)
        expected = [_PROG["mpv_log_hint"].format(path=state.paths.mpv_log)] if hinted else []
        assert [call.args[0] for call in mock_info.call_args_list] == expected

    @pytest.mark.parametrize(("vlc", "kind"), [(False, "mpv"), (True, "vlc")])
    def test_player_gets_the_chosen_variant_and_title(self, vlc, kind):
        state = _play_state(no_detach=True, vlc=vlc)
        with (
            patch("alt_ani_cli.flow.handlers.player_runner.play", return_value=PlayResult(rc=0, elapsed=5.0)) as mock_play,
            patch("alt_ani_cli.flow.handlers.playback.report_playback") as mock_report,
        ):
            handle_run_action(state)
        mock_play.assert_called_once_with(STREAM.default, kind=kind, title="Fate — Odcinek 1", no_detach=True, mpv_log=False)
        mock_report.assert_called_once_with(PlayResult(rc=0, elapsed=5.0), state.options, "Fate — Odcinek 1")

    @pytest.mark.parametrize(("vlc", "warned"), [(True, True), (False, False)])
    def test_vlc_is_warned_about_dropped_headers_before_launch(self, vlc, warned):
        state = _play_state(no_detach=True, vlc=vlc)
        state.resolved = resolved_for(PLAYER, make_stream(headers={"Origin": "https://o.example"}), EMBED)
        order: list[str] = []
        with (
            patch("alt_ani_cli.ui.progress.warn", side_effect=lambda msg: order.append(f"warn:{msg}")),
            patch(
                "alt_ani_cli.flow.handlers.player_runner.play",
                side_effect=lambda *a, **kw: order.append("play") or PlayResult(rc=0, elapsed=5.0),
            ),
            patch("alt_ani_cli.flow.handlers.playback.report_playback"),
        ):
            handle_run_action(state)
        assert order[-1] == "play"
        assert any("Origin" in entry for entry in order[:-1]) is warned

    @pytest.mark.parametrize(
        ("quality", "url"),
        [(None, "https://cdn.example.com/1080.m3u8"), ("480p", "https://cdn.example.com/480.m3u8")],
    )
    def test_quality_choice_selects_the_variant(self, quality, url):
        state = _play_state()
        state.resolved = resolved_for(PLAYER, _QUALITY_STREAM)
        state.quality = quality
        with (
            patch("alt_ani_cli.flow.handlers.player_runner.play", return_value=PlayResult(rc=0, elapsed=0.0)) as mock_play,
            patch("alt_ani_cli.flow.handlers.playback.report_playback"),
        ):
            handle_run_action(state)
        assert mock_play.call_args.args[0].url == url


@pytest.mark.unit
class TestHandleRunActionMpvLog:
    @pytest.fixture
    def shown(self, monkeypatch, player_processes):
        seen: list[str] = []
        for level in ("info", "success", "warn", "error"):
            monkeypatch.setattr(f"alt_ani_cli.ui.progress.{level}", lambda msg, _level=level: seen.append(f"{_level}:{msg}"))
        player_processes.on_start = lambda: seen.append("start")
        return seen

    @pytest.fixture
    def session_log(self, cli_paths):
        path = diagnostics.configure(cli_paths.diagnostics_dir)
        return lambda: [
            dict(token.split("=", 1) for token in shlex.split(line) if "=" in token)
            for line in path.read_text(encoding="utf-8").splitlines()
            if "event=playback_result" in line
        ]

    @pytest.mark.parametrize(
        ("no_detach", "rc", "seconds", "outcome", "elapsed", "watched"),
        [
            (False, 0, 0.0, "success", "0.000", True),
            (True, 0, 5.0, "success", "5.000", True),
            (True, 0, 0.5, "warn", "0.500", False),
            (True, 2, 5.0, "error", "5.000", False),
        ],
        ids=["detached", "attached", "fast-exit", "failure"],
    )
    @pytest.mark.parametrize("flags", [{}, {"mpv_log": True}], ids=["default", "mpv-log"])
    def test_log_is_announced_and_recorded_only_on_request(
        self, player_processes, shown, session_log, cli_paths, flags, no_detach, rc, seconds, outcome, elapsed, watched
    ):
        player_processes.rc, player_processes.seconds = rc, seconds
        state = _play_state(no_detach=no_detach, **flags)
        assert handle_run_action(state) is Screen.EPISODE_DISPATCH

        [command] = player_processes.commands
        log_args = [arg for arg in command if arg.startswith(("--log-file", "--msg-level"))]
        fields = {"event": "playback_result", "kind": "mpv", "rc": str(rc), "elapsed": elapsed, "confirmed": str(watched)}
        if flags:
            assert log_args == [f"--log-file={cli_paths.mpv_log}"]
            assert shown[:2] == [f"warn:{_PROG['mpv_log_warning']}", "start"]
            assert shown[2].startswith(f"{outcome}:")
            assert shown[3:] == [f"info:{_PROG['mpv_log_hint'].format(path=cli_paths.mpv_log)}"]
            assert session_log() == [fields | {"mpv_log": str(cli_paths.mpv_log)}]
        else:
            assert log_args == []
            assert shown[0] == "start"
            assert [entry.split(":")[0] for entry in shown[1:]] == [outcome]
            assert session_log() == [fields]
        assert state.engine.history.watch_calls == ([(SERIES_REF, EP1.number)] if watched else [])
        assert (EP1.number in state.completed_eps) is watched

    def test_vlc_ignores_the_flag(self, player_processes, shown, session_log, no_mpv_log_access):
        handle_run_action(_play_state(vlc=True, mpv_log=True))
        assert player_processes.commands[0][0] == "vlc"
        assert not any("log" in arg for arg in player_processes.commands[0])
        assert [entry.split(":")[0] for entry in shown] == ["start", "success"]
        assert "mpv_log" not in session_log()[0]

    @pytest.mark.parametrize("action", ["debug", "download"])
    def test_other_actions_ignore_the_flag(self, player_processes, shown, session_log, no_mpv_log_access, action):
        with patch("alt_ani_cli.flow.handlers.playback.print_debug"), patch(_DOWNLOAD_RUN):
            handle_run_action(_play_state(episode_action=action, mpv_log=True))
        assert (player_processes.commands, shown, session_log()) == ([], [], [])


@pytest.mark.unit
class TestHandleRunActionHistoryTracking:
    """History/completed_eps must only record playback actually confirmed as watched."""

    def _watched(self, state):
        return [(entry.series, entry.last_ep) for entry in state.engine.history.watch_entries()]

    def test_confirmed_playback_updates_history_and_completed_eps(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.success"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            handle_run_action(state)
        assert state.engine.history.watch_calls == [(SERIES_REF, EP1.number)]
        assert self._watched(state) == [(SERIES_REF, EP1.number)]
        assert EP1.number in state.completed_eps

    def test_unconfirmed_fast_exit_does_not_update_history(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=0.1)),
            patch("alt_ani_cli.ui.progress.warn"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            handle_run_action(state)
        assert state.engine.history.watch_calls == []
        assert state.completed_eps == set()

    def test_failed_playback_does_not_update_history(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=1, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            handle_run_action(state)
        assert state.engine.history.watch_calls == []
        assert state.completed_eps == set()

    def test_detached_mode_updates_history_unconditionally(self):
        state = _play_state(no_detach=False)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=0.0)),
            patch("alt_ani_cli.ui.progress.success"),
        ):
            handle_run_action(state)
        assert state.engine.history.watch_calls == [(SERIES_REF, EP1.number)]
        assert EP1.number in state.completed_eps

    def test_history_follows_the_playback_verdict(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)),
            patch("alt_ani_cli.flow.handlers.playback.report_playback"),
            patch("alt_ani_cli.flow.handlers.playback.playback_confirmed", return_value=False) as mock_confirmed,
        ):
            handle_run_action(state)
        mock_confirmed.assert_called_once_with(PlayResult(rc=0, elapsed=5.0), True)
        assert state.engine.history.watch_calls == []

    def test_debug_action_does_not_update_history(self):
        # Showing stream diagnostics is not the same as watching the episode.
        state = _play_state(episode_action="debug")
        with (
            patch("alt_ani_cli.flow.handlers.playback.print_debug") as mock_debug,
            patch("alt_ani_cli.player.runner.play") as mock_play,
        ):
            assert handle_run_action(state) is Screen.EPISODE_DISPATCH
        mock_debug.assert_called_once_with(STREAM, STREAM.default, EMBED)
        mock_play.assert_not_called()
        assert state.engine.history.watch_calls == []
        assert state.completed_eps == set()

    def test_debug_flag_prints_without_playing(self):
        state = _play_state(episode_action=None, debug=True)
        with (
            patch("alt_ani_cli.flow.handlers.playback.print_debug") as mock_debug,
            patch("alt_ani_cli.player.runner.play") as mock_play,
        ):
            handle_run_action(state)
        mock_debug.assert_called_once()
        mock_play.assert_not_called()

    def test_download_action_does_not_update_history(self):
        state = _play_state(episode_action="download")
        with (
            patch(_DOWNLOAD_RUN) as mock_download,
            patch("alt_ani_cli.player.runner.play") as mock_play,
        ):
            handle_run_action(state)
        mock_download.assert_called_once()
        mock_play.assert_not_called()
        assert state.engine.history.watch_calls == []
        assert state.completed_eps == set()

    def test_ep_idx_advances_regardless_of_confirmation(self):
        state = _play_state(no_detach=True)
        with (
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=1, elapsed=5.0)),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            assert handle_run_action(state) is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1
        assert state.resolved is None


@pytest.mark.unit
class TestHandleRunActionInvalidStreamUrl:
    """The real runner and builders run; only the player lookup and the process launch are replaced."""

    @pytest.fixture
    def launched(self):
        with (
            patch("alt_ani_cli.player.mpv._find", return_value="mpv"),
            patch("alt_ani_cli.player.runner.subprocess.run", return_value=MagicMock(returncode=0)) as run,
            patch("alt_ani_cli.player.runner.subprocess.Popen") as popen,
        ):
            yield lambda: [call.args[0][1] for call in (*run.call_args_list, *popen.call_args_list)]

    @staticmethod
    def _state(stream, players=(PLAYER, PLAYER2), **fields):
        state = _play_state(**fields)
        state.players = list(players)
        state.targets = [EP1, EP2]
        state.resolved = resolved_for(PLAYER, stream, EMBED)
        return state

    @pytest.mark.parametrize("no_detach", [True, False], ids=["attached", "detached"])
    @pytest.mark.parametrize(
        ("players", "screen"),
        [((PLAYER, PLAYER2), Screen.PLAYER_PICK), ((PLAYER,), Screen.SOURCES_EXHAUSTED)],
        ids=["another-source-left", "last-source"],
    )
    def test_source_fails_without_counting_as_watched(self, launched, browser_open, players, screen, no_detach):
        state = self._state(make_stream("--script=/tmp/x.lua"), players, no_detach=no_detach)
        with (
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_cli.flow.handlers.playback.report_playback") as mock_report,
            patch("alt_ani_cli.flow.handlers.playback.playback_confirmed") as mock_confirmed,
            patch(_DOWNLOAD_RUN) as mock_download,
        ):
            assert handle_run_action(state) is screen
        mock_error.assert_called_once_with(EXCEPTIONS_PL["player"]["invalid_stream_url"])
        assert launched() == []
        for unused in (mock_report, mock_confirmed, mock_download, browser_open):
            unused.assert_not_called()
        assert (state.resolved, state.ep_idx) == (None, 0)
        assert (state.failed_ids, state.expired_ids, state.completed_eps) == ({PLAYER.online_id}, set(), set())
        assert state.session.resolve_calls == []
        assert state.engine.history.watch_calls == []

    @pytest.mark.parametrize(
        ("quality", "screen", "started"),
        [
            ("480p", Screen.PLAYER_PICK, []),
            ("1080p", Screen.EPISODE_DISPATCH, ["https://cdn.example.com/1080.mp4"]),
        ],
    )
    def test_only_the_chosen_variant_is_checked(self, launched, quality, screen, started):
        good = "https://cdn.example.com/1080.mp4"
        state = self._state(make_stream(good, qualities={"480p": "/480.mp4", "1080p": good}))
        state.quality = quality
        assert handle_run_action(state) is screen
        assert launched() == started

    def test_invalid_default_does_not_block_a_valid_choice(self, launched):
        state = self._state(
            make_stream("/1080.mp4", qualities={"480p": "https://cdn.example.com/480.mp4", "1080p": "/1080.mp4"})
        )
        state.quality = "480p"
        assert handle_run_action(state) is Screen.EPISODE_DISPATCH
        assert launched() == ["https://cdn.example.com/480.mp4"]

    @pytest.mark.parametrize(
        ("qualities", "option", "kept"),
        [
            ({"1080p": "/1080.mp4", "480p": "/480.mp4"}, None, None),
            ({"1080p": "/1080.mp4", "480p": "/480.mp4"}, "1080p", "1080p"),
            ({"1080p": "/1080.mp4"}, None, "1080p"),
        ],
        ids=["menu-choice", "quality-option", "no-other-quality"],
    )
    def test_refusal_forgets_only_a_menu_choice_with_alternatives(self, launched, qualities, option, kept):
        state = self._state(make_stream("/1080.mp4", qualities=qualities), quality=option)
        state.quality = "1080p"
        assert handle_run_action(state) is Screen.PLAYER_PICK
        assert state.quality == kept

    def test_missing_player_program_is_not_a_source_failure(self):
        state = self._state(STREAM)
        with (
            patch("alt_ani_cli.player.mpv._find", side_effect=PlayerNotFoundError("missing")),
            pytest.raises(PlayerNotFoundError),
        ):
            handle_run_action(state)
        assert state.failed_ids == set()


@pytest.mark.unit
class TestHandleRunActionDownloadFailure:
    def test_success_advances_episode_without_history(self):
        state = download_state()
        with (
            patch(_DOWNLOAD_RUN) as mock_download,
            patch("alt_ani_core.diagnostics.download_result") as mock_diag,
        ):
            result = handle_run_action(state)
        mock_download.assert_called_once()
        assert state.engine.history.watch_calls == []
        mock_diag.assert_called_once_with("filemoon.sx", ok=True, exc=None)
        assert result is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1
        assert state.failed_ids == set()
        assert state.expired_ids == set()

    def test_download_gets_variant_destination_and_event_sink(self):
        state = download_state(resolved=resolved_for(PLAYER, _QUALITY_STREAM), quality="480p")
        fake = FakeDownloads()
        run_download(state, fake)
        assert fake.calls == [
            {
                "variant": _QUALITY_STREAM.select("480p"),
                "ep": EP1,
                "ref": SERIES_REF,
                "dest_dir": state.paths.downloads_dir,
                "events": state.engine.events,
            }
        ]

    def test_failure_with_other_players_returns_to_player_pick(self):
        state = download_state()
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error") as mock_error,
        ):
            result = handle_run_action(state)
        assert result is Screen.PLAYER_PICK
        assert state.ep_idx == 0
        assert state.failed_ids == {PLAYER.online_id}
        assert state.expired_ids == {PLAYER.online_id}
        assert state.resolved is None
        assert state.completed_eps == set()
        assert state.episode_action == "download"
        assert state.engine.history.watch_calls == []
        mock_error.assert_called_once_with(_PROG["download_failed"].format(player=repr(PLAYER.player)))

    def test_failure_logs_redacted_diagnostics(self):
        state = download_state()
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_core.diagnostics.download_result") as mock_diag,
        ):
            handle_run_action(state)
        mock_diag.assert_called_once_with("filemoon.sx", ok=False, exc="DownloadFailedError")

    def test_failure_on_last_remaining_player_skips_episode(self):
        state = download_state(failed_ids={PLAYER.online_id}, chosen_player=PLAYER2)
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            result = handle_run_action(state)
        assert result is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1
        assert state.completed_eps == set()
        assert state.engine.history.watch_calls == []
        assert mock_warn.call_args.args[0] == _PROG["no_player_worked"].format(number=EP1.number)

    def test_failure_with_single_player_skips_episode(self):
        state = download_state(players=(PLAYER,))
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.warn"),
        ):
            result = handle_run_action(state)
        assert result is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1

    def test_args_download_failure_also_returns_to_player_pick(self):
        state = download_state(episode_action=None, options=CliOptions(download=True))
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
        ):
            result = handle_run_action(state)
        assert result is Screen.PLAYER_PICK
        assert state.ep_idx == 0


@pytest.mark.unit
@pytest.mark.loopback
class TestRealDownloadLeaksNothing:
    @pytest.mark.parametrize("failures", [{}, {2: 503}, {1: 403}], ids=["first-try", "after-a-retry", "final-error"])
    def test_terminal_and_log(self, failures, make_engine, capfd, leaked_markers, cli_paths):
        body = random_body(300_000)
        server = ServerState(resources={MARKED_PATH: Resource(body)}, get_failures=failures)
        diagnostics.configure(cli_paths.diagnostics_dir)
        with serve(server) as url:
            resolved = resolved_for(PLAYER, Stream(variants=(marked_variant(url),)))
            state = download_state(resolved=resolved, engine=make_engine(events=ConsoleEvents()))
            result = handle_run_action(state)
        out, err = capfd.readouterr()
        (log_file,) = cli_paths.diagnostics_dir.glob("session_*.log")
        log = log_file.read_text(encoding="utf-8")
        saved = cli_paths.downloads_dir / "Fate - ep1.mp4"
        assert leaked_markers(out, err, log) == []
        assert "event=download_result" in log
        if 1 in failures:
            assert result is Screen.PLAYER_PICK and state.expired_ids == {PLAYER.online_id}
            assert "[error] HTTP 403" in out
            assert not saved.exists() and state.downloaded_eps == set()
        else:
            assert result is Screen.EPISODE_DISPATCH and state.downloaded_eps == {1.0}
            assert saved.read_bytes() == body


@pytest.mark.unit
class TestDownloadRetryOnAnotherPlayer:
    """Episode → player A → download failure → PLAYER_PICK → player B → download success → next episode."""

    def _drive(self, state, start: Screen) -> list[Screen]:
        screens = [start]
        screen = start
        while not (screen is Screen.EPISODE_DISPATCH and state.ep_idx == 1):
            screen = HANDLERS[screen](state)
            screens.append(screen)
            assert len(screens) < 20, screens
        return screens

    def test_failed_download_retries_on_picked_player_without_asking_action(self):
        state = download_state(resolved=None)
        streams = {PLAYER.online_id: STREAM, PLAYER2.online_id: STREAM_B}
        state.session.resolve_script = lambda call: streams[call.chosen.online_id]
        fake = FakeDownloads(fail_urls={STREAM.default.url})

        with (
            patch(_DOWNLOAD_RUN, side_effect=fake),
            patch("alt_ani_cli.ui.menus.select_player_once", return_value=("pick", PLAYER2)) as mock_pick,
            patch("alt_ani_cli.ui.menus.select_action") as mock_action,
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.warn"),
        ):
            screens = self._drive(state, Screen.RESOLVE_STREAM)

        assert screens == [
            Screen.RESOLVE_STREAM,
            Screen.ACTION_PICK,
            Screen.RUN_ACTION,
            Screen.PLAYER_PICK,
            Screen.RESOLVE_STREAM,
            Screen.ACTION_PICK,
            Screen.RUN_ACTION,
            Screen.EPISODE_DISPATCH,
        ]
        assert [call["variant"].url for call in fake.calls] == [STREAM.default.url, STREAM_B.default.url]
        assert mock_pick.call_args.kwargs["failed"] == {PLAYER.online_id}
        mock_action.assert_not_called()
        assert state.engine.history.watch_calls == []
        assert state.engine.history.download_calls == [(SERIES_REF, EP1.number)]
        assert state.episode_action == "download"


@pytest.mark.unit
class TestRunActionDownloadHistory:
    def test_success_records_download_and_updates_state(self):
        state = download_state(downloaded_eps={5.0})
        with patch(_DOWNLOAD_RUN):
            handle_run_action(state)
        assert state.engine.history.download_calls == [(SERIES_REF, EP1.number)]
        assert state.engine.history.watch_calls == []
        assert state.downloaded_eps == {5.0, EP1.number}
        assert state.completed_eps == set()

    def test_failure_does_not_record_download(self):
        state = download_state()
        with (
            patch(_DOWNLOAD_RUN, side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
        ):
            handle_run_action(state)
        assert state.engine.history.download_calls == []
        assert state.downloaded_eps == set()

    def test_success_is_persisted_without_touching_watch_history(self):
        state = download_state()
        with patch(_DOWNLOAD_RUN):
            handle_run_action(state)
        history = state.engine.history
        assert [(e.series, e.episodes) for e in history.download_entries()] == [(SERIES_REF, frozenset({EP1.number}))]
        assert history.watch_entries() == []


@pytest.mark.unit
class TestRunActionExistingFile:
    def test_missing_file_downloads_without_prompt(self):
        state = batch_state([EP4, EP5])
        fake = FakeDownloads()
        result, prompt = run_download(state, fake)
        prompt.assert_not_called()
        assert fake.outcomes == [("downloaded", 4.0)]
        assert state.engine.history.download_calls == [(SERIES_REF, 4.0)]
        assert (result, state.ep_idx) == (Screen.EPISODE_DISPATCH, 1)

    def test_skip_keeps_file_and_records_download(self):
        state = batch_state([EP4, EP5])
        fake = FakeDownloads(existing={4.0})
        result, _ = run_download(state, fake, "skip")
        assert fake.outcomes == [("kept", 4.0)]
        assert state.engine.history.download_calls == [(SERIES_REF, 4.0)]
        assert state.downloaded_eps == {4.0}
        assert (result, state.ep_idx) == (Screen.EPISODE_DISPATCH, 1)
        assert state.overwrite_existing_batch is False

    def test_skip_reports_the_kept_path(self):
        state = batch_state([EP4])
        with (
            patch(_DOWNLOAD_RUN, side_effect=FakeDownloads(existing={4.0})),
            patch("alt_ani_cli.ui.menus.select_existing_download_action", return_value="skip"),
            patch("alt_ani_cli.ui.progress.info") as mock_info,
        ):
            handle_run_action(state)
        kept = FakeDownloads.path(state.paths.downloads_dir, EP4)
        mock_info.assert_called_once_with(CONTENT["download"]["kept_existing"].format(path=kept))

    def test_skip_does_not_report_download_result(self):
        state = batch_state([EP4])
        with patch("alt_ani_core.diagnostics.download_result") as mock_diag:
            run_download(state, FakeDownloads(existing={4.0}), "skip")
        mock_diag.assert_not_called()

    def test_overwrite_replaces_and_records_without_batch_policy(self):
        state = batch_state([EP4, EP5])
        fake = FakeDownloads(existing={4.0})
        result, _ = run_download(state, fake, "overwrite")
        assert fake.outcomes == [("replaced", 4.0)]
        assert state.engine.history.download_calls == [(SERIES_REF, 4.0)]
        assert state.downloaded_eps == {4.0}
        assert (result, state.ep_idx) == (Screen.EPISODE_DISPATCH, 1)
        assert state.overwrite_existing_batch is False

    def test_cancel_returns_to_episode_pick_without_history(self):
        state = batch_state([EP4, EP5, EP6])
        fake = FakeDownloads(existing={4.0})
        result, _ = run_download(state, fake, "cancel")
        assert result is BACK
        assert fake.outcomes == [("kept", 4.0)]
        assert state.engine.history.download_calls == []
        assert state.downloaded_eps == set()
        assert state.ep_idx == 0
        assert state.overwrite_existing_batch is False
        assert state.resolved is None

    def test_cancel_warns_that_the_batch_was_cancelled(self):
        state = batch_state([EP4, EP5])
        with (
            patch(_DOWNLOAD_RUN, side_effect=FakeDownloads(existing={4.0})),
            patch("alt_ani_cli.ui.menus.select_existing_download_action", return_value="cancel"),
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            handle_run_action(state)
        mock_warn.assert_called_once_with(CONTENT["download"]["batch_cancelled"])

    def test_overwrite_remaining_sets_batch_policy(self):
        state = batch_state([EP4, EP5])
        fake = FakeDownloads(existing={4.0})
        run_download(state, fake, "overwrite_remaining")
        assert fake.outcomes == [("replaced", 4.0)]
        assert state.overwrite_existing_batch is True

    def test_policy_skips_prompt_for_next_existing_episode(self):
        state = batch_state([EP4, EP5], ep_idx=1, overwrite_existing_batch=True)
        fake = FakeDownloads(existing={5.0})
        _, prompt = run_download(state, fake)
        prompt.assert_not_called()
        assert fake.outcomes == [("replaced", 5.0)]
        assert state.engine.history.download_calls == [(SERIES_REF, 5.0)]

    def test_policy_downloads_missing_episode_normally(self):
        state = batch_state([EP4, EP5], ep_idx=1, overwrite_existing_batch=True)
        fake = FakeDownloads()
        _, prompt = run_download(state, fake)
        prompt.assert_not_called()
        assert fake.outcomes == [("downloaded", 5.0)]

    def test_failed_overwrite_returns_to_player_pick_and_keeps_policy(self):
        state = batch_state([EP4, EP5], overwrite_existing_batch=True)
        fake = FakeDownloads(existing={4.0}, fail_urls={STREAM.default.url})
        result, _ = run_download(state, fake)
        assert result is Screen.PLAYER_PICK
        assert state.ep_idx == 0
        assert state.engine.history.download_calls == []
        assert state.downloaded_eps == set()
        assert state.overwrite_existing_batch is True

    @pytest.mark.parametrize(
        ("targets", "ep_idx", "has_remaining"),
        [([EP4], 0, False), ([EP4, EP5], 0, True), ([EP4, EP5], 1, False)],
    )
    def test_batch_option_offered_only_with_remaining_episodes(self, targets, ep_idx, has_remaining):
        state = batch_state(targets, ep_idx=ep_idx)
        ep = targets[ep_idx]
        _, prompt = run_download(state, FakeDownloads(existing={ep.number}), "skip")
        assert prompt.call_args.args == (str(FakeDownloads.path(state.paths.downloads_dir, ep)),)
        assert prompt.call_args.kwargs == {"has_remaining": has_remaining}

    def test_already_downloaded_episode_still_prompts(self):
        state = batch_state([EP4], downloaded_eps={4.0})
        _, prompt = run_download(state, FakeDownloads(existing={4.0}), "skip")
        prompt.assert_called_once()


@pytest.mark.unit
class TestOverwriteBatchScenario:
    def test_remaining_policy_survives_player_retry(self):
        """ep4 existing → overwrite remaining; ep5 missing; ep6 fails on player A, retried on B; ep7 auto."""
        state = batch_state([EP4, EP5, EP6, EP7])
        fake = FakeDownloads(existing={4.0, 6.0, 7.0})
        prompts: list[float] = []

        def answer(path, *, has_remaining):
            prompts.append(state.current_ep.number)
            return "overwrite_remaining"

        screens = []
        with (
            patch(_DOWNLOAD_RUN, side_effect=fake),
            patch("alt_ani_cli.ui.menus.select_existing_download_action", side_effect=answer),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            for _ in range(2):
                state.resolved = resolved_for(PLAYER, STREAM)
                screens.append(handle_run_action(state))
            fake.fail_urls = {STREAM.default.url}
            state.resolved = resolved_for(PLAYER, STREAM)
            screens.append(handle_run_action(state))
            state.chosen_player = PLAYER2
            state.resolved = resolved_for(PLAYER2, STREAM_B)
            screens.append(handle_run_action(state))
            fake.fail_urls = set()
            state.resolved = resolved_for(PLAYER2, STREAM)
            screens.append(handle_run_action(state))

        assert prompts == [4.0]
        assert fake.outcomes == [
            ("replaced", 4.0),
            ("downloaded", 5.0),
            ("failed", 6.0),
            ("replaced", 6.0),
            ("replaced", 7.0),
        ]
        assert screens == [Screen.EPISODE_DISPATCH, Screen.EPISODE_DISPATCH, Screen.PLAYER_PICK] + [Screen.EPISODE_DISPATCH] * 2
        assert [episode for _, episode in state.engine.history.download_calls] == [4.0, 5.0, 6.0, 7.0]

    def test_skip_in_batch_continues_with_next_episode(self):
        state = batch_state([EP4, EP5, EP6])
        fake = FakeDownloads(existing={4.0})
        with (
            patch(_DOWNLOAD_RUN, side_effect=fake),
            patch("alt_ani_cli.ui.menus.select_existing_download_action", return_value="skip"),
            patch("alt_ani_cli.ui.progress.info"),
        ):
            handle_run_action(state)
            state.resolved = resolved_for(PLAYER, STREAM)
            handle_run_action(state)
        assert fake.outcomes == [("kept", 4.0), ("downloaded", 5.0)]
        assert [episode for _, episode in state.engine.history.download_calls] == [4.0, 5.0]
        assert state.ep_idx == 2


@pytest.mark.unit
class TestOverwriteBatchPolicyReset:
    def test_new_episode_selection_resets_policy(self):
        state = make_state(ref=SERIES_REF, episodes=[EP4, EP5], overwrite_existing_batch=True)
        with patch("alt_ani_cli.ui.menus.select_episodes", return_value=[EP5]):
            HANDLERS[Screen.EPISODES_PICK](state)
        assert state.overwrite_existing_batch is False

    def test_cli_episode_range_batch_resets_policy(self):
        state = make_state(
            ref=SERIES_REF, episodes=[EP4, EP5], overwrite_existing_batch=True, options=CliOptions(episode="4-5")
        )
        HANDLERS[Screen.EPISODES_PICK](state)
        assert state.overwrite_existing_batch is False

    def test_new_series_resets_policy(self):
        state = make_state(ref=SERIES_REF, overwrite_existing_batch=True)
        state.engine.episodes.return_value = EpisodeListing(SERIES_REF, [EP1])
        HANDLERS[Screen.FETCH_EPISODES](state)
        assert state.overwrite_existing_batch is False

    def test_player_pick_after_failure_keeps_policy(self):
        state = batch_state([EP4, EP5], overwrite_existing_batch=True, failed_ids={PLAYER.online_id})
        with (
            patch("alt_ani_cli.ui.menus.select_player_once", return_value=("pick", PLAYER2)),
            patch("alt_ani_cli.ui.progress.warn"),
        ):
            HANDLERS[Screen.PLAYER_PICK](state)
        assert state.overwrite_existing_batch is True


@pytest.mark.unit
class TestSkipBackfillsDownloadHistory:
    def test_skip_on_file_unknown_to_history_marks_it_downloaded(self):
        state = batch_state([EP4])
        history = state.engine.history
        assert history.download_entries() == []
        run_download(state, FakeDownloads(existing={4.0}), "skip")
        assert [(e.series, e.episodes) for e in history.download_entries()] == [(SERIES_REF, frozenset({4.0}))]

    def test_skipped_episode_is_marked_on_next_download_resume(self):
        state = batch_state([EP4])
        run_download(state, FakeDownloads(existing={4.0}), "skip")
        resumed = make_state(engine=state.engine)
        with patch("alt_ani_cli.ui.menus.select_series_from_download_history", side_effect=lambda e: e[0]):
            HANDLERS[Screen.DOWNLOAD_RESUME_PICK](resumed)
        assert resumed.downloaded_eps == {4.0}


@pytest.mark.unit
class TestRunActionDownloadTargetError:
    def _run(self, state, exc=None):
        exc = exc or DownloadTargetError("C:/dl/Fate - ep4.mp4 locked")
        with (
            patch(_DOWNLOAD_RUN, side_effect=exc),
            patch("alt_ani_core.diagnostics.download_result") as mock_diag,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
        ):
            result = handle_run_action(state)
        return result, mock_diag, mock_error

    def test_local_file_error_does_not_fail_the_player(self):
        state = batch_state([EP4, EP5], overwrite_existing_batch=True)
        result, diag, error = self._run(state)
        assert result is Screen.PLAYER_PICK
        assert state.failed_ids == set()
        assert state.expired_ids == set()
        assert state.ep_idx == 0
        assert state.overwrite_existing_batch is True
        assert state.resolved is None
        assert state.engine.history.download_calls == []
        diag.assert_not_called()
        assert error.call_args.args[0] == "C:/dl/Fate - ep4.mp4 locked"

    def test_coded_error_is_shown_in_polish(self):
        state = batch_state([EP4])
        exc = DownloadTargetError("could not replace the file").coded("download.replace_failed", path="C:/dl/Fate - ep4.mp4")
        _, _, error = self._run(state, exc)
        error.assert_called_once_with(EXCEPTIONS_PL["download"]["replace_failed"].format(path="C:/dl/Fate - ep4.mp4"))

    def test_single_player_episode_is_not_skipped(self):
        state = batch_state([EP4, EP5], players=(PLAYER,))
        result, *_ = self._run(state)
        assert result is Screen.PLAYER_PICK
        assert state.ep_idx == 0
        assert state.failed_ids == set()

    def test_player_pick_offers_same_player_again(self):
        state = batch_state([EP4])
        self._run(state)
        with patch("alt_ani_cli.ui.menus.select_player_once", return_value=("pick", PLAYER)) as mock_pick:
            assert HANDLERS[Screen.PLAYER_PICK](state) is Screen.RESOLVE_STREAM
        assert mock_pick.call_args.kwargs["failed"] == set()
        assert state.chosen_player is PLAYER
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert [call.force_fresh for call in state.session.resolve_calls] == [False]

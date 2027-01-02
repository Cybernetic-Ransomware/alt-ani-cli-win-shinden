from dataclasses import replace
from unittest.mock import patch

import pytest

from alt_ani_cli.args import CliOptions
from alt_ani_cli.content import CONTENT, EXCEPTIONS_PL
from alt_ani_cli.flow import handlers
from alt_ani_cli.flow.handlers import HANDLERS, run_interactive
from alt_ani_cli.flow.state import BACK, FlowState, Screen
from alt_ani_cli.player.runner import PlayResult
from alt_ani_cli.ui import progress
from alt_ani_core import download
from alt_ani_core.errors import NoStreamError
from alt_ani_core.events import SourceAttemptFailed
from alt_ani_core.models import EpisodeListing
from alt_ani_core.rules.health import HostState
from alt_ani_core.testing import make_stream

from .support import (
    EMBED,
    EP1,
    EP2,
    PAGE_EP,
    PLAYER,
    PLAYER2,
    PLAYER3,
    SERIES_REF,
    STREAM,
    STREAM_B,
    FakeDownloads,
    episode_html,
    http,
    iframe,
    make_state,
    noop_spinner,
)

_EXTRACT = "alt_ani_core.services.episode_session.extract.resolve"
_SEARCH_URL = "https://shinden.pl/series"
_TOKEN = "TG9vcEVwaXNvZGVUb2tlbg=="
_LABELLED_STREAM = make_stream(STREAM.default.url, qualities={"720p": "https://cdn.example.com/720.m3u8"}, ext="m3u8")


@pytest.mark.unit
class TestInteractiveFlow:
    def test_esc_from_start_exits_silently(self, make_engine, cli_paths, transport):
        with patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start:
            run_interactive(CliOptions(), make_engine(), cli_paths)
        mock_start.assert_called_once_with(watch_count=0, download_count=0)
        assert transport.requests == []

    def test_quit_exits(self, make_engine, cli_paths):
        with patch("alt_ani_cli.ui.menus.select_start_mode", return_value="quit") as mock_start:
            run_interactive(CliOptions(), make_engine(), cli_paths)
        mock_start.assert_called_once()

    def test_esc_from_search_query_returns_to_start(self, make_engine, cli_paths):
        """flow: START_MODE→search→SEARCH_QUERY→ESC→START_MODE (called twice)."""
        starts = iter(["search", None])
        with (
            patch("alt_ani_cli.ui.menus.select_start_mode", side_effect=lambda **kw: next(starts)) as mock_start,
            patch("alt_ani_cli.ui.menus.prompt_search_query", return_value=None),
        ):
            run_interactive(CliOptions(), make_engine(), cli_paths)

        assert mock_start.call_count == 2

    def test_esc_from_series_pick_returns_to_search_query(self, make_engine, cli_paths, transport, shinden_html):
        """flow: START→search→SEARCH_QUERY(fate)→SERIES_PICK→ESC→SEARCH_QUERY(ESC)→START(ESC)→exit."""
        transport.route(lambda request: request.url == _SEARCH_URL, shinden_html("search_frieren.html"))
        starts = iter(["search", None])
        queries = iter(["fate", None])

        with (
            patch("alt_ani_cli.ui.menus.select_start_mode", side_effect=lambda **kw: next(starts)) as mock_start,
            patch("alt_ani_cli.ui.menus.prompt_search_query", side_effect=lambda: next(queries)) as mock_query,
            patch("alt_ani_cli.flow.handlers._prefetch_series_metadata", return_value={}),
            patch("alt_ani_cli.ui.menus.select_series_once", return_value=("back", None)) as mock_series,
        ):
            run_interactive(CliOptions(), make_engine(), cli_paths)

        assert mock_query.call_count == 2
        assert mock_start.call_count == 2
        assert mock_series.call_args.args[0]
        assert [request.params for request in transport.requests] == [{"search": "fate"}]

    @pytest.mark.parametrize(
        ("options", "message"),
        [
            (CliOptions(resume=True, download=True), "download_history_empty"),
            (CliOptions(resume=True), "history_empty"),
        ],
    )
    def test_resume_flag_with_empty_history_falls_back_to_the_menu_once(self, make_engine, cli_paths, options, message):
        """-c/-c -d with nothing to resume: one error, then the start menu (ESC exits) instead of an endless loop."""
        with (
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start,
            patch("alt_ani_cli.ui.progress.error") as mock_err,
        ):
            run_interactive(options, make_engine(), cli_paths)
        mock_err.assert_called_once_with(handlers._PROG[message])
        mock_start.assert_called_once()

    def test_esc_from_series_pick_of_a_query_flag_shows_the_menu(self, make_engine, cli_paths, transport, shinden_html):
        transport.route(lambda request: request.url == _SEARCH_URL, shinden_html("search_frieren.html"))
        with (
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start,
            patch("alt_ani_cli.flow.handlers._prefetch_series_metadata", return_value={}),
            patch("alt_ani_cli.ui.menus.select_series_once", return_value=("back", None)) as mock_series,
        ):
            run_interactive(CliOptions(query=["frieren"]), make_engine(), cli_paths)
        mock_series.assert_called_once()
        mock_start.assert_called_once()
        assert len(transport.requests) == 1

    def test_quality_option_seeds_the_cached_quality(self, make_engine, cli_paths):
        captured = {}

        def capture(**kwargs):
            captured["state"] = FlowState(**kwargs)
            return captured["state"]

        engine = make_engine()
        options = CliOptions(quality="720p")
        with (
            patch("alt_ani_cli.flow.handlers.FlowState", side_effect=capture),
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None),
        ):
            run_interactive(options, engine, cli_paths)
        state = captured["state"]
        assert (state.options, state.engine, state.paths, state.quality) == (options, engine, cli_paths, "720p")

    def test_completed_eps_preserved_after_back(self, make_engine, shinden):
        """After ESC from PLAYER_PICK on ep2, completed_eps has ep1 and ep_idx stays at 1."""
        engine = make_engine(xhr_backend="api4")
        for ep in (EP1, EP2):
            shinden.episode(ep, episode_html([PLAYER, PLAYER2]))
        shinden.player(PLAYER)
        state = make_state(
            engine=engine, ref=SERIES_REF, episodes=[EP1, EP2], targets=[EP1, EP2], ep_idx=0, completed_eps=set(), session=None
        )
        player_calls: list[int] = []

        def _fake_player(players, prompt="", failed=None, sources=None):
            player_calls.append(1)
            return ("pick", players[0]) if len(player_calls) == 1 else ("back", None)

        with (
            patch(_EXTRACT, return_value=STREAM),
            patch("alt_ani_cli.ui.menus.select_player_once", side_effect=_fake_player),
            patch("alt_ani_cli.ui.menus.select_action", return_value="play"),
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)) as mock_play,
        ):
            screen = Screen.EPISODE_DISPATCH
            for _ in range(30):
                result = HANDLERS[screen](state)
                if result is BACK:
                    break
                screen = result
            else:
                pytest.fail("Handler loop did not go back to EPISODES_PICK")

        mock_play.assert_called_once()
        assert 1.0 in state.completed_eps
        assert state.ep_idx == 1
        assert [(e.series, e.last_ep) for e in engine.history.watch_entries()] == [(SERIES_REF, 1.0)]
        assert shinden.page_gets(EP1) == 1 and shinden.page_gets(EP2) == 1

    def test_search_to_playback_end_to_end(self, make_engine, cli_paths, transport, shinden_html, token_page):
        """query → series → episodes → player → resolve → play → exit, on fixture pages with nothing but UI mocked."""
        transport.route(lambda request: "/episode/" in request.url, token_page(_TOKEN))
        transport.route(lambda request: request.url == _SEARCH_URL, shinden_html("search_frieren.html"))
        transport.route(lambda request: "/xhr/" in request.url and "/player_load" in request.url, "0")
        transport.route(lambda request: "/xhr/" in request.url and "/player_show" in request.url, iframe(EMBED.url))
        transport.route(
            lambda request: request.url.endswith("/episodes") and request.profile == "shinden",
            shinden_html("episodes_frieren.html"),
        )
        transport.route(
            lambda request: "/episode/" not in request.url and request.params is None and "/xhr/" not in request.url,
            shinden_html("series_frieren.html"),
        )
        engine = make_engine(xhr_backend="new")
        picked: dict = {}

        def pick_series(hits, metadata=None, **_kw):
            picked["hit"] = hits[0]
            picked["metadata"] = metadata
            return ("pick", hits[0])

        def pick_episode(episodes, **_kw):
            picked["episode"] = episodes[0]
            return [episodes[0]]

        def pick_player(players, **kw):
            picked["player"] = players[0]
            return ("pick", players[0])

        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
            patch("alt_ani_cli.ui.menus.select_start_mode") as mock_start,
            patch("alt_ani_cli.ui.menus.select_series_once", side_effect=pick_series),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=pick_episode),
            patch("alt_ani_cli.ui.menus.select_player_once", side_effect=pick_player),
            patch("alt_ani_cli.ui.menus.select_action", return_value="play"),
            patch(_EXTRACT, return_value=STREAM) as mock_extract,
            patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=0.0)) as mock_play,
        ):
            run_interactive(CliOptions(query=("frieren",)), engine, cli_paths)

        mock_start.assert_not_called()
        mock_warn.assert_not_called()
        assert picked["metadata"][picked["hit"].id].air_date_sort is not None
        assert mock_extract.call_args.args[:2] == (EMBED.url, "https://shinden.pl/")
        assert mock_play.call_args.args[0] == STREAM.default
        assert mock_play.call_args.kwargs["title"].endswith(f"Odcinek {picked['episode'].number:g}")
        [entry] = engine.history.watch_entries()
        assert (entry.series.id, entry.last_ep) == (picked["hit"].id, picked["episode"].number)
        xhr_urls = [url for url in transport.urls if "/xhr/" in url]
        assert len(xhr_urls) == 2
        assert all(f"/xhr/{picked['player'].online_id}/" in url for url in xhr_urls)


@pytest.mark.unit
class TestMpvLogInTheLoop:
    @pytest.mark.parametrize("mpv_log", [False, True], ids=["default", "mpv-log"])
    @pytest.mark.parametrize("resume", [False, True], ids=["url", "resume"])
    def test_every_episode_follows_the_flag(self, make_engine, cli_paths, shinden, player_processes, mpv_log, resume):
        for ep in (EP1, EP2):
            shinden.episode(ep, episode_html([PLAYER]))
        shinden.player(PLAYER)
        engine = make_engine(xhr_backend="api4")
        engine.history.record_watch(SERIES_REF, 0.5)
        source = {"resume": True} if resume else {"url": "https://shinden.pl/series/1-fate"}
        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [EP1, EP2])),
            patch("alt_ani_cli.ui.menus.select_series_from_history", return_value=(SERIES_REF, 0.5)),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[[EP1, EP2], None, None, None]),
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None),
            patch("alt_ani_cli.ui.menus.select_action", return_value="play"),
            patch(_EXTRACT, return_value=STREAM),
        ):
            run_interactive(CliOptions(mpv_log=mpv_log, **source), engine, cli_paths)

        logs = [[arg for arg in cmd if arg.startswith(("--log-file", "--msg-level"))] for cmd in player_processes.commands]
        assert logs == [[f"--log-file={cli_paths.mpv_log}"] if mpv_log else []] * 2
        warnings = [call.args[0] for call in mock_warn.call_args_list]
        assert warnings == [CONTENT["progress"]["mpv_log_warning"]] * (2 if mpv_log else 0)


class _AskedAgain(Exception):
    pass


@pytest.mark.unit
class TestBackAfterAccessBlocked:
    @pytest.mark.parametrize(
        ("refusals", "choice", "flags"),
        [
            (1, None, {}),
            (3, None, {}),
            (3, "episodes", {}),
            (3, "browser", {}),
            (3, None, {"show_sources": True}),
            (3, None, {"episode": "8"}),
        ],
        ids=["one", "three", "menu-back", "browser", "show-sources", "episode-flag"],
    )
    def test_one_esc_leaves_the_episode_list(self, make_engine, cli_paths, shinden, browser_open, refusals, choice, flags):
        # a single player is picked automatically, so --show-sources needs two to probe them
        players = [PLAYER, PLAYER2] if "show_sources" in flags else [PLAYER]
        for ep in (PAGE_EP, EP2):
            shinden.episode(ep, episode_html(players))
        for player in players:
            shinden.player(player, load=http(403, '{"error": {"code": "turnstile"}}'))
        engine = make_engine(xhr_backend="api4")
        picks = [[PAGE_EP, EP2]] * (refusals - ("episode" in flags))
        max_escs = 6

        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [EP2, PAGE_EP])),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[*picks, *[None] * max_escs, _AskedAgain()]) as mock_list,
            patch("alt_ani_cli.ui.menus.select_access_blocked_action", side_effect=[choice] * refusals) as mock_menu,
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start,
        ):
            run_interactive(CliOptions(url="https://shinden.pl/series/1-fate", **flags), engine, cli_paths)

        assert mock_list.call_count - len(picks) == 1, "Esc presses needed to leave the episode list"
        mock_start.assert_called_once()
        assert mock_menu.call_count == mock_error.call_count == refusals
        assert [url.split("?")[0].rsplit("/", 1)[-1] for url in shinden.transport.urls] == ["8", "player_load"] * refusals
        assert [call.args for call in browser_open.call_args_list] == [(PAGE_EP.url,)] * (
            refusals if choice == "browser" else 0
        )
        assert engine.history.watch_entries() == engine.history.download_entries() == []
        assert engine.health.state("filemoon.sx") is HostState.UNKNOWN


_ONE_ATTEMPT = ["player_load", "player_show"]


@pytest.mark.unit
class TestSourcesExhaustedInTheLoop:
    @pytest.fixture
    def run(self, monkeypatch, make_engine, cli_paths, shinden):
        monkeypatch.setattr("alt_ani_cli.ui.menus._USE_INQUIRER", False)
        for ep in (PAGE_EP, EP2):
            shinden.episode(ep, episode_html([PLAYER]))
        shinden.player(PLAYER)
        engine = make_engine(xhr_backend="api4")

        def _run(picks, answers, extracted, **flags):
            with (
                patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
                patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [EP2, PAGE_EP])),
                patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[*picks, None, _AskedAgain()]),
                patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start,
                patch("alt_ani_cli.ui.menus.select_action", return_value="play"),
                patch("builtins.input", side_effect=[*answers, _AskedAgain()]) as mock_input,
                patch(_EXTRACT, side_effect=extracted),
                patch("alt_ani_cli.player.runner.play", return_value=PlayResult(rc=0, elapsed=5.0)),
            ):
                run_interactive(CliOptions(url="https://shinden.pl/series/1-fate", **flags), engine, cli_paths)
            assert mock_input.call_count == len(answers)
            return engine, mock_start

        return _run

    @staticmethod
    def _requests(shinden):
        return [url.split("?")[0].rsplit("/", 1)[-1] for url in shinden.transport.urls]

    @pytest.mark.parametrize(
        ("answers", "flags", "opened"),
        [
            ([""], {}, [True]),
            (["1", ""], {}, [True]),
            (["2"], {}, [True]),
            (["2"], {}, [False]),
            (["2"], {}, [OSError("no desktop")]),
            ([""], {"episode": "8"}, [True]),
            (["2", "1"], {"episode": "8"}, [True]),
        ],
        ids=["enter", "twice", "browser", "browser-fails", "browser-raises", "episode-flag", "episode-flag-twice"],
    )
    def test_one_esc_leaves_the_episode_list(self, run, shinden, sink, browser_open, answers, flags, opened):
        browser_open.side_effect = opened
        picks = [[PAGE_EP, EP2]] * (len(answers) - ("episode" in flags))
        engine, mock_start = run(picks, answers, [NoStreamError("dead")] * len(answers), **flags)
        mock_start.assert_called_once()
        assert self._requests(shinden) == ["8", *_ONE_ATTEMPT] * len(answers)
        assert [call.args for call in browser_open.call_args_list] == [(PAGE_EP.url,)] * answers.count("2")
        assert engine.history.watch_entries() == engine.history.download_entries() == []
        assert len(sink.of(SourceAttemptFailed)) == len(answers)

    def test_skip_moves_to_the_next_target_only(self, run, shinden, browser_open):
        engine, mock_start = run([[PAGE_EP, EP2]], ["3"], [NoStreamError("dead"), STREAM])
        mock_start.assert_not_called()
        assert self._requests(shinden) == ["8", *_ONE_ATTEMPT, "2", *_ONE_ATTEMPT]
        assert [e.last_ep for e in engine.history.watch_entries()] == [EP2.number]
        browser_open.assert_not_called()

    def test_failure_of_the_last_target_keeps_the_earlier_success(self, run, capsys):
        engine, _ = run([[EP2, PAGE_EP]], [""], [STREAM, NoStreamError("dead")])
        assert [e.last_ep for e in engine.history.watch_entries()] == [EP2.number]
        output = capsys.readouterr().out
        assert "Otwórz odcinek w przeglądarce" in output
        assert "Pomiń odcinek" not in output


@pytest.mark.unit
class TestBackToTheEpisodeList:
    @pytest.mark.parametrize(
        ("route", "returns", "flags"),
        [
            ("player", 1, {}),
            ("player", 2, {}),
            ("player", 2, {"episode": "8"}),
            ("filter-no", 2, {"lang": "xx"}),
            ("filter-esc", 1, {"lang": "xx"}),
            ("cancel", 2, {"download": True}),
        ],
        ids=["player", "player-twice", "player-episode-flag", "filter-declined-twice", "filter-esc", "cancel-twice"],
    )
    def test_one_esc_leaves_the_episode_list(self, make_engine, cli_paths, shinden, route, returns, flags):
        shinden.episode(PAGE_EP, episode_html([PLAYER] if route == "cancel" else [PLAYER, PLAYER2]))
        shinden.player(PLAYER)
        engine = make_engine(xhr_backend="api4")
        picks = [[PAGE_EP, EP2]] * (returns - ("episode" in flags))
        downloads = FakeDownloads(existing={PAGE_EP.number})

        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [EP2, PAGE_EP])),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[*picks, *[None] * 4, _AskedAgain()]) as mock_list,
            patch("alt_ani_cli.ui.menus.select_player_once", return_value=("back", None)) as mock_player,
            patch("alt_ani_cli.ui.menus.confirm", return_value=False if route == "filter-no" else None) as mock_confirm,
            patch("alt_ani_cli.ui.menus.select_existing_download_action", return_value="cancel") as mock_existing,
            patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None) as mock_start,
            patch("alt_ani_cli.flow.handlers.download.run", side_effect=downloads),
            patch(_EXTRACT, return_value=STREAM),
        ):
            run_interactive(CliOptions(url="https://shinden.pl/series/1-fate", **flags), engine, cli_paths)

        assert mock_list.call_count - len(picks) == 1, "Esc presses needed to leave the episode list"
        mock_start.assert_called_once()
        shown = {"player": mock_player, "filter": mock_confirm, "cancel": mock_existing}
        assert {name: mock.call_count for name, mock in shown.items() if mock.called} == {route.split("-")[0]: returns}
        assert shinden.page_gets(PAGE_EP) == returns
        assert shinden.page_gets(EP2) == 0
        assert engine.history.watch_entries() == engine.history.download_entries() == []


@pytest.mark.unit
class TestSourceRetryInTheLoop:
    @pytest.fixture
    def run(self, make_engine, cli_paths, shinden):
        def _run(picks, extracted, embeds):
            shinden.episode(PAGE_EP, episode_html([PLAYER, PLAYER2, PLAYER3][: len({p.online_id for p in picks})]))
            for player in (PLAYER, PLAYER2, PLAYER3):
                shinden.player(player)
            engine = make_engine(xhr_backend="api4")
            answers = iter([*(("pick", player) for player in picks), ("back", None)])
            marked: list[set[str]] = []

            def pick_player(_players, *, failed, **_kw):
                marked.append(set(failed))
                return next(answers)

            with (
                patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
                patch("alt_ani_cli.ui.progress.warn") as mock_warn,
                patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [PAGE_EP])),
                patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[[PAGE_EP], None, _AskedAgain()]),
                patch("alt_ani_cli.ui.menus.select_player_once", side_effect=pick_player),
                patch("alt_ani_cli.ui.menus.select_quality", return_value=None),
                patch("alt_ani_cli.ui.menus.select_action", return_value=None),
                patch("alt_ani_cli.ui.menus.select_sources_exhausted_action", return_value=None) as mock_exhausted,
                patch("alt_ani_cli.ui.menus.select_start_mode", return_value=None),
                patch(_EXTRACT, side_effect=extracted) as mock_extract,
            ):
                run_interactive(CliOptions(url="https://shinden.pl/series/1-fate"), engine, cli_paths)

            assert mock_extract.call_count == len(extracted)
            assert shinden.xhr_ids("player_show") == [player.online_id for player in embeds]
            assert engine.history.watch_entries() == engine.history.download_entries() == []
            return marked, [call.args[0] for call in mock_warn.call_args_list], mock_exhausted

        return _run

    @staticmethod
    def _failed_warning(player):
        return CONTENT["progress"]["player_failed_short"].format(player=repr(player.player))

    @pytest.mark.parametrize("stream", [STREAM, _LABELLED_STREAM], ids=["esc-from-action", "esc-from-quality"])
    def test_successful_retry_clears_the_failure(self, run, stream):
        dead = NoStreamError("dead")
        marked, warnings, mock_exhausted = run([PLAYER, PLAYER, PLAYER2], [dead, stream, dead], embeds=[PLAYER, PLAYER2])
        assert marked == [set(), {PLAYER.online_id}, set(), {PLAYER2.online_id}]
        assert warnings == [self._failed_warning(PLAYER), self._failed_warning(PLAYER2)]
        mock_exhausted.assert_not_called()

    def test_failing_again_after_a_successful_retry_exhausts_the_sources(self, run):
        """The last pick extracts twice: once on the cached embed, once on the fresh one the session then fetches."""
        dead = NoStreamError("dead")
        marked, _, mock_exhausted = run(
            [PLAYER, PLAYER, PLAYER2, PLAYER], [dead, STREAM, dead, dead, dead], embeds=[PLAYER, PLAYER2, PLAYER]
        )
        assert marked == [set(), {PLAYER.online_id}, set(), {PLAYER2.online_id}]
        mock_exhausted.assert_called_once_with(offer_skip=False)

    def test_successful_retry_keeps_the_marks_of_other_sources(self, run):
        dead = NoStreamError("dead")
        marked, _, mock_exhausted = run(
            [PLAYER2, PLAYER, PLAYER, PLAYER3], [dead, dead, STREAM, dead], embeds=[PLAYER2, PLAYER, PLAYER3]
        )
        other = PLAYER2.online_id
        assert marked == [set(), {other}, {other, PLAYER.online_id}, {other}, {other, PLAYER3.online_id}]
        mock_exhausted.assert_not_called()


@pytest.mark.unit
class TestInvalidStreamUrlInTheLoop:
    def test_another_source_plays_after_a_refused_one(self, make_engine, cli_paths, shinden, browser_open):
        shinden.episode(PAGE_EP, episode_html([PLAYER, PLAYER2]))
        for player in (PLAYER, PLAYER2):
            shinden.player(player)
        engine = make_engine(xhr_backend="api4")
        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [PAGE_EP])),
            patch("alt_ani_cli.ui.menus.select_episodes", return_value=[PAGE_EP]),
            patch("alt_ani_cli.ui.menus.select_player_once", side_effect=[("pick", PLAYER), ("pick", PLAYER2)]) as mock_pick,
            patch("alt_ani_cli.ui.menus.select_action", return_value="play") as mock_action,
            patch(_EXTRACT, side_effect=[make_stream("--script=/tmp/x.lua"), STREAM]) as mock_extract,
            patch("alt_ani_cli.player.mpv._find", return_value="mpv"),
            patch("alt_ani_cli.player.runner.subprocess.Popen") as mock_popen,
        ):
            run_interactive(CliOptions(url="https://shinden.pl/series/1-fate"), engine, cli_paths)

        mock_error.assert_called_once_with(EXCEPTIONS_PL["player"]["invalid_stream_url"])
        assert mock_pick.call_count == mock_extract.call_count == 2
        mock_action.assert_called_once()
        mock_popen.assert_called_once()
        assert mock_popen.call_args.args[0][1] == STREAM.default.url
        browser_open.assert_not_called()
        assert [(e.series, e.last_ep) for e in engine.history.watch_entries()] == [(SERIES_REF, PAGE_EP.number)]

    def test_another_quality_of_the_only_source_can_be_picked(self, make_engine, cli_paths, shinden):
        shinden.episode(PAGE_EP, episode_html([PLAYER]))
        shinden.player(PLAYER)
        engine = make_engine(xhr_backend="api4")
        good = "https://cdn.example.com/480.mp4"
        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_cli.ui.progress.error") as mock_error,
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [PAGE_EP])),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=[[PAGE_EP], [PAGE_EP], _AskedAgain()]),
            patch("alt_ani_cli.ui.menus.select_sources_exhausted_action", return_value=None),
            patch("alt_ani_cli.ui.menus.select_quality", side_effect=["1080p", "480p"]) as mock_quality,
            patch("alt_ani_cli.ui.menus.select_action", return_value="play"),
            patch(_EXTRACT, return_value=make_stream("/1080.mp4", qualities={"1080p": "/1080.mp4", "480p": good})),
            patch("alt_ani_cli.player.mpv._find", return_value="mpv"),
            patch("alt_ani_cli.player.runner.subprocess.Popen") as mock_popen,
        ):
            run_interactive(CliOptions(url="https://shinden.pl/series/1-fate"), engine, cli_paths)

        assert mock_quality.call_count == 2
        mock_error.assert_called_once_with(EXCEPTIONS_PL["player"]["invalid_stream_url"])
        mock_popen.assert_called_once()
        assert mock_popen.call_args.args[0][1] == good
        assert [e.last_ep for e in engine.history.watch_entries()] == [PAGE_EP.number]


def _screen_of(prompt: str) -> str:
    return next(name for prefix, name in _PROMPTS if prompt.startswith(prefix))


_PROMPTS = (("Co chcesz zrobić?", "start"), ("Czego szukasz", "query"), ("Wybierz serię", "series"))


@pytest.mark.unit
class TestFallbackMenusInTheLoop:
    """The numbered fallback (no prompt_toolkit console) driven through the real screen loop."""

    @pytest.fixture(autouse=True)
    def _fallback(self, monkeypatch):
        monkeypatch.setattr("alt_ani_cli.ui.menus._USE_INQUIRER", False)

    @pytest.fixture
    def searchable(self, transport, shinden_html):
        transport.route(lambda request: request.url == _SEARCH_URL, shinden_html("search_frieren.html"))
        with patch("alt_ani_cli.flow.handlers._prefetch_series_metadata", return_value={}):
            yield transport

    def test_ctrl_c_on_the_start_menu_exits_like_esc(self, make_engine, cli_paths, transport):
        with patch("builtins.input", side_effect=[KeyboardInterrupt(), _AskedAgain()]) as mock_input:
            run_interactive(CliOptions(), make_engine(), cli_paths)
        assert mock_input.call_count == 1
        assert transport.requests == []

    def test_ctrl_c_on_the_series_list_goes_back_to_the_query(self, make_engine, cli_paths, searchable):
        answers = ["1", "frieren", KeyboardInterrupt(), "", "", _AskedAgain()]
        with patch("builtins.input", side_effect=answers) as mock_input:
            run_interactive(CliOptions(), make_engine(), cli_paths)
        screens = [_screen_of(call.args[0]) for call in mock_input.call_args_list]
        assert screens == ["start", "query", "series", "query", "start"]
        assert [request.params for request in searchable.requests] == [{"search": "frieren"}]

    def test_eof_on_the_series_list_ends_the_session_without_reprompting(self, make_engine, cli_paths, searchable):
        with (
            patch("builtins.input", side_effect=["1", "frieren", EOFError(), _AskedAgain()]) as mock_input,
            pytest.raises(EOFError),
        ):
            run_interactive(CliOptions(), make_engine(), cli_paths)
        assert [_screen_of(call.args[0]) for call in mock_input.call_args_list] == ["start", "query", "series"]
        assert len(searchable.requests) == 1


@pytest.mark.unit
class TestDownloadResumeBackToSearchRegression:
    def test_back_from_download_resume_to_search_clears_download_mode(self, make_engine, cli_paths):
        """START→resume_download→pick→EPISODES_PICK(ESC)→DOWNLOAD_RESUME_PICK(ESC)→START→search."""
        captured: dict = {}
        seen_at_search: dict = {}
        seen_at_episodes: dict = {}
        starts = iter(["resume_download", "search", None])
        download_picks = iter([(SERIES_REF, frozenset({1.0})), None])
        engine = make_engine()
        engine.history.record_download(SERIES_REF, 1.0)

        def _factory(**kw):
            captured["state"] = FlowState(**kw)
            return captured["state"]

        def _fake_episodes(episodes, **kw):
            s = captured["state"]
            seen_at_episodes.update(
                resume_mode=s.resume_mode, episode_action=s.episode_action, downloaded=kw["downloaded_numbers"]
            )
            return None

        def _fake_search_query():
            s = captured["state"]
            seen_at_search.update(
                resume_mode=s.resume_mode, episode_action=s.episode_action, downloaded_eps=set(s.downloaded_eps)
            )
            return None

        with (
            patch("alt_ani_cli.flow.handlers.FlowState", side_effect=_factory),
            patch("alt_ani_cli.ui.menus.select_start_mode", side_effect=lambda **kw: next(starts)) as mock_start,
            patch(
                "alt_ani_cli.ui.menus.select_series_from_download_history", side_effect=lambda e: next(download_picks)
            ) as mock_history,
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(SERIES_REF, [EP1, EP2])),
            patch("alt_ani_cli.ui.menus.select_episodes", side_effect=_fake_episodes),
            patch("alt_ani_cli.ui.menus.prompt_search_query", side_effect=_fake_search_query),
        ):
            run_interactive(CliOptions(), engine, cli_paths)

        assert mock_start.call_args_list[0].kwargs == {"watch_count": 0, "download_count": 1}
        assert mock_history.call_args.args[0] == [(SERIES_REF, frozenset({1.0}))]
        assert seen_at_episodes == {"resume_mode": "download", "episode_action": "download", "downloaded": {1.0}}
        assert seen_at_search == {"resume_mode": None, "episode_action": None, "downloaded_eps": set()}


@pytest.mark.unit
class TestHandlerTable:
    def test_every_screen_has_a_handler(self):
        assert set(HANDLERS) == set(Screen)

    def test_handler_errors_propagate_out_of_the_loop(self, make_engine, cli_paths):
        with (
            patch.dict(handlers.HANDLERS, {Screen.START_MODE: lambda state: 1 / 0}),
            pytest.raises(ZeroDivisionError),
        ):
            run_interactive(CliOptions(), make_engine(), cli_paths)


@pytest.mark.unit
class TestCredentialsInNames:
    """Messages show a cleaned copy; the menu, the downloader and history get the exact names."""

    @pytest.fixture
    def rich_output(self, monkeypatch, capsys):
        monkeypatch.setenv("COLUMNS", "1000")
        for name in ("_console", "_err_console"):
            monkeypatch.setattr(progress, name, None)
        return lambda: " ".join("".join(capsys.readouterr()).split())

    def _run(self, engine, cli_paths, shinden, *, action, downloads=None, play=None):
        ref = replace(SERIES_REF, title="Fate https://cdn.example/v.mp4?sig=UrlC5g")
        ep = replace(PAGE_EP, title="Ep Authorization: Bearer AuthC5g")
        marked = replace(PLAYER, player="Cookie: sid=CookieC5g")
        shinden.episode(ep, episode_html([marked, PLAYER2]))
        for player in (marked, PLAYER2):
            shinden.player(player)
        offered = []

        def pick_player(players, **_kw):
            offered.append([p.player for p in players])
            return "pick", players[len(offered) - 1]

        with (
            patch("alt_ani_cli.ui.progress.spinner", noop_spinner),
            patch("alt_ani_core.shinden.series.list_episodes", return_value=EpisodeListing(ref, [ep])),
            patch("alt_ani_cli.ui.menus.select_episodes", return_value=[ep]),
            patch("alt_ani_cli.ui.menus.select_player_once", side_effect=pick_player),
            patch("alt_ani_cli.ui.menus.select_action", return_value=action),
            patch("alt_ani_cli.flow.handlers.download.run", side_effect=downloads),
            patch("alt_ani_cli.flow.handlers.player_runner.play", return_value=play) as mock_play,
            patch(_EXTRACT, side_effect=[STREAM, STREAM_B]),
        ):
            run_interactive(CliOptions(url="https://shinden.pl/series/1-fate"), engine, cli_paths)
        return ref, offered, mock_play

    def test_failed_download_moves_to_another_source(self, make_engine, cli_paths, shinden, rich_output):
        engine = make_engine(xhr_backend="api4")
        downloads = FakeDownloads(fail_urls=[STREAM.default.url])

        ref, offered, _play = self._run(engine, cli_paths, shinden, action="download", downloads=downloads)

        shown = rich_output()
        assert "C5g" not in shown
        for message in (
            "Odcinek 8: Ep Authorization: <redacted>",
            "Pobieranie z playera 'Cookie: <redacted>' nie powiodło się.",
            "Player 'Cookie: <redacted>' nie zadziałał — wybierz inny:",
        ):
            assert message in shown
        assert offered == [["Cookie: sid=CookieC5g", PLAYER2.player]] * 2
        assert downloads.outcomes == [("failed", 8.0), ("downloaded", 8.0)]
        assert {call["ref"].title for call in downloads.calls} == {ref.title}
        assert [entry.series for entry in engine.history.download_entries()] == [ref]

    def test_kept_file_is_shown_without_its_name(self, make_engine, cli_paths, shinden, rich_output):
        engine = make_engine(xhr_backend="api4")
        cli_paths.downloads_dir.mkdir(parents=True, exist_ok=True)
        final = cli_paths.downloads_dir / "Fate httpscdnexamplevmp4sigUrlC5g - ep8.mp4"
        final.write_bytes(b"old")
        with (
            patch("yt_dlp.YoutubeDL") as mock_ydl,
            patch("alt_ani_cli.ui.menus._run_keyed_picker", return_value="skip") as mock_choice,
        ):
            ydl = mock_ydl.return_value.__enter__.return_value
            ydl.extract_info.return_value = {"ext": "mp4", "protocol": "m3u8_native"}
            ydl.prepare_filename.return_value = str(final)
            ref, _offered, _play = self._run(engine, cli_paths, shinden, action="download", downloads=download.run)

        shown = rich_output()
        assert "C5g" not in shown
        assert "Plik już istnieje" in shown and shown.count("<redacted> - ep8.mp4") == 2
        assert "Zapisano" not in shown
        mock_choice.assert_called_once()
        ydl.process_ie_result.assert_not_called()
        assert [path.read_bytes() for path in cli_paths.downloads_dir.iterdir()] == [b"old"] and final.exists()
        assert [entry.series for entry in engine.history.download_entries()] == [ref]

    def test_playback_report(self, make_engine, cli_paths, shinden, rich_output):
        engine = make_engine(xhr_backend="api4")

        ref, _offered, play = self._run(engine, cli_paths, shinden, action="play", play=PlayResult(0, 0.0))

        shown = rich_output()
        assert "C5g" not in shown and "Odtwarzam w mpv: Fate <redacted> — Odcinek 8" in shown
        assert play.call_args.kwargs["title"] == f"{ref.title} — Odcinek 8"

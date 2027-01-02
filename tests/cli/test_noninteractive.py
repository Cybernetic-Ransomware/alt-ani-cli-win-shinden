"""Unattended runs end to end: a real Engine on a fake shinden.pl, with only the extractor, player and downloader stubbed."""

import html
import io
import json
import logging
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import pytest
from offline.servers import MARKED_PATH, REDIRECT_PATH, Resource, ServerState, marked_variant, random_body, serve
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError

from alt_ani_cli.content import CONTENT, EXCEPTIONS_PL
from alt_ani_cli.noninteractive import run
from alt_ani_cli.player.runner import PlayResult
from alt_ani_cli.ui import progress
from alt_ani_core import diagnostics, download
from alt_ani_core.config import GUEST_AUTH, SHINDEN_API_BASE, SHINDEN_XHR_BASE, ExtractOptions
from alt_ani_core.errors import DownloadFailedError, FilterMismatchError, IncompleteEpisodeListError, NoStreamError
from alt_ani_core.events import ExtractorFallback, HostDeferred, SourceAttemptFailed, XhrFallback
from alt_ani_core.extract import HOST_RULES, HostRule, dood
from alt_ani_core.extract.common import ExtractError
from alt_ani_core.history.sqlite import SqliteHistory
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import ExtractionFailure, SearchResults, SeriesHit, Stream
from alt_ani_core.rules.health import HostState
from alt_ani_core.services.engine import Engine
from alt_ani_core.testing import FakeResponse, InMemoryHistory, make_stream
from alt_ani_core.transport.api import NetworkError, TransportTimeout

from .support import REF, SERIES_URL, TEST_TOKEN, episode, episodes_html, extracted_urls, options, player

# tests/ has no top-level __init__.py, so pytest puts tests/ (not the repo root) on sys.path
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.replay_failed_resolvers import parse_diagnostics_log  # noqa: E402

FIXTURES = Path(__file__).parent.parent / "fixtures" / "shinden"
_EP1, _EP2 = episode(1), episode(2)
_EPISODES = [episode(n) for n in (1, 2, 3, 4, 5)]
_PLAYER_A = player("11", "PlayerA")
_PLAYER_B = player("22", "PlayerB")
# bound before the console fixture replaces them
_RICH_LEVELS = {level: getattr(progress, level) for level in ("info", "success", "warn", "error")}


def _events(content: str) -> list[str]:
    return [next(tok for tok in line.split() if tok.startswith("event=")) for line in content.splitlines()]


def _no_stream(category: str, http_status: int | None = None) -> NoStreamError:
    exc = NoStreamError("extraction failed")
    exc.failure = ExtractionFailure(layer="custom", category=category, http_status=http_status)
    return exc


def _no_iframe(request) -> str:
    return "0" if "/player_load" in request.url else ""


@pytest.mark.unit
class TestNoninteractiveDiagnosticsContext:
    """Runs against a real diagnostics log in the isolated cache directory."""

    def test_episode_and_player_context_precede_each_resolve_result(self, site, make_engine, cli_paths, console, diag_log):
        diagnostics.configure(cli_paths.diagnostics_dir)
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B], token=None)
        site.xhr(_no_iframe)

        run(options(), make_engine(), cli_paths)

        content = diag_log()
        assert _events(content) == [
            "event=series_selected",
            "event=episode_selected",
            # the page has players but no XHR token, so the episode is served by api4
            "event=shinden_xhr_context",
            "event=player_selected",
            "event=resolve_result",
            "event=player_selected",
            "event=resolve_result",
        ]
        assert "action=fallback" in content.splitlines()[2]
        assert f"online_id={_PLAYER_A.online_id}" in content.splitlines()[3]
        assert f"online_id={_PLAYER_B.online_id}" in content.splitlines()[5]

    def test_every_source_failing_skips_the_episode_with_a_warning(self, site, make_engine, cli_paths, console, sink, actions):
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B], token=None)
        site.xhr(_no_iframe)
        engine = make_engine()

        run(options(), engine, cli_paths)

        assert [e.player for e in sink.of(SourceAttemptFailed)] == ["PlayerA", "PlayerB"]
        assert sink.of(XhrFallback) == [XhrFallback(episode=1.0, reason="auth_missing")]
        assert console.of("warn") == ["Żaden player nie zadziałał dla odcinka 1 — pomijam."]
        actions.play.assert_not_called()
        assert engine.history.watch_entries() == []

    def test_html_from_the_ytdlp_fallback_is_never_played_or_recorded(
        self, site, make_engine, cli_paths, console, diag_events, transport
    ):
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A])
        transport.route("https://playera.example/e/11", "<html></html>")
        engine = make_engine()
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.__exit__.return_value = False
        ydl.extract_info.return_value = {"url": "https://host.example/page.html", "protocol": "https", "ext": "html"}

        with patch("yt_dlp.YoutubeDL", return_value=ydl), patch("alt_ani_cli.player.runner.play") as play:
            play.return_value = MagicMock(rc=0, elapsed=5.0)
            run(options(), engine, cli_paths)

        ydl.extract_info.assert_called_once()
        play.assert_not_called()
        assert engine.history.watch_entries() == []
        (result,) = [fields for event, fields in diag_events if event == "resolve_result"]
        assert (result["ok"], result["used_fallback"], result["fallback_category"]) == (False, True, "no_stream_url")
        assert "success" not in [fields["signal"] for event, fields in diag_events if event == "host_health"]
        assert "page.html" not in repr(diag_events)

    @pytest.mark.parametrize("with_backup", [False, True])
    def test_dood_embed_refusal_is_a_failure_of_that_source_only(
        self, site, make_engine, cli_paths, console, diag_events, transport, sink, with_backup
    ):
        refusing, working = "https://playera.example/e/11", "https://playerb.example/e/22"
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B] if with_backup else [_PLAYER_A])
        transport.route(refusing, "Video embed restricted for this domain")
        transport.route(working, "$.get('/pass_md5/42-test/file')")
        transport.route("https://playerb.example/pass_md5/42-test/file", "https://cdn.example/video")
        engine = make_engine()
        rule = HostRule("custom", dood.resolve)

        with (
            patch.dict(HOST_RULES, {"playera.example": rule, "playerb.example": rule}),
            patch("yt_dlp.YoutubeDL") as ydl,
            patch("alt_ani_cli.player.runner.play") as play,
        ):
            play.return_value = MagicMock(rc=0, elapsed=5.0)
            run(options(), engine, cli_paths)

        ydl.assert_not_called()
        assert transport.urls.count(refusing) == 1
        assert sink.of(ExtractorFallback) == []
        assert [e.redacted_text for e in sink.of(SourceAttemptFailed)] == [MESSAGES["dood"]["embed_restricted"]]
        result = next(fields for event, fields in diag_events if event == "resolve_result")
        assert (result["ok"], result["layer"], result["category"]) == (False, "custom", "no_stream_url")
        assert (result["http_status"], result["used_fallback"], result["fallback_layer"]) == (None, False, None)
        assert "playera.example" not in [fields["host"] for event, fields in diag_events if event == "host_health"]
        assert engine.health.state("playera.example") is HostState.UNKNOWN
        assert play.call_count == len(engine.history.watch_entries()) == int(with_backup)
        if with_backup:
            assert engine.health.state("playerb.example") is HostState.HEALTHY

    def test_episode_selected_uses_final_episode_number_and_title(self, site, make_engine, cli_paths, console, diag_log):
        diagnostics.configure(cli_paths.diagnostics_dir)
        site.series([_EP1])
        site.episode(_EP1, [])

        run(options(), make_engine(), cli_paths)

        content = diag_log()
        assert f"number={_EP1.number}" in content
        assert _EP1.title in content
        assert "path=/episode/1-fate/view/101" in content
        assert console.of("warn") == ["Brak playerów dla odcinka 1 — pomijam."]


@pytest.mark.unit
class TestMainConfiguresDiagnostics:
    def test_noninteractive_run_records_mode_and_session_end(self, run_main, diag_log, cli_paths, console):
        result = run_main(["--url", SERIES_URL], run=lambda *args: None)

        assert result.code is None
        content = diag_log()
        assert "event=session_start" in content
        assert "mode=noninteractive" in content
        assert "event=session_end" in content
        assert "outcome=ok" in content
        assert any(str(cli_paths.diagnostics_dir) in line for line in console.of("info"))

    def test_run_receives_the_parsed_options_the_engine_and_the_paths(self, run_main, cli_paths):
        seen = []
        result = run_main(["--url", SERIES_URL, "-e", "3"], run=lambda *args: seen.append(args))

        ((opts, engine, paths_arg),) = seen
        assert opts == options(episode="3")
        assert engine is result.engine
        assert paths_arg is cli_paths
        assert isinstance(engine.history, SqliteHistory)
        assert engine.history.path == cli_paths.history_db


@pytest.mark.unit
class TestNoninteractiveHealthDeferAcrossEpisodes:
    """engine.health persists across open_episode calls and defers a known-unavailable host; order never changes."""

    def test_host_marked_unavailable_in_episode_one_is_deferred_in_episode_two(
        self, site, make_engine, cli_paths, console, actions, diag_events, sink
    ):
        site.series([_EP1, _EP2])
        site.episode(_EP1, [player("101", "P1", "pl"), player("102", "P2", "pl"), player("103", "P3", "pl")])
        site.episode(_EP2, [player("104", "P4", "pl"), player("105", "P5", "pl")])
        for online_id, host in (("101", "hostx"), ("102", "hostx"), ("103", "hosty"), ("104", "hostx"), ("105", "hosty")):
            site.embed(online_id, f"https://{host}.example/e/{online_id}")

        def extract(url, _referer, **_kwargs):
            if "hostx" in url:
                raise _no_stream("network_error")
            return make_stream()

        actions.extract.side_effect = extract

        run(options(episode="1-2"), make_engine(), cli_paths)

        # Only 104 (episode 2) is deferred: host X reaches UNAVAILABLE only after 102's failure in episode 1.
        (deferred,) = [fields for event, fields in diag_events if event == "health_defer"]
        assert deferred["action"] == "deferred"
        assert deferred["host"] == "hostx.example"
        assert deferred["online_id"] == "104"
        assert sink.of(HostDeferred) == [HostDeferred(host="hostx.example")]

        # the embed of the deferred candidate is still resolved; only its extraction is skipped
        assert site.shown_ids.count("104") == 1
        assert extracted_urls(actions.extract) == [
            "https://hostx.example/e/101",
            "https://hostx.example/e/102",
            "https://hosty.example/e/103",
            "https://hosty.example/e/105",
        ]
        assert actions.play.call_count == 2


@pytest.mark.unit
class TestNoninteractiveReorder:
    """health.order() tie-breaks unattended candidates within a (lang_audio, lang_subs, max_res) group."""

    def test_no_reorder_event_on_first_episode_without_prior_evidence(self, site, make_engine, cli_paths, console, diag_events):
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B])
        site.xhr(_no_iframe)

        run(options(), make_engine(), cli_paths)

        assert site.xhr_urls
        assert not [event for event, _ in diag_events if event == "health_reorder"]

    def test_reorder_from_prior_episode_evidence_respects_group_boundary(
        self, site, make_engine, cli_paths, console, actions, diag_events
    ):
        # Episode 1: A (1080p) soft-fails -> DEGRADED, B (same group) succeeds -> HEALTHY, C (720p) is never tried.
        site.series([_EP1, _EP2])
        site.episode(_EP1, [player("201", "A", res=1080), player("202", "B", res=1080), player("203", "C", res=720)])
        site.episode(_EP2, [player("301", "A", res=1080), player("302", "B", res=1080), player("303", "C", res=720)])
        for online_id, host in (("201", "a"), ("202", "b"), ("203", "c"), ("301", "a"), ("302", "b"), ("303", "c")):
            site.embed(online_id, f"https://{host}-host.example/e/{online_id}")

        def extract(url, _referer, **_kwargs):
            if "a-host" in url and "301" not in url:
                raise _no_stream("http_error", 403)
            return make_stream()

        actions.extract.side_effect = extract

        run(options(episode="1-2"), make_engine(), cli_paths)

        # No reorder in episode 1: no evidence existed yet when it started.
        (reorder,) = [fields for event, fields in diag_events if event == "health_reorder"]
        assert reorder["number"] == _EP2.number
        assert reorder["before"] == "301,302,303"
        # B (healthy) is promoted ahead of A (degraded) within their 1080p group; C (720p) never moves.
        assert reorder["after"] == "302,301,303"
        # states is positionally aligned with after
        assert reorder["states"] == "healthy,degraded,unknown"

        # Episode 1 resolves 201 (fails) then 202 (succeeds); episode 2 starts with B, not A.
        assert site.shown_ids == ["201", "202", "302"]


@pytest.fixture
def history() -> InMemoryHistory:
    return InMemoryHistory()


@pytest.fixture
def engine(site, make_engine, history, actions, console) -> Engine:
    """Five episodes with one working player each; only target selection and history writes vary per test."""
    site.series(_EPISODES)
    for ep in _EPISODES:
        site.episode(ep, [_PLAYER_A])
    return make_engine(history=history)


def _last_watched(history: InMemoryHistory) -> list[float]:
    return [entry.last_ep for entry in history.watch_entries()]


def _downloaded(history: InMemoryHistory) -> list[frozenset[float]]:
    return [entry.episodes for entry in history.download_entries()]


@pytest.mark.unit
class TestNoninteractiveDownloadHistory:
    def test_continue_without_download_uses_watch_history(self, engine, history, actions, cli_paths):
        history.record_watch(REF, 2.0)
        history.record_download(REF, 1.0)

        run(options(url=None, resume=True), engine, cli_paths)

        assert "Odcinek 3" in actions.play.call_args.kwargs["title"]
        actions.download.assert_not_called()
        assert _last_watched(history) == [3.0]
        assert _downloaded(history) == [frozenset({1.0})]

    def test_continue_with_download_uses_download_history(self, engine, history, actions, cli_paths):
        history.record_watch(REF, 4.0)
        history.record_download(REF, 1.0)
        history.record_download(REF, 2.0)

        run(options(url=None, resume=True, download=True), engine, cli_paths)

        variant, ep, ref, dest = actions.download.call_args.args
        assert ep.number == 3.0
        assert variant is actions.extract.return_value.default
        assert ref.id == REF.id
        assert dest == cli_paths.downloads_dir
        assert _downloaded(history) == [frozenset({1.0, 2.0, 3.0})]
        assert _last_watched(history) == [4.0]
        actions.play.assert_not_called()

    def test_continue_with_download_picks_first_gap(self, engine, history, actions, cli_paths):
        for number in (1.0, 2.0, 4.0):
            history.record_download(REF, number)

        run(options(url=None, resume=True, download=True), engine, cli_paths)

        assert actions.download.call_args.args[1].number == 3.0

    def test_continue_with_download_all_downloaded_skips_download(self, engine, history, actions, cli_paths, console, site):
        for ep in _EPISODES:
            history.record_download(REF, ep.number)

        run(options(url=None, resume=True, download=True), engine, cli_paths)

        actions.download.assert_not_called()
        assert _downloaded(history) == [frozenset(ep.number for ep in _EPISODES)]
        assert console.of("info")[-1] == f"Wszystkie dostępne odcinki są już pobrane ({REF.title})."
        assert site.episode_urls == []

    def test_continue_with_download_empty_history_exits(self, engine, history, actions, cli_paths, console, transport):
        history.record_watch(REF, 2.0)

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, resume=True, download=True), engine, cli_paths)

        assert exc_info.value.code == 1
        assert console.of("error") == ["Historia pobierania jest pusta."]
        actions.download.assert_not_called()
        assert transport.requests == []

    def test_continue_with_empty_watch_history_exits(self, engine, actions, cli_paths, console, transport):
        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, resume=True), engine, cli_paths)

        assert exc_info.value.code == 1
        assert console.of("error") == ["Historia jest pusta."]
        actions.play.assert_not_called()
        assert transport.requests == []

    def test_continue_after_the_last_episode_warns_and_starts_over(self, engine, history, actions, cli_paths, console):
        history.record_watch(REF, 5.0)

        run(options(url=None, resume=True), engine, cli_paths)

        assert console.of("warn") == [f"Obejrzałeś już wszystkie odcinki ({REF.title})."]
        assert "Odcinek 1" in actions.play.call_args.kwargs["title"]
        assert _last_watched(history) == [1.0]

    def test_plain_download_records_download_history(self, engine, history, actions, cli_paths):
        run(options(download=True, episode="2"), engine, cli_paths)

        assert _downloaded(history) == [frozenset({2.0})]
        assert _last_watched(history) == []

    def test_failed_download_does_not_record_history(self, engine, history, actions, cli_paths):
        actions.download.side_effect = DownloadFailedError("x")

        with pytest.raises(DownloadFailedError):
            run(options(download=True, episode="2"), engine, cli_paths)

        assert _downloaded(history) == []
        assert _last_watched(history) == []

    def test_download_never_offers_overwrite(self, engine, history, actions, cli_paths):
        with patch("alt_ani_cli.ui.menus.select_existing_download_action") as mock_prompt:
            run(options(download=True, episode="2"), engine, cli_paths)

        assert actions.download.call_args.kwargs == {"events": engine.events}
        mock_prompt.assert_not_called()
        assert _downloaded(history) == [frozenset({2.0})]

    def test_download_ranks_original_audio_first(self, site, engine, actions, cli_paths):
        site.episode(_EP1, [player("31", "Dub", audio="pl"), player("32", "Original", audio="jp")])

        run(options(download=True), engine, cli_paths)
        assert site.shown_ids == ["32"]

        run(options(), engine, cli_paths)
        assert site.shown_ids == ["32", "31"]


@pytest.mark.unit
class TestNoninteractiveWatch:
    def test_default_plays_the_first_episode_and_records_it(self, engine, history, actions, cli_paths, console):
        run(options(), engine, cli_paths)

        variant = actions.play.call_args.args[0]
        assert variant is actions.extract.return_value.default
        assert actions.play.call_args.kwargs == {
            "kind": "mpv",
            "title": "Fate — Odcinek 1",
            "no_detach": False,
            "mpv_log": False,
        }
        assert console.of("success") == ["Odtwarzam w mpv: Fate — Odcinek 1"]
        assert _last_watched(history) == [1.0]

    def test_range_plays_every_episode_in_order(self, engine, history, actions, cli_paths):
        run(options(episode="2-4"), engine, cli_paths)

        titles = [call.kwargs["title"] for call in actions.play.call_args_list]
        assert titles == ["Fate — Odcinek 2", "Fate — Odcinek 3", "Fate — Odcinek 4"]
        assert _last_watched(history) == [4.0]

    def test_vlc_and_no_detach_reach_the_player(self, engine, actions, cli_paths):
        run(options(vlc=True, no_detach=True), engine, cli_paths)

        assert actions.play.call_args.kwargs["kind"] == "vlc"
        assert actions.play.call_args.kwargs["no_detach"] is True

    def test_vlc_is_warned_about_dropped_headers(self, engine, actions, cli_paths, console):
        actions.extract.return_value = make_stream(headers={"Origin": "https://o.example"})
        run(options(vlc=True), engine, cli_paths)

        assert any("Origin" in message and "o.example" not in message for message in console.of("warn"))
        actions.play.assert_called_once()

    def test_unconfirmed_attached_playback_is_not_recorded(self, engine, history, actions, cli_paths, console):
        actions.play.return_value = MagicMock(rc=0, elapsed=0.5)

        run(options(no_detach=True), engine, cli_paths)

        assert _last_watched(history) == []
        assert console.of("success") == []
        assert len(console.of("warn")) == 1

    def test_best_quality_is_the_default(self, engine, actions, cli_paths):
        actions.extract.return_value = make_stream(
            "https://cdn.example/480.mp4",
            qualities={"480p": "https://cdn.example/480.mp4", "1080p": "https://cdn.example/1080.mp4"},
        )

        run(options(), engine, cli_paths)

        assert actions.play.call_args.args[0].url == "https://cdn.example/1080.mp4"

    def test_requested_quality_selects_that_variant(self, engine, actions, cli_paths):
        actions.extract.return_value = make_stream(
            "https://cdn.example/480.mp4",
            qualities={"480p": "https://cdn.example/480.mp4", "1080p": "https://cdn.example/1080.mp4"},
        )

        run(options(quality="480p"), engine, cli_paths)

        assert actions.play.call_args.args[0].url == "https://cdn.example/480.mp4"

    def test_cookie_options_reach_the_extractor(self, engine, actions, cli_paths):
        run(options(cookies_file="c.txt", cookies_browser="firefox"), engine, cli_paths)

        assert actions.extract.call_args.kwargs["options"] == ExtractOptions(cookies_file="c.txt", cookies_browser="firefox")

    def test_debug_prints_the_stream_without_playing_or_recording(self, engine, history, actions, cli_paths):
        with patch("alt_ani_cli.playback.print_debug") as mock_debug:
            run(options(debug=True), engine, cli_paths)

        stream, variant, embed = mock_debug.call_args.args
        assert stream is actions.extract.return_value
        assert variant is stream.default
        assert embed.url == "https://playera.example/e/11"
        actions.play.assert_not_called()
        actions.download.assert_not_called()
        assert _last_watched(history) == []

    def test_title_comes_from_the_episode_list_page(self, site, engine, actions, cli_paths, console):
        site.series(_EPISODES, title="Fate/Zero")

        run(options(), engine, cli_paths)

        assert actions.play.call_args.kwargs["title"] == "Fate/Zero — Odcinek 1"
        assert engine.history.watch_entries()[0].series.title == "Fate/Zero"

    def test_empty_episode_list_exits(self, site, engine, actions, cli_paths, console):
        site.series([])

        with pytest.raises(SystemExit) as exc_info:
            run(options(), engine, cli_paths)

        assert exc_info.value.code == 1
        assert console.of("error") == ["Brak dostępnych odcinków."]


@pytest.mark.unit
class TestNoninteractiveInput:
    def test_missing_input_is_a_usage_error(self, engine, cli_paths, transport, capsys):
        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None), engine, cli_paths)

        assert exc_info.value.code == 2
        assert "--url" in capsys.readouterr().err
        assert transport.requests == []

    def test_search_without_results_exits(self, cli_paths, console):
        engine = MagicMock(spec=Engine)
        engine.search.return_value = SearchResults(hits=[])

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, query=("fate", "zero")), engine, cli_paths)

        assert exc_info.value.code == 1
        engine.search.assert_called_once_with("fate zero")
        assert console.of("error") == ["Brak wyników dla: 'fate zero'"]
        engine.episodes.assert_not_called()

    _HITS = [
        SeriesHit(id="1", slug="fate", title="Fate", url=SERIES_URL),
        SeriesHit(id="2", slug="zero", title="Zero", url="https://shinden.pl/series/2-zero"),
    ]

    def test_select_nth_beyond_the_results_exits(self, cli_paths, console):
        engine = MagicMock(spec=Engine)
        engine.search.return_value = SearchResults(hits=[SeriesHit(id="1", slug="fate", title="Fate", url=SERIES_URL)])

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, query=("fate",), select_nth=2), engine, cli_paths)

        assert exc_info.value.code == 1
        assert console.of("error") == ["Pozycja 2 (--select-nth) jest poza pobraną listą. Ostatnia dostępna pozycja to 1."]
        engine.episodes.assert_not_called()

    def test_select_nth_beyond_a_partial_result_warns_first(self, cli_paths, console):
        engine = MagicMock(spec=Engine)
        engine.search.return_value = SearchResults(hits=self._HITS * 3, total=85, incomplete_reason="parse_error")

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, query=("fate",), select_nth=7), engine, cli_paths)

        assert exc_info.value.code == 1
        assert [message for message in console.messages if message[0] != "info"] == [
            ("warn", "Pokazano 6 z 85 wyników — dalsza część listy ma nieoczekiwaną strukturę."),
            ("error", "Pozycja 7 (--select-nth) jest poza pobraną listą. Ostatnia dostępna pozycja to 6."),
        ]
        assert [call[0] for call in engine.method_calls] == ["search"]

    def test_select_nth_picks_that_hit_and_keeps_its_title(self, engine, actions, cli_paths):
        hits = [
            SeriesHit(id="9", slug="other", title="Other", url="https://shinden.pl/series/9-other"),
            SeriesHit(id="1", slug="fate", title="Fate (TV)", url=SERIES_URL),
        ]
        with (
            patch.object(engine, "search", return_value=SearchResults(hits=hits)) as mock_search,
            patch.object(engine, "episodes", wraps=engine.episodes) as mock_episodes,
        ):
            run(options(url=None, query=("fate",), select_nth=2), engine, cli_paths)

        mock_search.assert_called_once_with("fate")
        ref = mock_episodes.call_args.args[0]
        assert (ref.id, ref.title, ref.url) == ("1", "Fate (TV)", SERIES_URL)
        actions.play.assert_called_once()

    def test_incomplete_search_warns_and_still_picks(self, cli_paths, console):
        engine = MagicMock(spec=Engine)
        hit = SeriesHit(id="1", slug="fate", title="Fate", url=SERIES_URL)
        engine.search.return_value = SearchResults(hits=[hit], total=150, pages_fetched=2, incomplete_reason="page_limit")
        engine.episodes.side_effect = SystemExit(9)

        with pytest.raises(SystemExit):
            run(options(url=None, query=("fate",)), engine, cli_paths)

        assert console.of("warn") == ["Pokazano 1 z 150 wyników — zawęź zapytanie, aby zobaczyć resztę."]

    @pytest.mark.parametrize(
        "reason", ["page_limit", "http_error", "access_blocked", "parse_error", "empty_page", "repeated_page"]
    )
    @pytest.mark.parametrize("select_nth", [None, 2])
    def test_stopped_pagination_still_allows_the_choice(self, cli_paths, console, reason, select_nth):
        engine = MagicMock(spec=Engine)
        engine.search.return_value = SearchResults(hits=self._HITS, total=150, incomplete_reason=reason)
        engine.episodes.side_effect = SystemExit(9)

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, query=("fate",), select_nth=select_nth), engine, cli_paths)

        assert exc_info.value.code == 9
        engine.series_from_url.assert_called_once_with(self._HITS[(select_nth or 1) - 1].url)
        assert len(console.of("warn")) == 1

    @pytest.mark.parametrize("reason", ["invalid_rows", "count_mismatch"])
    @pytest.mark.parametrize(
        ("select_nth", "download", "count"),
        [
            pytest.param(None, False, 1, id="default-single"),
            pytest.param(1, True, 2, id="explicit-first-download"),
            pytest.param(2, False, 2, id="explicit-second"),
            pytest.param(9, True, 1, id="out-of-range-download"),
        ],
    )
    def test_possible_gaps_refuse_every_automatic_choice(self, cli_paths, console, reason, select_nth, download, count):
        engine = MagicMock(spec=Engine)
        engine.search.return_value = SearchResults(hits=self._HITS[:count], total=4, incomplete_reason=reason)

        with pytest.raises(SystemExit) as exc_info:
            run(options(url=None, query=("fate",), select_nth=select_nth, download=download), engine, cli_paths)

        assert exc_info.value.code == 1
        (message,) = console.of("error")
        assert "--url" in message
        assert [call[0] for call in engine.method_calls] == ["search"]

    @pytest.mark.parametrize("argv", [[], ["-S", "1"], ["-d"]])
    @pytest.mark.parametrize(
        ("old", "new"),
        [
            pytest.param('href="/series/61064-', 'href="/moved/61064-', id="broken-href"),
            pytest.param('class="sh-tagi-wynik"', 'class="sh-renamed"', id="renamed-row"),
        ],
    )
    def test_a_lost_first_hit_never_starts_the_sequel(self, transport, actions, run_main, console, argv, old, new):
        html = (FIXTURES / "search_frieren.html").read_text(encoding="utf-8")
        transport.route("https://shinden.pl/series", html.replace(old, new, 1))

        result = run_main([*argv, "frieren"])

        assert result.code == 1
        assert len(transport.requests) == 1
        actions.play.assert_not_called()
        actions.download.assert_not_called()
        assert (result.engine.history.watch_entries(), result.engine.history.download_entries()) == ([], [])

    @pytest.mark.parametrize("later_duplicate", [False, True])
    @pytest.mark.parametrize(
        ("old", "new", "end"),
        [
            pytest.param(
                '<li class="sh-tagi-wynik">', '<li class="sh-renamed"><a href="/main/login">x</a>', "", id="helper-link"
            ),
            pytest.param(
                '<li class="sh-tagi-wynik">', '<div class="featured"><li class="sh-tagi-wynik">', "</div>", id="wrapped"
            ),
        ],
    )
    def test_a_disguised_lost_first_hit_never_starts_the_sequel(
        self, transport, actions, run_main, later_duplicate, old, new, end
    ):
        html = (FIXTURES / "search_frieren.html").read_text(encoding="utf-8")
        row = html[(start := html.index('<li class="sh-tagi-wynik">')) : html.index("</li>", start) + len("</li>")]
        lost = row.replace(old, new) + end
        assert lost != row
        html = html.replace(row, lost).replace("</ol>", (row if later_duplicate else "") + "</ol>")
        if not later_duplicate:
            assert "<b>4</b>" in html
            html = html.replace("<b>4</b>", "")
        transport.route("https://shinden.pl/series", html)

        result = run_main(["frieren"])

        assert result.code == 1
        assert len(transport.requests) == 1
        actions.play.assert_not_called()
        actions.download.assert_not_called()
        assert (result.engine.history.watch_entries(), result.engine.history.download_entries()) == ([], [])

    @pytest.mark.parametrize(("argv", "series_id"), [([], "61064"), (["-S", "2"], "68641")])
    @pytest.mark.parametrize("menu", [False, True], ids=["result-copy", "menu"])
    def test_a_nested_list_never_shifts_the_automatic_choice(self, transport, run_main, argv, series_id, menu):
        html = (FIXTURES / "search_frieren.html").read_text(encoding="utf-8")
        last_row = html[html.rindex('<li class="sh-tagi-wynik">') : html.rindex("</li>") + len("</li>")]
        extra = '<menu><li><a href="/series/99999-extra">Extra</a></li></menu>' if menu else f"<ul>{last_row}</ul>"
        nested = html.replace('<li class="sh-tagi-wynik">', f'<li class="sh-tagi-wynik">{extra}', 1)
        assert nested != html
        transport.route("https://shinden.pl/series", nested)
        transport.route("https://shinden.pl/series/", FakeResponse(status_code=500))

        run_main([*argv, "frieren"])

        assert f"/series/{series_id}-" in transport.requests[1].url


@pytest.mark.unit
class TestNoninteractiveEpisodeRange:
    def test_unrecognised_range_warns_then_reports_no_match_and_exits(self, engine, actions, cli_paths, console, site):
        with pytest.raises(SystemExit) as exc_info:
            run(options(episode="abc"), engine, cli_paths)

        assert exc_info.value.code == 1
        assert [m for m in console.messages if m[0] != "info"] == [
            ("warn", "Nie rozpoznano formatu zakresu odcinków: 'abc' — ignoruję."),
            ("error", "Nie znaleziono odcinków dla zakresu: 'abc'"),
        ]
        assert site.episode_urls == []
        actions.play.assert_not_called()

    def test_recognised_range_without_match_exits_without_the_format_warning(self, engine, actions, cli_paths, console):
        with pytest.raises(SystemExit) as exc_info:
            run(options(episode="99"), engine, cli_paths)

        assert exc_info.value.code == 1
        assert console.of("warn") == []
        assert console.of("error") == ["Nie znaleziono odcinków dla zakresu: '99'"]


@pytest.mark.unit
class TestNoninteractiveFilters:
    @pytest.fixture(autouse=True)
    def _two_players(self, site, engine):
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B])

    def test_mismatch_raises_before_any_xhr(self, site, engine, actions, cli_paths):
        with pytest.raises(FilterMismatchError, match="--lang=xx"):
            run(options(lang="xx"), engine, cli_paths)

        assert site.xhr_urls == []
        actions.play.assert_not_called()
        assert engine.history.watch_entries() == []

    def test_allow_fallback_warns_and_uses_the_full_list(self, site, engine, actions, cli_paths, console):
        run(options(lang="xx", allow_fallback=True), engine, cli_paths)

        assert console.of("warn") == ["Filtry (--lang=xx) nie pasują do żadnego playera — używam pełnej listy."]
        assert site.shown_ids == ["11"]
        actions.play.assert_called_once()

    def test_matching_filter_narrows_the_candidates(self, site, engine, actions, cli_paths, console):
        actions.extract.side_effect = _no_stream("no_stream_url")

        run(options(player_name="playerb"), engine, cli_paths)

        assert site.shown_ids == ["22"]
        assert console.of("warn")[-1] == "Żaden player nie zadziałał dla odcinka 1 — pomijam."

    def test_main_reports_a_mismatch_and_exits_1(self, site, engine, actions, run_main, console):
        result = run_main(["--url", SERIES_URL, "--lang", "xx"])

        assert result.code == 1
        assert "--lang=xx" in console.of("error")[-1]
        assert result.engine.closed


def _thirty_of_forty_pages(request) -> str:
    return episodes_html([episode(int(request.params["strona"]))], last_page=40)


_RESUME_CASES = [
    {},
    {"episode": "1-5"},
    {"episode": "3"},
    {"episode": "1 2"},
    {"episode": "-1"},
    {"url": None, "resume": True},
    {"url": None, "resume": True, "download": True},
    {"download": True},
]


@pytest.mark.unit
class TestNoninteractiveIncompleteEpisodeList:
    """Every unattended selection treats the list as the full catalogue, so a partial one must abort."""

    @pytest.fixture(autouse=True)
    def _seeded_history(self, engine, history):
        history.record_watch(REF, 2.0)
        history.record_download(REF, 1.0)

    def _assert_nothing_happened(self, site, history, actions, *, watched=2.0, downloaded=frozenset({1.0})):
        assert site.episode_urls == []
        assert site.xhr_urls == []
        actions.play.assert_not_called()
        actions.download.assert_not_called()
        assert _last_watched(history) == [watched]
        assert _downloaded(history) == [downloaded]

    @pytest.mark.parametrize(
        "overrides",
        _RESUME_CASES,
        ids=["default", "range", "single", "multi", "last", "continue", "continue-download", "download"],
    )
    def test_partial_listing_aborts_before_any_selection(self, overrides, site, transport, engine, history, actions, cli_paths):
        transport.route(f"{SERIES_URL}/episodes", _thirty_of_forty_pages)
        with (
            patch("alt_ani_core.cancel.CancelToken.wait"),
            pytest.raises(IncompleteEpisodeListError, match=r"30/40 pages, page_limit"),
        ):
            run(options(**overrides), engine, cli_paths)

        self._assert_nothing_happened(site, history, actions)

    @pytest.mark.parametrize("overrides", [{}, {"episode": "1"}, {"url": None, "resume": True}, {"download": True}], ids=str)
    def test_counter_mismatch_aborts_before_play_download_and_history(
        self, overrides, site, engine, history, actions, cli_paths
    ):
        site.series(_EPISODES, count=9)

        with pytest.raises(IncompleteEpisodeListError, match="count_mismatch"):
            run(options(**overrides), engine, cli_paths)

        self._assert_nothing_happened(site, history, actions)

    @pytest.mark.parametrize("download, missing", [(False, 3), (True, 2)])
    def test_resume_cannot_skip_a_rejected_row(self, download, missing, site, transport, engine, history, actions, cli_paths):
        html = episodes_html(_EPISODES).replace(f'ep-row__no">{missing}<', 'ep-row__no">?<')
        transport.route(f"{SERIES_URL}/episodes", html)

        with pytest.raises(IncompleteEpisodeListError, match="invalid_rows"):
            run(options(url=None, resume=True, download=download), engine, cli_paths)

        self._assert_nothing_happened(site, history, actions)

    def test_resume_cannot_guess_between_two_episodes_with_one_number(
        self, site, transport, engine, history, actions, cli_paths
    ):
        html = episodes_html(_EPISODES)
        assert html.count('ep-row__no">4<') == 1
        transport.route(f"{SERIES_URL}/episodes", html.replace('ep-row__no">4<', 'ep-row__no">3<'))

        with pytest.raises(IncompleteEpisodeListError, match="invalid_rows"):
            run(options(url=None, resume=True), engine, cli_paths)

        self._assert_nothing_happened(site, history, actions)
        assert transport.urls == [f"{SERIES_URL}/episodes"]

    @pytest.mark.parametrize("download", [False, True], ids=["watch", "download"])
    def test_resume_cannot_treat_a_rejected_last_row_as_finished(
        self, download, site, transport, engine, history, actions, cli_paths, console
    ):
        history.record_watch(REF, 4.0)
        for number in (2.0, 3.0, 4.0):
            history.record_download(REF, number)
        html = episodes_html(_EPISODES).replace('ep-row__no">5<', 'ep-row__no">?<')
        transport.route(f"{SERIES_URL}/episodes", html)

        with pytest.raises(IncompleteEpisodeListError, match="invalid_rows"):
            run(options(url=None, resume=True, download=download), engine, cli_paths)

        self._assert_nothing_happened(site, history, actions, watched=4.0, downloaded=frozenset({1.0, 2.0, 3.0, 4.0}))
        assert console.of("info") == ["Pobieram listę odcinków: Fate"]
        assert console.of("warn") == []

    def test_complete_listing_still_plays(self, engine, actions, cli_paths):
        run(options(), engine, cli_paths)

        actions.play.assert_called_once()

    def test_main_reports_error_and_exits_1(self, site, engine, actions, run_main, console):
        site.series(_EPISODES, count=9)

        result = run_main(["--url", SERIES_URL])

        assert result.code == 1
        assert "Episode list for Fate is incomplete (1/1 pages, count_mismatch)" in console.of("error")[-1]
        actions.play.assert_not_called()
        assert result.engine.closed


_SECRET_COOKIE = "cf_clearance=SECRETCOOKIE123"
_SECRET_MESSAGE = "session token SECRETTOKEN456"
_XHR_ARGV = ["--url", SERIES_URL, "-e", "1-2"]


@pytest.fixture
def xhr_site(site, actions):
    """Two episodes on the api4 fallback (no page token), with the anti-bot wait observable."""
    site.series([_EP1, _EP2])
    site.episode(_EP1, [_PLAYER_A, _PLAYER_B], token=None)
    site.episode(_EP2, [_PLAYER_A, _PLAYER_B], token=None)
    with patch("alt_ani_core.cancel.CancelToken.wait") as mock_wait:
        site.wait = mock_wait
        yield site


_MARKED_TITLE = "Fate https://cdn.example/v.mp4?sig=UrlC5g"


@pytest.fixture
def rich_output(console, monkeypatch, capsys):
    """Undoes the console fixture, so progress prints through the real Rich consoles."""
    monkeypatch.setenv("COLUMNS", "1000")
    for name in ("_console", "_err_console"):
        monkeypatch.setattr(progress, name, None)
    for level, show in _RICH_LEVELS.items():
        monkeypatch.setattr(progress, level, show)
    return lambda: " ".join("".join(capsys.readouterr()).split())


@pytest.fixture
def marked_site(xhr_site):
    xhr_site.series([replace(_EP1, title="Ep Authorization: Bearer AuthC5g")], title=_MARKED_TITLE)
    xhr_site.embed("11", "https://host.example/e/11")
    xhr_site.episode(_EP1, [replace(_PLAYER_A, player="Cookie: sid=CookieC5g")], token=None)
    return xhr_site


def _watch_history(cli_paths) -> list:
    return SqliteHistory(cli_paths.history_db).watch_entries()


@pytest.mark.unit
class TestNoninteractiveXhrStop:
    def test_access_block_exits_1_without_further_xhr_episodes_or_history(
        self, xhr_site, run_main, console, actions, transport, cli_paths, diag_log
    ):
        body = json.dumps({"error": {"code": "ochrona_godz", "message": _SECRET_MESSAGE, "retry_after": 300}})
        xhr_site.xhr(FakeResponse(body, 429, {"Retry-After": "120", "Set-Cookie": _SECRET_COOKIE}))

        result = run_main(_XHR_ARGV)

        assert result.code == 1
        assert len(xhr_site.xhr_urls) == 1
        assert xhr_site.xhr_urls[0].startswith(SHINDEN_API_BASE)
        assert _EP2.url not in transport.urls
        xhr_site.wait.assert_not_called()
        assert _watch_history(cli_paths) == []
        actions.play.assert_not_called()

        (error,) = console.of("error")
        assert "blocked" in error
        assert "120 s" in error
        assert "ochrona_godz" in error

        log = diag_log()
        assert "layer=shinden_api" in log
        assert "stage=player_load" in log
        assert "http_status=429" in log
        assert "api_code=ochrona_godz" in log
        assert "retry_after=120" in log
        assert "xhr_outcome=access_blocked" in log
        for secret in ("SECRETCOOKIE123", "SECRETTOKEN456", GUEST_AUTH, "auth="):
            assert secret not in log
            assert secret not in console.text
        assert result.engine.closed
        assert all(session.closed for session in transport.sessions)

    def test_access_block_on_the_new_backend_never_shows_the_page_token(self, xhr_site, run_main, console, transport, diag_log):
        xhr_site.episode(_EP1, [_PLAYER_A, _PLAYER_B])
        xhr_site.xhr(FakeResponse(json.dumps({"error": {"code": "turnstile"}}), 403))

        result = run_main(_XHR_ARGV)

        assert result.code == 1
        (xhr_url,) = xhr_site.xhr_urls
        assert xhr_url.startswith(SHINDEN_XHR_BASE)
        assert quote(TEST_TOKEN, safe="") in xhr_url
        assert _EP2.url not in transport.urls
        assert "blocked" in console.of("error")[-1]
        for secret in (TEST_TOKEN, quote(TEST_TOKEN, safe=""), "auth="):
            assert secret not in diag_log()
            assert secret not in console.text

    def test_unknown_server_code_is_reported_nowhere(self, xhr_site, run_main, console, capsys, diag_log):
        error = {"code": "OpaqueC5g_X9.a-7", "message": "HiddenMessageC5g", "retry_after": 300}
        xhr_site.xhr(FakeResponse(json.dumps({"error": error}), 429, {"Retry-After": "120"}))

        result = run_main(_XHR_ARGV)

        assert (result.code, len(xhr_site.xhr_urls)) == (1, 1)
        shown = {"console": console.text, "log": diag_log(), "streams": "".join(capsys.readouterr())}
        assert [name for name, text in shown.items() if "C5g" in text] == []
        assert "HTTP 429" in console.text and "120 s" in console.text
        for token in (
            "stage=player_load",
            "http_status=429",
            "retry_after=120",
            "reason=api_error",
            "xhr_outcome=access_blocked",
        ):
            assert token in shown["log"]

    def test_credentials_in_titles_and_player_names_stay_out_of_the_diagnostics(
        self, marked_site, run_main, rich_output, cli_paths, diag_log
    ):
        marked_site.xhr(FakeResponse("", 404))

        run_main(["--url", SERIES_URL])

        shown = rich_output()
        assert "C5g" not in shown + diag_log()
        assert "Odcinek 1: Ep Authorization: <redacted>" in shown
        assert "Player 'Cookie: <redacted>' (ep 1) nie zadziałał" in shown and "HTTP 404" in shown
        (log_file,) = cli_paths.diagnostics_dir.glob("session_*.log")
        (case,), skipped = parse_diagnostics_log(log_file)
        assert skipped == 0
        assert (case.series_title, case.episode_title, case.player_name) == (
            "Fate <redacted>",
            "Ep Authorization: <redacted>",
            "Cookie: <redacted>",
        )
        assert (case.online_id, case.episode_path, case.http_status_before) == ("11", "/episode/1-fate/view/101", 404)

    def test_a_quoted_password_in_a_player_name_is_hidden_whole(self, marked_site, run_main, rich_output):
        marked_site.episode(_EP1, [replace(_PLAYER_A, player='password="Open SecretC5g" część 2')], token=None)
        marked_site.xhr(FakeResponse("", 404))
        run_main(["--url", SERIES_URL])
        shown = rich_output()
        assert "SecretC5g" not in shown and "Player 'password=<redacted> część 2' (ep 1)" in shown

    @pytest.mark.parametrize(
        ("flags", "result", "expected"),
        [
            ([], PlayResult(rc=0, elapsed=0.0), "Odtwarzam w mpv: Fate <redacted> — Odcinek 1"),
            (["--no-detach"], PlayResult(rc=0, elapsed=9.0), "Odtwarzam w mpv: Fate <redacted> — Odcinek 1"),
            (["--no-detach"], PlayResult(rc=0, elapsed=0.1), "czy Fate <redacted> — Odcinek 1 faktycznie"),
            (["--no-detach"], PlayResult(rc=2, elapsed=9.0), "kodem 2: Fate <redacted> — Odcinek 1"),
        ],
        ids=["detached", "played", "unconfirmed", "failed"],
    )
    def test_playback_reports_hide_what_the_player_still_gets(
        self, marked_site, run_main, rich_output, actions, cli_paths, flags, result, expected
    ):
        actions.play.return_value = result

        run_main(["--url", SERIES_URL, *flags])

        shown = rich_output()
        assert "C5g" not in shown and expected in shown
        assert actions.play.call_args.kwargs["title"] == f"{_MARKED_TITLE} — Odcinek 1"
        confirmed = [_MARKED_TITLE] if expected.startswith("Odtwarzam") else []
        assert [entry.series.title for entry in _watch_history(cli_paths)] == confirmed

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [([], "Obejrzałeś już wszystkie odcinki (Fate <redacted>)"), (["--download"], "są już pobrane (Fate <redacted>)")],
        ids=["watch", "download"],
    )
    def test_resume_messages_hide_credentials_in_the_title(self, marked_site, run_main, rich_output, actions, flags, expected):
        run_main(["--url", SERIES_URL, *flags])
        rich_output()

        run_main(["-c", *flags])

        shown = rich_output()
        assert "C5g" not in shown
        assert "Pobieram listę odcinków: Fate <redacted>" in shown and expected in shown
        if flags:
            assert actions.download.call_args.args[2].title == _MARKED_TITLE

    def test_an_incomplete_list_error_hides_credentials_in_the_title(self, marked_site, run_main, rich_output):
        marked_site.series([_EP1], title=_MARKED_TITLE, count=9)
        result = run_main(["--url", SERIES_URL])
        shown = rich_output()
        assert result.code == 1
        assert "C5g" not in shown and "Episode list for Fate <redacted> is incomplete" in shown

    def test_503_exits_1_as_unavailability_not_antibot(self, xhr_site, run_main, console):
        xhr_site.xhr(FakeResponse("<html>Service Unavailable</html>", 503))

        result = run_main(_XHR_ARGV)

        assert result.code == 1
        assert len(xhr_site.xhr_urls) == 1
        assert "unavailable" in console.text
        assert "antibot" not in console.text.lower()
        assert "blocked" not in console.text

    def test_invalid_wait_stops_with_protocol_error_and_reason_in_diagnostics(self, xhr_site, run_main, console, diag_log):
        xhr_site.xhr("45")

        result = run_main(_XHR_ARGV)

        assert result.code == 1
        assert len(xhr_site.xhr_urls) == 1
        xhr_site.wait.assert_not_called()
        log = diag_log()
        assert "category=parser_drift" in log
        assert "reason=wait_above_limit" in log
        assert "xhr_outcome=api_protocol_error" in log

    def test_dns_failure_on_xhr_exits_1_without_traceback(self, xhr_site, run_main, console, capsys):
        xhr_site.xhr(NetworkError("could not resolve api4.shinden.pl"))

        result = run_main(_XHR_ARGV)

        assert result.code == 1
        assert len(xhr_site.xhr_urls) == 1
        assert "Traceback" not in capsys.readouterr().err
        assert "network_error" in console.of("error")[-1]

    def test_source_specific_failure_walks_on_to_the_next_player(self, xhr_site, run_main, console, actions):
        xhr_site.xhr(lambda request: FakeResponse("", 404) if "/11/" in request.url else xhr_site._xhr_ok(request))

        result = run_main(_XHR_ARGV)

        assert result.code is None
        assert xhr_site.shown_ids == ["22", "22"]
        assert actions.play.call_count == 2


_MPV_LOG_WARNING = CONTENT["progress"]["mpv_log_warning"]
_STREAM_MARKERS = {
    "Cookie": "sid=COOKIE_MARK",
    "Authorization": "Bearer AUTH_MARK",
    "Referer": "https://embed.example/REFERER_MARK",
    "User-Agent": "UA_MARK",
}


@pytest.mark.unit
class TestMainMpvLog:
    @pytest.fixture
    def play_two(self, site, run_main, console, player_processes):
        site.series([_EP1, _EP2])
        for ep in (_EP1, _EP2):
            site.episode(ep, [_PLAYER_A])
        player_processes.on_start = lambda: console.messages.append(("start", ""))
        stream = make_stream("https://cdn.example/URL_MARK/master.m3u8?t=TOKEN_MARK", headers=_STREAM_MARKERS, ext="m3u8")

        def _run(*flags):
            with patch("alt_ani_core.services.episode_session.extract.resolve", return_value=stream):
                return run_main(["--url", SERIES_URL, "-e", "1-2", *flags])

        return _run

    @staticmethod
    def _results(log: str) -> list[str]:
        return [line for line in log.splitlines() if "event=playback_result" in line]

    @pytest.mark.parametrize(
        ("flags", "logged"),
        [
            ([], False),
            (["--no-detach"], False),
            (["--mpv-log"], True),
            (["--mpv-log", "--no-detach"], True),
            (["--vlc"], False),
            (["--vlc", "--mpv-log"], False),
        ],
        ids=["mpv", "attached", "mpv-log", "mpv-log-attached", "vlc", "vlc-mpv-log"],
    )
    def test_every_episode_follows_the_flag(
        self, flags, logged, play_two, player_processes, console, cli_paths, capsys, diag_log
    ):
        assert play_two(*flags).code is None

        assert len(player_processes.commands) == 2
        for command in player_processes.commands:
            log_args = [arg for arg in command if arg.startswith(("--log-file", "--msg-level"))]
            assert log_args == ([f"--log-file={cli_paths.mpv_log}"] if logged else [])
            assert any("TOKEN_MARK" in arg for arg in command)

        hint = ("info", f"Ścieżka logu mpv: {cli_paths.mpv_log}")
        starts = [i for i, (level, _) in enumerate(console.messages) if level == "start"]
        assert [console.messages[i - 1] == ("warn", _MPV_LOG_WARNING) for i in starts] == [logged] * 2
        assert [console.messages[i + 2 : i + 3] == [hint] for i in starts] == [logged] * 2
        assert console.of("warn").count(_MPV_LOG_WARNING) == console.messages.count(hint) == (2 if logged else 0)

        captured, log = capsys.readouterr(), diag_log()
        kind, elapsed = "vlc" if "--vlc" in flags else "mpv", "5.000" if "--no-detach" in flags else "0.000"
        results = self._results(log)
        assert len(results) == 2
        for line in results:
            assert f"kind={kind} rc=0 elapsed={elapsed} confirmed=True" in line
            assert ("mpv_log=" in line) is logged
            assert (str(cli_paths.mpv_log) in line) is logged
        assert "_MARK" not in captured.out + captured.err + console.text + log
        assert [entry.last_ep for entry in _watch_history(cli_paths)] == [2.0]

    @pytest.mark.parametrize(("rc", "seconds"), [(2, 5.0), (0, 0.5)], ids=["failure", "fast-exit"])
    def test_unconfirmed_playback_still_points_to_the_log(
        self, rc, seconds, play_two, player_processes, console, cli_paths, diag_log
    ):
        player_processes.rc, player_processes.seconds = rc, seconds
        assert play_two("--mpv-log", "--no-detach").code is None
        assert console.of("info").count(f"Ścieżka logu mpv: {cli_paths.mpv_log}") == 2
        results = self._results(diag_log())
        assert len(results) == 2
        for line in results:
            assert f"rc={rc} elapsed={seconds:.3f} confirmed=False" in line
            assert str(cli_paths.mpv_log) in line
        assert _watch_history(cli_paths) == []

    def test_resumed_run_follows_the_flag(self, play_two, run_main, player_processes, cli_paths):
        play_two("-e", "1")
        with patch("alt_ani_core.services.episode_session.extract.resolve", return_value=make_stream()):
            assert run_main(["-c", "--mpv-log"]).code is None
        first, resumed = player_processes.commands
        assert not any(arg.startswith("--log-file") for arg in first)
        assert "--force-media-title=Fate — Odcinek 2" in resumed
        assert f"--log-file={cli_paths.mpv_log}" in resumed

    @pytest.mark.parametrize("flag", ["--debug", "-d"])
    def test_runs_without_a_player_ignore_the_flag(
        self, flag, play_two, player_processes, no_mpv_log_access, console, capsys, diag_log
    ):
        with patch("alt_ani_core.download.run", return_value=True):
            assert play_two(flag, "--mpv-log").code is None
        assert player_processes.commands == []
        assert _MPV_LOG_WARNING not in console.of("warn")
        assert "Ścieżka logu mpv" not in console.text
        assert self._results(diag_log()) == []

    def test_refused_url_gives_no_warning(self, site, run_main, player_processes, no_mpv_log_access, console):
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A])
        with patch("alt_ani_core.services.episode_session.extract.resolve", return_value=make_stream("/v.mp4")):
            assert run_main(["--url", SERIES_URL, "--mpv-log"]).code == 1
        assert player_processes.commands == []
        assert console.of("warn") == []


@pytest.mark.unit
class TestMainInvalidStreamUrl:
    """The real runner and builders run; only the extractor, player lookup and process launch are replaced."""

    @pytest.mark.parametrize("flags", [[], ["--no-detach"], ["--vlc"]], ids=["mpv", "mpv-attached", "vlc"])
    def test_exits_1_without_a_process_history_or_the_next_episode(
        self, flags, site, transport, run_main, console, cli_paths, capsys, diag_log
    ):
        site.series([_EP1, _EP2])
        for ep in (_EP1, _EP2):
            site.episode(ep, [_PLAYER_A])
        stream = make_stream("https://USER_SECRET:PASS_SECRET@cdn.example:PORT_SECRET/PATH_SECRET?token=QUERY_SECRET")
        with (
            patch("alt_ani_core.services.episode_session.extract.resolve", return_value=stream) as extract,
            patch("alt_ani_cli.player.mpv._find", return_value="mpv"),
            patch("alt_ani_cli.player.vlc._find", return_value="vlc"),
            patch("alt_ani_cli.player.runner.subprocess") as processes,
        ):
            result = run_main(["--url", SERIES_URL, "-e", "1-2", *flags])

        assert result.code == 1
        assert console.of("error") == [EXCEPTIONS_PL["player"]["invalid_stream_url"]]
        assert console.of("success") == []
        assert processes.mock_calls == []
        extract.assert_called_once()
        assert _EP2.url not in transport.urls
        assert _watch_history(cli_paths) == []
        captured, log = capsys.readouterr(), diag_log()
        assert "Traceback" not in captured.err + log
        assert "SECRET" not in captured.out + captured.err + console.text + log
        assert "event=playback_result" not in log
        assert "exc=InvalidStreamUrlError" in log


@pytest.mark.unit
class TestMainDownloadRefusedFlyfStream:
    """The real downloader and yt-dlp stay behind the spy, so an accepted address would end in yt-dlp's raw ValueError."""

    @pytest.mark.parametrize(
        "body",
        [
            {"url": "https://[2001:db8::1", "token": "tok"},
            {
                "url": "https://USER_SECRET:PASS_SECRET@[2001:db8::1:PORT_SECRET/PATH_SECRET?t=QUERY_SECRET#FRAGMENT_SECRET",
                "token": "TOKEN_SECRET",
            },
        ],
        ids=["broken-ipv6", "secrets"],
    )
    def test_never_reaches_the_downloader(self, body, site, transport, run_main, console, cli_paths, capsys, diag_log):
        embed_url = "https://flyf.lat/embed/abc"
        site.series([_EP1])
        site.embed("11", embed_url)
        site.episode(_EP1, [_PLAYER_A])
        transport.route("https://api.flyfile.app/", json.dumps(body))
        with (
            patch(
                "alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=ExtractError("Unsupported URL", "unsupported_host")
            ) as ytdlp,
            patch("alt_ani_core.download.run", wraps=download.run) as downloader,
            patch("alt_ani_cli.player.runner.play") as play,
        ):
            result = run_main(["--url", SERIES_URL, "-d", "-e", "1"])

        assert result.code is None
        downloader.assert_not_called()
        play.assert_not_called()
        assert [c.args[0] for c in ytdlp.call_args_list] == [embed_url]
        assert len([url for url in transport.urls if url.startswith("https://api.flyfile.app/")]) == 1
        assert console.of("warn")[-1] == "Żaden player nie zadziałał dla odcinka 1 — pomijam."
        assert console.of("success") == []
        assert not cli_paths.downloads_dir.exists()
        assert _watch_history(cli_paths) == []
        assert SqliteHistory(cli_paths.history_db).download_entries() == []
        assert result.engine.health.state("flyf.lat") is HostState.UNKNOWN

        captured, log = capsys.readouterr(), diag_log()
        (resolved,) = [line for line in log.splitlines() if "event=resolve_result" in line]
        fields = (
            "ok=False",
            "layer=custom",
            "category=no_stream_url",
            "used_fallback=True",
            "fallback_category=unsupported_host",
        )
        assert [field for field in fields if field not in resolved.split()] == []
        assert "event=host_health" not in log
        shown = captured.out + captured.err + console.text + log
        assert [text for text in ("Traceback", "SECRET", "2001:db8", "Pobieranie:") if text in shown] == []


@pytest.mark.unit
class TestMainDownloadRefusedDispatchedStream:
    """The resolver itself returns the broken address, so only the dispatcher stands between it and the downloader."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://[2001:db8::1",
            "https://USER_SECRET:PASS_SECRET@[2001:db8::1:PORT_SECRET/PATH_SECRET?t=QUERY_SECRET#FRAGMENT_SECRET",
        ],
        ids=["broken-ipv6", "secrets"],
    )
    def test_never_reaches_the_downloader(self, url, site, run_main, console, cli_paths, capsys, diag_log):
        site.series([_EP1])
        site.embed("11", "https://www.cda.pl/video/abc")
        site.episode(_EP1, [_PLAYER_A])
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=make_stream(url)) as ytdlp,
            patch("alt_ani_core.download.run", wraps=download.run) as downloader,
            patch("alt_ani_cli.player.runner.play") as play,
        ):
            result = run_main(["--url", SERIES_URL, "-d", "-e", "1"])

        assert result.code is None
        ytdlp.assert_called_once()
        downloader.assert_not_called()
        play.assert_not_called()
        assert console.of("warn")[-1] == "Żaden player nie zadziałał dla odcinka 1 — pomijam."
        assert console.of("success") == []
        assert not cli_paths.downloads_dir.exists()
        assert _watch_history(cli_paths) == []
        assert SqliteHistory(cli_paths.history_db).download_entries() == []

        captured, log = capsys.readouterr(), diag_log()
        (resolved,) = [line for line in log.splitlines() if "event=resolve_result" in line]
        assert {"ok=False", "layer=ytdlp", "category=no_stream_url"} <= set(resolved.split())
        assert "event=host_health" not in log
        shown = captured.out + captured.err + console.text + log
        assert [text for text in ("Traceback", "SECRET", "2001:db8", "Pobieranie:") if text in shown] == []


_EMBED_SECRETS = ("c5user", "c5pass", "c5path", "c5query", "c5bare", "c5frag", "player.example:8443", "traceback")


def _leaked(*shown: str) -> list[str]:
    text = "\n".join(shown).lower()
    return [secret for secret in _EMBED_SECRETS if secret in text]


@pytest.mark.unit
class TestMainEmbedHost:
    @pytest.fixture(autouse=True)
    def _log_name_like_a_port(self, monkeypatch):
        """The log path is printed, so its name must not count as a leaked port."""
        clock = MagicMock()
        clock.now.return_value = datetime(2026, 12, 30, 11, 12, 13, 128443)
        monkeypatch.setattr(diagnostics, "datetime", clock)

    def test_leak_check_ignores_unrelated_names_and_finds_real_markers(self):
        assert _leaked("c5-tests/session_20261230_111213_128443.log") == []
        assert _leaked("https://PLAYER.example:8443/e/c5PATH") == ["c5path", "player.example:8443"]

    @pytest.mark.parametrize("works", [True, False], ids=["fallback-works", "all-fail"])
    def test_only_the_embed_host_reaches_the_terminal(self, works, site, transport, run_main, console, capsys, diag_log):
        url = "https://player.example:8443/e/C5Path?sig=C5Query&C5Bare#C5Frag"
        site.series([_EP1])
        site.embed("11", html.escape(url))
        site.episode(_EP1, [_PLAYER_A])
        transport.route(url, "")
        info = {"url": "https://cdn.example/v.mp4"} if works else {}
        with (
            patch("yt_dlp.YoutubeDL.YoutubeDL.extract_info", return_value=info) as extract_info,
            patch("alt_ani_cli.player.runner.play", return_value=MagicMock(rc=0, elapsed=5.0)) as play,
        ):
            result = run_main(["--url", SERIES_URL, "-e", "1"])

        assert result.code is None
        assert "Embed: player.example" in console.of("info")
        extract_info.assert_called_once_with(url, download=False)
        assert url in transport.urls
        assert play.called is works
        warnings = "\n".join(console.of("warn"))
        assert "player.example" in warnings
        assert ("nie zadziałał dla odcinka 1" in warnings) is not works
        captured = capsys.readouterr()
        assert "session_20261230_111213_128443.log" in console.text
        assert _leaked(captured.out, captured.err, console.text, diag_log()) == []

    @pytest.mark.parametrize(
        "url",
        [
            "https://C5User:C5Pass@player.example:8443/e/C5Path?sig=C5Query&C5Bare#C5Frag",
            "https://player.example&sig=C5Query/e",
            "https://player.example:C5Pass/e",
        ],
        ids=["login", "parameter-in-host", "bad-port"],
    )
    @pytest.mark.parametrize("with_backup", [False, True])
    def test_a_refused_embed_is_skipped_without_a_request_or_a_leak(
        self, url, with_backup, site, transport, run_main, console, capsys, diag_log
    ):
        working = "https://playerb.example/e/22"
        site.series([_EP1])
        site.embed("11", html.escape(url))
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B] if with_backup else [_PLAYER_A])
        transport.route(working, "")
        with (
            patch("yt_dlp.YoutubeDL.YoutubeDL.extract_info", return_value={"url": "https://cdn.example/v.mp4"}) as extract_info,
            patch("alt_ani_cli.player.runner.play", return_value=MagicMock(rc=0, elapsed=5.0)) as play,
        ):
            result = run_main(["--url", SERIES_URL, "-e", "1"])

        assert result.code is None
        assert site.shown_ids == (["11", "22"] if with_backup else ["11"])
        assert [u for u in transport.urls if "shinden.pl" not in u] == ([working] if with_backup else [])
        assert [c.args[0] for c in extract_info.call_args_list] == ([working] if with_backup else [])
        assert play.called is with_backup
        assert [m for m in console.of("info") if m.startswith("Embed:")] == (["Embed: playerb.example"] if with_backup else [])
        log = diag_log()
        assert "reason=unexpected_iframe_src" in log and "host=player.example" not in log
        captured = capsys.readouterr()
        assert _leaked(captured.out, captured.err, console.text, log) == []


@pytest.mark.unit
class TestMainYtdlpError:
    @pytest.mark.parametrize(("status", "category"), [(200, "unsupported_host"), (403, "http_error")])
    @pytest.mark.parametrize("with_backup", [False, True])
    def test_terminal_and_log_give_the_reason_without_the_redirect_target(
        self, status, category, with_backup, site, transport, run_main, console, cli_paths, capsys, diag_log, leaked_markers
    ):
        embed, final_url = (
            "https://playera.example/e/11",
            "https://final-c5.example/PathC5b/LastC5b?sig=NamedC5b&BareC5b#FragC5b",
        )
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A, _PLAYER_B] if with_backup else [_PLAYER_A])
        transport.route(embed, "")
        transport.route("https://playerb.example/e/22", 'sources: [{file:"https://cdn.example/b.m3u8"}]')
        requested: list[str] = []

        def _urlopen(_self, req, *_args, **_kwargs):
            requested.append(req if isinstance(req, str) else req.url)
            page = io.BytesIO(b"<html><head><title>FreeC5b</title></head><body></body></html>")
            response = Response(page, final_url, {"Content-Type": "text/html"}, status=status, reason="ReasonC5b")
            if status >= 400:
                raise HTTPError(response)
            return response

        with (
            patch("yt_dlp.YoutubeDL.YoutubeDL.urlopen", _urlopen),
            patch("alt_ani_cli.player.runner.play", return_value=MagicMock(rc=0, elapsed=5.0)) as play,
        ):
            result = run_main(["--url", SERIES_URL, "-e", "1"])

        assert result.code is None
        assert requested == ([embed, final_url] if status == 200 else [embed])
        assert [c.args[0].url for c in play.call_args_list] == (["https://cdn.example/b.m3u8"] if with_backup else [])
        assert [entry.last_ep for entry in _watch_history(cli_paths)] == ([1.0] if with_backup else [])
        captured, log = capsys.readouterr(), diag_log()
        assert "host=playera.example ok=False" in log and f"fallback_category={category}" in log
        assert "Traceback" not in captured.out + captured.err + console.text + log
        assert leaked_markers(captured.out, captured.err, console.text, log) == []
        (warning,) = [text for text in console.of("warn") if MESSAGES["ytdlp"][category].format(status=status) in text]
        assert "playera.example" in warning


@pytest.mark.unit
@pytest.mark.loopback
class TestMainRealDownload:
    """Only the extractor is replaced."""

    def _download(self, state, site, run_main):
        site.series([_EP1])
        site.episode(_EP1, [_PLAYER_A])
        with (
            serve(state) as url,
            patch(
                "alt_ani_core.services.episode_session.extract.resolve",
                return_value=Stream(variants=(marked_variant(url),)),
            ),
        ):
            return run_main(["--url", SERIES_URL, "-d", "-e", "1"])

    @pytest.mark.parametrize("failures", [{}, {4: 503}], ids=["first-try", "after-a-retry"])
    def test_success(self, failures, site, run_main, console, cli_paths, capfd, diag_log, leaked_markers):
        body = random_body(300_000)
        state = ServerState(
            resources={REDIRECT_PATH: Resource(body)}, redirects={MARKED_PATH: REDIRECT_PATH}, get_failures=failures
        )
        assert self._download(state, site, run_main).code is None
        # each address is probed once before the media request
        assert state.gets == 4 + len(failures)
        saved = cli_paths.downloads_dir / "Fate - ep1.mp4"
        assert saved.read_bytes() == body
        assert console.of("success") == [CONTENT["download"]["saved"].format(path=saved)]
        (entry,) = SqliteHistory(cli_paths.history_db).download_entries()
        assert entry.episodes == {1.0}
        assert leaked_markers(*capfd.readouterr(), console.text, diag_log()) == []

    def test_final_error(self, site, run_main, console, cli_paths, capfd, diag_log, leaked_markers):
        state = ServerState(resources={MARKED_PATH: Resource(b"x")}, get_failures={1: 403})
        assert self._download(state, site, run_main).code == 1
        assert console.of("error") == [EXCEPTIONS_PL["download"]["failed"]]
        assert console.of("success") == []
        assert SqliteHistory(cli_paths.history_db).download_entries() == []
        out, err = capfd.readouterr()
        assert leaked_markers(out, err, console.text, diag_log()) == []
        assert out == "[error] HTTP 403\n"


class _FullDisk(io.StringIO):
    attempts = 0

    def write(self, _text: str) -> int:
        self.attempts += 1
        raise OSError(28, "No space left on device")


@pytest.mark.unit
class TestFailedDiagnosticsWrite:
    @pytest.mark.parametrize("raising", [True, False])
    def test_the_run_goes_on_and_stderr_repeats_only_safe_records(
        self, raising, marked_site, run_main, rich_output, actions, cli_paths, monkeypatch, capsys, leaked_markers
    ):
        full, configure = _FullDisk(), diagnostics.configure

        def configure_on_a_full_disk(directory):
            path = configure(directory)
            (handler,) = [h for h in diagnostics._logger.handlers if isinstance(h, logging.FileHandler)]
            handler.setStream(full).close()
            return path

        monkeypatch.setattr(diagnostics, "configure", configure_on_a_full_disk)
        monkeypatch.setattr(logging, "raiseExceptions", raising)

        result = run_main(["--url", SERIES_URL])

        out, err = capsys.readouterr()
        assert result.code is None
        actions.play.assert_called_once()
        assert [entry.series.title for entry in _watch_history(cli_paths)] == [_MARKED_TITLE]
        (log_file,) = cli_paths.diagnostics_dir.glob("session_*.log")
        assert log_file.read_bytes() == b""
        assert full.attempts >= 5
        # logging prints the record it could not write
        assert err.count("--- Logging error ---") == (full.attempts if raising else 0)
        assert ("title='Fate <redacted>'" in err) is raising
        assert leaked_markers(out, err, extra=("UrlC5g", "AuthC5g", "CookieC5g")) == []


@pytest.mark.unit
class TestMainTransportErrorOutsideXhr:
    def test_episode_page_timeout_exits_1_without_traceback(self, site, transport, run_main, console, capsys, actions):
        site.series([_EP1])
        transport.route(_EP1.url, TransportTimeout("timed out: https://shinden.pl/ep/1?token=SECRET"))

        result = run_main(["--url", SERIES_URL])

        assert result.code == 1
        assert "Traceback" not in capsys.readouterr().err
        (error,) = console.of("error")
        assert error.startswith("Błąd sieci:")
        assert "token=SECRET" not in console.text
        assert result.engine.closed
        assert all(session.closed for session in transport.sessions)


@pytest.mark.unit
class TestMainEndToEnd:
    def test_watch_run_records_history_in_sqlite_and_closes_the_engine(
        self, site, engine, actions, run_main, console, cli_paths, transport, diag_log
    ):
        result = run_main(["--url", SERIES_URL, "-e", "2"])

        assert result.code is None
        assert actions.play.call_args.kwargs["title"] == "Fate — Odcinek 2"
        (entry,) = _watch_history(cli_paths)
        assert (entry.series.id, entry.last_ep) == ("1", 2.0)
        assert "outcome=ok" in diag_log()
        assert result.engine.closed
        assert transport.sessions
        assert all(session.closed for session in transport.sessions)

    def test_download_run_records_history_and_renders_engine_events(self, site, engine, actions, run_main, console, cli_paths):
        result = run_main(["--url", SERIES_URL, "-d", "-e", "3"])

        assert result.code is None
        assert actions.download.call_args.args[3] == cli_paths.downloads_dir
        (entry,) = SqliteHistory(cli_paths.history_db).download_entries()
        assert entry.episodes == frozenset({3.0})
        assert _watch_history(cli_paths) == []
        assert "Embed: playera.example" in console.of("info")

    def test_continue_resumes_from_sqlite_history(self, site, engine, actions, run_main, cli_paths):
        SqliteHistory(cli_paths.history_db).record_watch(REF, 3.0)

        result = run_main(["-c"])

        assert result.code is None
        assert actions.play.call_args.kwargs["title"] == "Fate — Odcinek 4"
        assert [entry.last_ep for entry in _watch_history(cli_paths)] == [4.0]

    def test_continue_download_resumes_from_sqlite_history(self, site, engine, actions, run_main, cli_paths):
        store = SqliteHistory(cli_paths.history_db)
        store.record_download(REF, 1.0)
        store.record_download(REF, 2.0)

        result = run_main(["-c", "-d"])

        assert result.code is None
        assert actions.download.call_args.args[1].number == 3.0
        assert [entry.episodes for entry in store.download_entries()] == [frozenset({1.0, 2.0, 3.0})]
        actions.play.assert_not_called()

    def test_debug_run_prints_the_stream_and_records_nothing(self, site, engine, actions, run_main, cli_paths):
        with patch("alt_ani_cli.playback.print_debug") as mock_debug:
            result = run_main(["--url", SERIES_URL, "--debug"])

        assert result.code is None
        mock_debug.assert_called_once()
        actions.play.assert_not_called()
        assert _watch_history(cli_paths) == []

from dataclasses import replace
from unittest.mock import patch

import pytest

from alt_ani_cli.args import CliOptions
from alt_ani_cli.content import CONTENT, access_blocked_text
from alt_ani_cli.flow.handlers import HANDLERS
from alt_ani_cli.flow.state import BACK, Screen
from alt_ani_core.config import ExtractOptions
from alt_ani_core.errors import (
    AntiBotError,
    DownloadFailedError,
    FreshResolveLimitError,
    NoStreamError,
    SourcesExhaustedError,
)
from alt_ani_core.events import SourceAttemptFailed
from alt_ani_core.models import FallbackPolicy
from alt_ani_core.rules.health import HostState
from alt_ani_core.rules.pin import player_fingerprint
from alt_ani_core.testing import make_stream

from .support import (
    EMBED,
    EP1,
    EP2,
    PAGE_EP,
    PLAYER,
    PLAYER2,
    SERIES_REF,
    STREAM,
    STREAM_B,
    ResolveCall,
    http,
    in_turn,
    make_state,
    resolved_for,
    xhr_error,
)

_PROG = CONTENT["progress"]
_EXTRACT = "alt_ani_core.services.episode_session.extract.resolve"
_QUALITY_STREAM = make_stream(
    "https://cdn.example.com/v.m3u8", qualities={"720p": "https://cdn.example.com/720.m3u8"}, ext="m3u8"
)
_EXHAUSTED = SourcesExhaustedError("nothing worked")


def _resolve_state(players=(PLAYER, PLAYER2), **fields):
    defaults = dict(ref=SERIES_REF, targets=[EP1, EP2], ep_idx=0, players=list(players), chosen_player=players[0])
    return make_state(**(defaults | fields))


@pytest.mark.unit
class TestHandleResolveStream:
    def test_resolves_only_the_chosen_source(self):
        state = _resolve_state(options=CliOptions(cookies_file="c.txt", cookies_browser="firefox"))
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert state.session.resolve_calls == [
            ResolveCall(
                chosen=PLAYER,
                candidates=(),
                policy=FallbackPolicy.SINGLE,
                options=ExtractOptions(cookies_file="c.txt", cookies_browser="firefox"),
                force_fresh=False,
            )
        ]
        assert state.resolved == resolved_for(PLAYER)

    def test_labelled_stream_asks_for_quality(self):
        state = _resolve_state()
        state.session.resolve_script = _QUALITY_STREAM
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.QUALITY_PICK
        assert state.resolved.stream is _QUALITY_STREAM

    def test_cached_quality_skips_the_quality_menu(self):
        state = _resolve_state(quality="720p")
        state.session.resolve_script = _QUALITY_STREAM
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK

    def test_exhausted_source_is_marked_failed_and_another_is_offered(self):
        state = _resolve_state()
        state.session.resolve_script = _EXHAUSTED
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK
        assert state.failed_ids == {PLAYER.online_id}
        assert state.ep_idx == 0
        assert state.resolved is None
        mock_warn.assert_not_called()

    @pytest.mark.parametrize("action", [None, "play"])
    def test_menu_waits_for_the_last_source_even_with_equal_names(self, action):
        twin = replace(PLAYER2, player=PLAYER.player)
        state = _resolve_state(players=(PLAYER, twin), episode_action=action, resolved=resolved_for(PLAYER))
        state.session.resolve_script = _EXHAUSTED
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK
            state.chosen_player = twin
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.SOURCES_EXHAUSTED
        assert state.failed_ids == {PLAYER.online_id, twin.online_id}
        assert state.ep_idx == 0
        assert state.resolved is None
        mock_warn.assert_not_called()

    @pytest.mark.parametrize(
        "fields",
        [
            {"options": CliOptions(download=True)},
            {"options": CliOptions(debug=True)},
            {"episode_action": "download"},
            {"episode_action": "debug"},
            {"episode_action": "download", "resume_mode": "download"},
        ],
        ids=["download-flag", "debug-flag", "download", "debug", "download-resume"],
    )
    def test_last_source_exhausted_skips_the_episode_unless_watching(self, fields):
        state = _resolve_state(players=(PLAYER,), **fields)
        state.session.resolve_script = _EXHAUSTED
        with patch("alt_ani_cli.ui.progress.warn") as mock_warn:
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1
        mock_warn.assert_called_once_with(_PROG["no_player_worked"].format(number=1.0))

    def test_success_while_watching_unmarks_only_the_chosen_source(self):
        ids = {PLAYER.online_id, PLAYER2.online_id}
        state = _resolve_state(failed_ids=set(ids), expired_ids=set(ids))
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert state.failed_ids == {PLAYER2.online_id}
        assert state.expired_ids == ids

    @pytest.mark.parametrize(
        "fields",
        [
            {"options": CliOptions(download=True)},
            {"options": CliOptions(debug=True)},
            {"episode_action": "download"},
            {"episode_action": "debug"},
        ],
        ids=["download-flag", "debug-flag", "download", "debug"],
    )
    def test_success_keeps_the_failure_mark_unless_watching(self, fields):
        state = _resolve_state(failed_ids={PLAYER.online_id}, **fields)
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert state.failed_ids == {PLAYER.online_id}

    def test_without_episode_or_player_is_a_programming_error(self):
        with pytest.raises(AssertionError):
            HANDLERS[Screen.RESOLVE_STREAM](_resolve_state(chosen_player=None))
        with pytest.raises(AssertionError):
            HANDLERS[Screen.RESOLVE_STREAM](make_state(chosen_player=PLAYER))


@pytest.mark.unit
class TestResolveExpiredSource:
    """A source whose stream resolved but then failed to download gets a fresh embed when picked again."""

    def test_download_failure_marks_the_source_expired(self):
        state = _resolve_state(resolved=resolved_for(PLAYER), episode_action="download")
        with (
            patch("alt_ani_cli.flow.handlers.download.run", side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
        ):
            assert HANDLERS[Screen.RUN_ACTION](state) is Screen.PLAYER_PICK
        assert state.expired_ids == {PLAYER.online_id}

    def test_picking_an_expired_source_forces_a_fresh_resolve(self):
        state = _resolve_state(expired_ids={PLAYER.online_id})
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert [(c.chosen, c.policy, c.force_fresh) for c in state.session.resolve_calls] == [
            (PLAYER, FallbackPolicy.SINGLE, True)
        ]

    def test_other_sources_are_resolved_normally(self):
        state = _resolve_state(chosen_player=PLAYER2, expired_ids={PLAYER.online_id})
        HANDLERS[Screen.RESOLVE_STREAM](state)
        assert [c.force_fresh for c in state.session.resolve_calls] == [False]

    def test_fresh_resolve_limit_falls_back_to_a_normal_resolve(self):
        state = _resolve_state(expired_ids={PLAYER.online_id})
        state.session.resolve_script = [FreshResolveLimitError("limit"), STREAM_B]
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert [c.force_fresh for c in state.session.resolve_calls] == [True, False]
        assert state.resolved.stream is STREAM_B

    def test_exhausted_fresh_resolve_fails_the_source_without_a_second_try(self):
        state = _resolve_state(expired_ids={PLAYER.online_id})
        state.session.resolve_script = [_EXHAUSTED]
        assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK
        assert len(state.session.resolve_calls) == 1
        assert state.failed_ids == {PLAYER.online_id}

    def test_dispatch_forgets_expired_sources(self):
        state = _resolve_state(expired_ids={PLAYER.online_id})
        state.engine.open_episode.side_effect = None
        state.engine.open_episode.return_value = state.session
        state.session.sources = (PLAYER, PLAYER2)
        assert HANDLERS[Screen.EPISODE_DISPATCH](state) is Screen.PLAYER_PICK
        assert state.expired_ids == set()

    def test_repick_after_download_failure_requests_a_new_embed(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER, episode_action="download")
        shinden.player(
            PLAYER, show=in_turn('<iframe src="https://host.example/e/old">', '<iframe src="https://host.example/e/new">')
        )
        with (
            patch(_EXTRACT, return_value=STREAM) as mock_extract,
            patch("alt_ani_cli.flow.handlers.download.run", side_effect=DownloadFailedError("x")),
            patch("alt_ani_cli.ui.progress.error"),
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
            assert HANDLERS[Screen.RUN_ACTION](state) is Screen.PLAYER_PICK
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id] * 2
        assert [c.args[0] for c in mock_extract.call_args_list] == ["https://host.example/e/old", "https://host.example/e/new"]
        assert state.resolved.embed.url == "https://host.example/e/new"


@pytest.mark.unit
class TestResolveStreamEmbedCache:
    def _primed_state(self, open_state, shinden, show):
        state = open_state(players=(PLAYER,), chosen_player=PLAYER)
        shinden.player(PLAYER, show=show)
        assert state.session.probe_hosts([PLAYER]) is None
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id]
        return state

    def test_cached_embed_skips_resolve(self, open_state, shinden):
        state = self._primed_state(open_state, shinden, f'<iframe src="{EMBED.url}">')
        with patch(_EXTRACT, return_value=STREAM) as mock_extract:
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id]
        assert mock_extract.call_args[0][0] == EMBED.url
        assert result is Screen.ACTION_PICK
        assert state.resolved.stream is STREAM
        assert state.resolved.embed == EMBED

    def test_repicking_a_resolved_player_requests_player_load_once(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER)
        with (
            patch(_EXTRACT, return_value=STREAM) as mock_extract,
            patch("alt_ani_cli.ui.menus.select_player_once", return_value=("pick", PLAYER)),
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
            assert HANDLERS[Screen.PLAYER_PICK](state) is Screen.RESOLVE_STREAM
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id]
        assert shinden.xhr_ids("player_show") == [PLAYER.online_id]
        assert mock_extract.call_count == 2

    def test_expired_cached_embed_falls_back_to_fresh_resolve(self, open_state, shinden):
        fresh_url = "https://kerapoxy.cc/e/new"
        show = in_turn(f'<iframe src="{EMBED.url}">', f'<iframe src="{fresh_url}">')
        state = self._primed_state(open_state, shinden, show)
        with patch(_EXTRACT, side_effect=[NoStreamError("expired"), STREAM]) as mock_extract:
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id] * 2
        assert mock_extract.call_count == 2
        assert mock_extract.call_args[0][0] == fresh_url
        assert result is Screen.ACTION_PICK
        assert state.resolved.embed.url == fresh_url


@pytest.mark.unit
class TestResolveStreamFailureRecordsHost:
    """A player whose embed resolved but whose extraction failed should still surface its host."""

    def test_extraction_failure_records_host_from_resolved_embed(self, open_state, shinden, sink):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, embed="https://playmate.to/e/xyz")
        with (
            patch(_EXTRACT, side_effect=NoStreamError("dead")),
            patch("alt_ani_cli.ui.progress.warn"),
        ):
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert result is Screen.PLAYER_PICK
        assert PLAYER.online_id in state.failed_ids
        source = state.session.known_sources[PLAYER.online_id]
        assert (source.host, source.embed_url) == ("playmate.to", "https://playmate.to/e/xyz")
        assert [event.player for event in sink.of(SourceAttemptFailed)] == [PLAYER.player]

    def test_antibot_error_leaves_host_unknown(self, open_state):
        state = open_state(chosen_player=PLAYER)
        with (
            patch("alt_ani_core.shinden.api.resolve_embed", side_effect=AntiBotError("blocked")),
            patch("alt_ani_cli.ui.progress.warn"),
        ):
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert result is Screen.PLAYER_PICK
        assert PLAYER.online_id in state.failed_ids
        assert PLAYER.online_id not in state.session.known_sources


@pytest.mark.unit
class TestResolveStreamNeverReorders:
    """order() is an auto-mode, noninteractive-only concern — the interactive picker must never trigger it."""

    def test_health_order_is_never_called(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER2)
        shinden.player(PLAYER2)
        with (
            patch(_EXTRACT, side_effect=NoStreamError("dead")),
            patch("alt_ani_core.rules.health.ResolverHealth.order") as mock_order,
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK

        mock_order.assert_not_called()
        assert shinden.xhr_ids("player_load") == [PLAYER2.online_id]

    def test_known_bad_host_is_still_tried_when_picked(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER)
        with (
            patch("alt_ani_core.rules.health.ResolverHealth.should_defer", return_value=True),
            patch(_EXTRACT, return_value=STREAM) as mock_extract,
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        mock_extract.assert_called_once()


@pytest.mark.unit
class TestSourcesExhausted:
    def _run(self, choice, **fields):
        fields = dict(targets=[PAGE_EP, EP2], pinned_player=player_fingerprint(PLAYER)) | fields
        state = _resolve_state(**fields)
        with (
            patch("alt_ani_cli.ui.menus.select_sources_exhausted_action", return_value=choice) as mock_menu,
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
        ):
            result = HANDLERS[Screen.SOURCES_EXHAUSTED](state)
        mock_warn.assert_called_once_with(_PROG["sources_exhausted"].format(number=state.targets[0].number))
        return state, result, mock_menu

    @pytest.mark.parametrize(
        ("choice", "opened"),
        [("episodes", []), (None, []), ("browser", [PAGE_EP.url])],
        ids=["default", "esc", "browser"],
    )
    def test_leaving_ends_the_queue(self, browser_open, choice, opened):
        state, result, _ = self._run(choice)
        assert result is BACK
        assert state.pinned_player is None
        assert state.ep_idx == 0
        assert [call.args[0] for call in browser_open.call_args_list] == opened
        assert state.completed_eps == set()
        assert state.engine.history.watch_calls == []

    def test_skip_keeps_the_queue_settings(self, browser_open):
        state, result, _ = self._run("skip", episode_action="play", quality="720p")
        assert result is Screen.EPISODE_DISPATCH
        assert state.ep_idx == 1
        assert state.pinned_player == player_fingerprint(PLAYER)
        assert (state.episode_action, state.quality) == ("play", "720p")
        browser_open.assert_not_called()

    @pytest.mark.parametrize(("targets", "offered"), [([PAGE_EP, EP2], True), ([PAGE_EP], False)])
    def test_skip_is_offered_only_with_a_next_target(self, targets, offered):
        _, _, mock_menu = self._run(None, targets=targets)
        mock_menu.assert_called_once_with(offer_skip=offered)


_TURNSTILE = '{"error": {"code": "turnstile", "message": "SERVER TEXT"}}'


@pytest.mark.unit
class TestResolveStreamAccessBlocked:
    @pytest.mark.parametrize(
        ("load", "cause"),
        [
            (http(403, _TURNSTILE), "HTTP 403, kod: turnstile"),
            (http(200, _TURNSTILE), "kod: turnstile"),
            (http(429, headers={"Retry-After": "60"}), "HTTP 429"),
        ],
        ids=["403-turnstile", "200-turnstile", "429"],
    )
    def test_refused_player_load_is_the_only_api_call(self, open_state, shinden, sink, browser_open, load, cause):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=load)
        with (
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
            patch("alt_ani_cli.ui.progress.error") as mock_error,
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACCESS_BLOCKED
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id]
        assert shinden.xhr_ids("player_show") == []
        assert state.failed_ids == set()
        assert state.resolved is None
        assert state.reload_pending is False
        assert sink.of(SourceAttemptFailed) == []
        mock_error.assert_called_once()
        mock_warn.assert_not_called()
        text = mock_error.call_args.args[0]
        assert f"(odcinek 1, {cause})" in text
        assert ("60 s" in text) is ("429" in cause)
        assert "SERVER TEXT" not in text and "auth=" not in text
        browser_open.assert_not_called()

    @pytest.mark.parametrize("stage", ["load", "show"])
    def test_unknown_server_code_is_not_shown(self, open_state, shinden, stage):
        state = open_state(chosen_player=PLAYER)
        body = '{"error": {"code": "OpaqueC5g_X9.a-7", "message": "HiddenMessageC5g"}}'
        shinden.player(PLAYER, **{stage: http(429, body, headers={"Retry-After": "120"})})
        with patch("alt_ani_cli.ui.progress.error") as mock_error:
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACCESS_BLOCKED
        text = mock_error.call_args.args[0]
        assert "C5g" not in text
        assert "(odcinek 1, HTTP 429)" in text and "120 s" in text

    def test_hand_built_error_is_shown_without_its_code(self):
        text = access_blocked_text(1, xhr_error(http_status=403, api_code="OpaqueC5g"))
        assert "C5g" not in text and "HTTP 403" in text

    def test_refused_player_show_sends_no_further_xhr(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, show=http(403, _TURNSTILE))
        with patch("alt_ani_cli.ui.progress.error"):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACCESS_BLOCKED
        assert shinden.xhr_ids("player_load") == shinden.xhr_ids("player_show") == [PLAYER.online_id]
        assert state.failed_ids == set()

    def test_refusal_after_an_expired_embed_does_not_lower_the_host_rating(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=in_turn("0", http(403, _TURNSTILE)))
        with patch(_EXTRACT, side_effect=[STREAM, NoStreamError("expired")]), patch("alt_ani_cli.ui.progress.error"):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
            before = state.engine.health.state("filemoon.sx")
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACCESS_BLOCKED
        assert before is not HostState.UNKNOWN
        assert state.engine.health.state("filemoon.sx") is before

    @pytest.mark.parametrize("retry_after", [None, 0])
    def test_no_wait_is_suggested_without_a_deadline(self, retry_after):
        text = access_blocked_text(6.5, xhr_error(http_status=429, retry_after=retry_after))
        assert "(odcinek 6.5, HTTP 429)" in text
        assert "odczekanie" not in text

    @pytest.mark.parametrize("choice", ["episodes", None], ids=["default", "esc"])
    def test_going_back_leaves_the_queue_without_requests(self, open_state, shinden, browser_open, choice):
        state = open_state(targets=(EP1, EP2), chosen_player=PLAYER, pinned_player=player_fingerprint(PLAYER))
        sent = len(shinden.transport.requests)
        with patch("alt_ani_cli.ui.menus.select_access_blocked_action", return_value=choice):
            assert HANDLERS[Screen.ACCESS_BLOCKED](state) is BACK
        assert state.pinned_player is None
        assert state.ep_idx == 0
        assert len(shinden.transport.requests) == sent
        browser_open.assert_not_called()

    def test_browser_choice_opens_the_episode_page_and_leaves_the_queue(self, browser_open):
        state = _resolve_state(targets=[PAGE_EP, EP2], pinned_player=player_fingerprint(PLAYER))
        with patch("alt_ani_cli.ui.menus.select_access_blocked_action", return_value="browser"):
            assert HANDLERS[Screen.ACCESS_BLOCKED](state) is BACK
        browser_open.assert_called_once_with(PAGE_EP.url)
        assert state.pinned_player is None
        assert state.ep_idx == 0
        assert state.completed_eps == set()
        assert state.engine.history.watch_calls == []

    def test_block_is_not_persisted_and_a_repicked_episode_resolves(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER, episodes=[EP1])
        shinden.player(PLAYER, load=in_turn(http(429), "0"))
        with (
            patch(_EXTRACT, return_value=STREAM),
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.menus.select_access_blocked_action", return_value=None),
            patch("alt_ani_cli.ui.menus.select_episodes", return_value=[EP1]),
            patch(
                "alt_ani_cli.ui.menus.select_player_once", side_effect=lambda players, **kw: ("pick", players[0])
            ) as mock_pick,
        ):
            for screen, expected in (
                (Screen.RESOLVE_STREAM, Screen.ACCESS_BLOCKED),
                (Screen.ACCESS_BLOCKED, BACK),
                (Screen.EPISODES_PICK, Screen.EPISODE_DISPATCH),
                (Screen.EPISODE_DISPATCH, Screen.PLAYER_PICK),
                (Screen.PLAYER_PICK, Screen.RESOLVE_STREAM),
                (Screen.RESOLVE_STREAM, Screen.ACTION_PICK),
            ):
                assert HANDLERS[screen](state) is expected, f"wrong transition from {screen.name}"
        assert mock_pick.call_args.kwargs["failed"] == set()
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id] * 2
        assert state.resolved.stream is STREAM


@pytest.mark.unit
class TestResolveStreamXhrStop:
    def test_unavailable_service_returns_to_player_pick_without_marking_player_failed(self, open_state, shinden, sink):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=http(503))
        with (
            patch("alt_ani_cli.ui.progress.warn"),
            patch("alt_ani_cli.ui.progress.error") as mock_error,
        ):
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert result is Screen.PLAYER_PICK
        assert state.failed_ids == set()
        assert state.resolved is None
        assert state.reload_pending is False
        mock_error.assert_called_once()
        assert sink.of(SourceAttemptFailed) == []
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id]

    def test_outage_is_not_persisted_and_manual_retry_resolves_again(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=in_turn(http(503), "0"))
        with (
            patch(_EXTRACT, return_value=STREAM),
            patch("alt_ani_cli.ui.progress.error"),
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.ACTION_PICK
        assert shinden.xhr_ids("player_load") == [PLAYER.online_id] * 2
        assert state.resolved.stream is STREAM

    def test_player_local_xhr_failure_keeps_existing_failed_player_flow(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=http(404))
        with patch("alt_ani_cli.ui.progress.error") as mock_error:
            result = HANDLERS[Screen.RESOLVE_STREAM](state)
        assert result is Screen.PLAYER_PICK
        assert state.failed_ids == {PLAYER.online_id}
        mock_error.assert_not_called()

    def test_interactive_session_survives_an_outage(self, open_state, shinden):
        state = open_state(chosen_player=PLAYER)
        shinden.player(PLAYER, load=http(503))
        with (
            patch("alt_ani_cli.ui.progress.error"),
            patch("alt_ani_cli.ui.progress.warn") as mock_warn,
            patch("alt_ani_cli.ui.menus.select_player_once", return_value=("back", None)) as mock_pick,
        ):
            assert HANDLERS[Screen.RESOLVE_STREAM](state) is Screen.PLAYER_PICK
            assert HANDLERS[Screen.PLAYER_PICK](state) is BACK
        # the picker must not claim the chosen player itself failed
        mock_warn.assert_not_called()
        assert mock_pick.call_args.kwargs["failed"] == set()


@pytest.mark.unit
class TestHandleQualityPick:
    def test_esc_returns_player_pick_and_resets_quality(self):
        state = make_state(resolved=resolved_for(PLAYER, _QUALITY_STREAM), quality="1080p")
        with patch("alt_ani_cli.ui.menus.select_quality", return_value=None):
            result = HANDLERS[Screen.QUALITY_PICK](state)
        assert result is Screen.PLAYER_PICK
        assert state.quality is None

    def test_pick_caches_quality(self):
        state = make_state(resolved=resolved_for(PLAYER, _QUALITY_STREAM))
        with patch("alt_ani_cli.ui.menus.select_quality", return_value="720p") as mock_quality:
            result = HANDLERS[Screen.QUALITY_PICK](state)
        mock_quality.assert_called_once_with(("720p",))
        assert result is Screen.ACTION_PICK
        assert state.quality == "720p"


@pytest.mark.unit
class TestHandleActionPick:
    def test_esc_resets_action_and_returns_player_pick(self):
        state = make_state(resolved=resolved_for(PLAYER, STREAM))
        with patch("alt_ani_cli.ui.menus.select_action", return_value=None):
            result = HANDLERS[Screen.ACTION_PICK](state)
        assert result is Screen.PLAYER_PICK
        assert state.episode_action is None

    def test_esc_returns_quality_pick_when_qualities_present(self):
        state = make_state(resolved=resolved_for(PLAYER, _QUALITY_STREAM))
        with patch("alt_ani_cli.ui.menus.select_action", return_value=None):
            result = HANDLERS[Screen.ACTION_PICK](state)
        assert result is Screen.QUALITY_PICK

    @pytest.mark.parametrize("action", ["play", "download", "debug"])
    def test_picked_action_is_cached(self, action):
        state = make_state(resolved=resolved_for(PLAYER, STREAM))
        with patch("alt_ani_cli.ui.menus.select_action", return_value=action):
            assert HANDLERS[Screen.ACTION_PICK](state) is Screen.RUN_ACTION
        assert state.episode_action == action

    def test_cached_action_skips_menu(self):
        state = make_state(episode_action="play")
        with patch("alt_ani_cli.ui.menus.select_action") as mock_act:
            result = HANDLERS[Screen.ACTION_PICK](state)
        mock_act.assert_not_called()
        assert result is Screen.RUN_ACTION

    def test_args_download_skips_menu(self):
        state = make_state(options=CliOptions(download=True))
        with patch("alt_ani_cli.ui.menus.select_action") as mock_act:
            result = HANDLERS[Screen.ACTION_PICK](state)
        mock_act.assert_not_called()
        assert result is Screen.RUN_ACTION
        assert state.episode_action == "download"

    def test_args_debug_skips_menu(self):
        state = make_state(options=CliOptions(debug=True))
        with patch("alt_ani_cli.ui.menus.select_action") as mock_act:
            result = HANDLERS[Screen.ACTION_PICK](state)
        mock_act.assert_not_called()
        assert result is Screen.RUN_ACTION
        assert state.episode_action == "debug"

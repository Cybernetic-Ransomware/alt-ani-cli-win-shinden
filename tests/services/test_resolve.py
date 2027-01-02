import base64
import errno
import io
import logging
import traceback
from dataclasses import replace
from http import HTTPStatus
from unittest.mock import MagicMock, call

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError

from alt_ani_core import diagnostics, extract
from alt_ani_core.cancel import CancelToken
from alt_ani_core.config import AccessConfig, ExtractOptions
from alt_ani_core.errors import (
    AntiBotError,
    NoStreamError,
    OperationCancelled,
    ShindenXhrError,
    SourcesExhaustedError,
    StaleSessionError,
)
from alt_ani_core.events import (
    EmbedResolved,
    ExtractorFallback,
    HostDeferred,
    HostDropped,
    HostLastResort,
    PhaseFinished,
    PhaseStarted,
    SourceAttemptFailed,
)
from alt_ani_core.extract.common import ExtractError
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import EmbedURL, ExtractionFailure, FallbackPolicy, PlayerEntry, ResolvedStream
from alt_ani_core.rules.health import HostState, Signal
from alt_ani_core.testing import FakeResponse, make_stream

from .support import embed_host, embed_url, iframe, is_show, online_id_of, page_requests, xhr_calls

SINGLE = FallbackPolicy.SINGLE
WALK = FallbackPolicy.WALK

_PLAYER = PlayerEntry(online_id="123", player="Default", lang_audio="pl", lang_subs="pl")
_BACKUP = PlayerEntry(online_id="456", player="Backup", lang_audio="pl", lang_subs="pl")
_EMBED = EmbedURL(url="https://vidawra.cc/e/abc123", referer="https://shinden.pl/")
_PLAYER_A = PlayerEntry(online_id="a1", player="PlayerA", lang_audio="pl", lang_subs="pl")
_PLAYER_B = PlayerEntry(online_id="b1", player="PlayerB", lang_audio="pl", lang_subs="pl")
_EMBED_HOST_A = EmbedURL(url="https://hosta.example/e/a1", referer="https://shinden.pl/")
_EMBED_HOST_B = EmbedURL(url="https://hostb.example/e/b1", referer="https://shinden.pl/")
_EMBED_X_A = EmbedURL(url="https://hostx.example/e/a1", referer="https://shinden.pl/")
_EMBED_X_B = EmbedURL(url="https://hostx.example/e/b1", referer="https://shinden.pl/")


class _FullDisk(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.refused: list[str] = []

    def write(self, text: str) -> int:
        if "event=resolve_result" in text and "ok=False" in text:
            self.refused.append(text)
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(text)


def _no_stream(message: str = "all extractors failed", **failure) -> NoStreamError:
    err = NoStreamError(message)
    if failure:
        err.failure = ExtractionFailure(**failure)
    return err


def _embeds(mapping: dict[str, EmbedURL]):
    def _side_effect(_client, online_id, **_kwargs):
        return mapping[online_id]

    return _side_effect


def _extract_by_url(outcomes: dict[str, object]):
    def _side_effect(url, _referer, **_kwargs):
        outcome = outcomes[url]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return _side_effect


def _resolved_ids(embed_seam) -> list[str]:
    return [c.args[1] for c in embed_seam.call_args_list]


def _prime_cache(session, embed_seam, player: PlayerEntry, embed: EmbedURL) -> None:
    embed_seam.return_value = embed
    assert session.probe_hosts([player]) is None
    embed_seam.reset_mock(return_value=True, side_effect=True)


def _xhr(**fields) -> ShindenXhrError:
    defaults = dict(stage="player_load", category="http_error", reason="http_status")
    return ShindenXhrError("xhr failed", **(defaults | fields))


@pytest.fixture
def session(opened, embed_seam, extract_seam, diag):
    return opened()[1]


@pytest.fixture
def engine(make_engine, session):
    return session._engine


@pytest.mark.unit
class TestResolveDiagnostics:
    def test_success_returns_stream_source_and_embed_and_records_ok_result(self, session, embed_seam, extract_seam, diag):
        stream = make_stream()
        embed_seam.return_value = _EMBED
        extract_seam.return_value = stream

        resolved = session.resolve(_PLAYER)

        assert resolved == ResolvedStream(stream=stream, source=_PLAYER, embed=_EMBED)
        assert resolved.stream is stream and resolved.embed is _EMBED
        diag.resolve_result.assert_called_once()
        args, kwargs = diag.resolve_result.call_args
        assert args[0] == "vidawra.cc"
        assert args[1] is True
        assert args[2] is None
        assert kwargs == {
            "used_fallback": False,
            "fallback_layer": None,
            "xhr_backend": "new_xhr",
            "token_refreshed": False,
            "xhr_fallback": None,
        }

    def test_seams_get_the_session_state_and_extract_options(self, session, engine, embed_seam, extract_seam):
        embed_seam.return_value = _EMBED
        options = ExtractOptions(cookies_file="cookies.txt")

        session.resolve(_PLAYER, options=options)

        assert embed_seam.call_args.args[1] == _PLAYER.online_id
        assert embed_seam.call_args.kwargs["min_sleep_seconds"] == engine.config.antibot_delay_sec
        assert embed_seam.call_args.kwargs["xhr"].episode_url == session.episode.url
        assert extract_seam.call_args.args == (_EMBED.url, _EMBED.referer)
        assert extract_seam.call_args.kwargs["options"] is options

    def test_extractor_failure_forwards_layer_category_status_and_fallback(self, session, embed_seam, extract_seam, diag):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = _no_stream(
            layer="jwplayer",
            category="http_error",
            http_status=403,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="timeout",
            fallback_http_status=None,
        )

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER)

        diag.resolve_result.assert_called_once()
        args, kwargs = diag.resolve_result.call_args
        assert args[0] == "vidawra.cc"
        assert args[1] is False
        assert args[2] == "NoStreamError"
        assert kwargs["layer"] == "jwplayer"
        assert kwargs["category"] == "http_error"
        assert kwargs["http_status"] == 403
        assert kwargs["used_fallback"] is True
        assert kwargs["fallback_layer"] == "ytdlp"
        assert kwargs["fallback_category"] == "timeout"
        assert kwargs["fallback_http_status"] is None
        assert kwargs["xhr_backend"] == "new_xhr"

    def test_untagged_exception_forwards_none_fields(self, session, embed_seam, extract_seam, diag):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = NoStreamError("boom")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        _, kwargs = diag.resolve_result.call_args
        assert kwargs["layer"] is None
        assert kwargs["category"] is None
        assert kwargs["http_status"] is None
        assert kwargs["used_fallback"] is None
        assert kwargs["fallback_layer"] is None
        assert kwargs["fallback_category"] is None

    def test_antibot_error_from_embed_resolution_tags_shinden_layer(self, session, embed_seam, extract_seam, diag):
        embed_seam.side_effect = AntiBotError("guest token expired")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        args, kwargs = diag.resolve_result.call_args
        assert args[0] is None
        assert args[2] == "AntiBotError"
        assert kwargs["layer"] == "shinden_api"
        assert kwargs["category"] == "anti_bot"
        extract_seam.assert_not_called()


def _via_fallback(outcome: object):
    def _extract(_url, _referer, *, on_fallback, **_kwargs):
        on_fallback("extractor_fallback", "host.example", "HTTP 403")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return _extract


def _direct(_url, _referer, **_kwargs):
    return make_stream()


def _in_turn(*extractors):
    pending = iter(extractors)
    return lambda *args, **kwargs: next(pending)(*args, **kwargs)


def _fallback_fields(diag) -> list[tuple]:
    return [(c.args[1], c.kwargs["used_fallback"], c.kwargs["fallback_layer"]) for c in diag.resolve_result.call_args_list]


@pytest.mark.unit
class TestSuccessfulFallbackDiagnostics:
    def test_fallback_success_is_marked_and_host_health_keeps_the_host_family(self, session, embed_seam, extract_seam, diag):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = _via_fallback(make_stream())

        session.resolve(_PLAYER)

        assert _fallback_fields(diag) == [(True, True, "ytdlp")]
        assert diag.host_health.call_args.kwargs["resolver"] == "vidara"

    @pytest.mark.parametrize(
        ("refreshed", "expected"),
        [(_direct, (True, False, None)), (_via_fallback(make_stream()), (True, True, "ytdlp"))],
        ids=["direct", "fallback"],
    )
    def test_refreshed_embed_reports_only_its_own_extraction(
        self, session, embed_seam, extract_seam, diag, refreshed, expected
    ):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = _in_turn(_via_fallback(NoStreamError("stale")), refreshed)

        session.resolve(_PLAYER)

        assert _fallback_fields(diag) == [expected]

    def test_deferred_candidate_reports_its_own_fallback(self, session, engine, embed_seam, extract_seam, diag):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B})
        failed = _no_stream(layer="custom", category="http_error", http_status=403)
        extract_seam.side_effect = _in_turn(MagicMock(side_effect=failed), _via_fallback(make_stream()))

        session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert _fallback_fields(diag) == [(False, False, None), (True, True, "ytdlp")]

    def test_ytdlp_as_the_first_extractor_is_not_a_fallback(self, opened, embed_seam, diag, monkeypatch):
        monkeypatch.setitem(extract.HOST_RULES, "hosta.example", extract.HostRule("ytdlp"))
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", lambda *_args: make_stream())
        embed_seam.return_value = _EMBED_HOST_A

        opened()[1].resolve(_PLAYER_A)

        assert _fallback_fields(diag) == [(True, False, None)]
        assert diag.host_health.call_args.kwargs["resolver"] == "ytdlp"


@pytest.mark.unit
class TestSourcesExhausted:
    def test_single_lists_the_one_attempt(self, session, embed_seam, extract_seam):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = NoStreamError("boom")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER, candidates=[_PLAYER, _BACKUP])

        err = exc_info.value
        assert [(a.source, a.host, a.error) for a in err.attempts] == [(_PLAYER, "vidawra.cc", "NoStreamError")]
        assert err.code == "episode.sources_exhausted"
        assert err.params == {"number": 1.0}
        assert _resolved_ids(embed_seam) == [_PLAYER.online_id]

    def test_walk_lists_every_attempt_in_order_with_unknown_host_for_embed_failures(self, session, embed_seam, extract_seam):
        embed_seam.side_effect = [AntiBotError("blocked"), _EMBED]
        extract_seam.side_effect = NoStreamError("boom")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_BACKUP, candidates=[_PLAYER, _BACKUP], policy=WALK)

        assert [(a.source, a.host, a.error) for a in exc_info.value.attempts] == [
            (_BACKUP, None, "AntiBotError"),
            (_PLAYER, "vidawra.cc", "NoStreamError"),
        ]

    def test_walk_starts_with_the_chosen_source_and_tries_it_once(self, session, embed_seam, extract_seam):
        embed_seam.side_effect = AntiBotError("blocked")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER_B, candidates=[_PLAYER, _PLAYER_B, _BACKUP], policy=WALK)

        assert _resolved_ids(embed_seam) == ["b1", "123", "456"]

    def test_walk_stops_at_the_first_source_that_works(self, session, embed_seam, extract_seam):
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B, "123": _EMBED})
        stream_b = make_stream("https://cdn.example/b.mp4")
        extract_seam.side_effect = _extract_by_url({_EMBED_HOST_A.url: NoStreamError("a failed"), _EMBED_HOST_B.url: stream_b})

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B, _PLAYER], policy=WALK)

        assert (resolved.stream, resolved.source, resolved.embed) == (stream_b, _PLAYER_B, _EMBED_HOST_B)
        assert _resolved_ids(embed_seam) == ["a1", "b1"]


@pytest.mark.unit
class TestHealthRecording:
    def test_success_records_health_and_emits_host_health(self, session, engine, embed_seam, diag):
        embed_seam.return_value = _EMBED

        session.resolve(_PLAYER)

        assert engine.health.state("vidawra.cc") == HostState.HEALTHY
        diag.resolve_result.assert_called_once()
        diag.host_health.assert_called_once()
        _, kwargs = diag.host_health.call_args
        assert kwargs["host"] == "vidawra.cc"
        assert kwargs["from_state"] == "unknown"
        assert kwargs["to_state"] == "healthy"
        assert kwargs["signal"] == "success"
        assert kwargs["online_id"] == _PLAYER.online_id
        assert kwargs["category"] is None
        assert kwargs["http_status"] is None
        assert kwargs["resolver"] == "vidara"
        assert kwargs["evidence_expired"] is False

    def test_no_stream_error_classifies_and_emits_host_health(self, session, engine, embed_seam, extract_seam, diag):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = _no_stream(layer="jwplayer", category="http_error", http_status=403)

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        assert engine.health.state("vidawra.cc") == HostState.DEGRADED
        diag.resolve_result.assert_called_once()
        diag.host_health.assert_called_once()
        _, kwargs = diag.host_health.call_args
        assert kwargs["to_state"] == "degraded"
        assert kwargs["signal"] == "soft"
        assert kwargs["category"] == "http_error"
        assert kwargs["http_status"] == 403
        assert kwargs["resolver"] == "vidara"

    def test_antibot_error_does_not_mutate_or_emit_health(self, session, engine, embed_seam, diag):
        embed_seam.side_effect = AntiBotError("guest token expired")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        diag.host_health.assert_not_called()
        assert engine.health.state("vidawra.cc") == HostState.UNKNOWN
        _, kwargs = diag.resolve_result.call_args
        assert kwargs["layer"] == "shinden_api"
        assert kwargs["category"] == "anti_bot"

    def test_single_still_attempts_when_host_already_marked_unavailable(self, session, engine, embed_seam, extract_seam, diag):
        """A person's pick is only observed by health, never gated."""
        engine.health.record("vidawra.cc", "other-online-id", Signal.HARD)
        assert engine.health.state("vidawra.cc") == HostState.UNAVAILABLE
        embed_seam.return_value = _EMBED

        resolved = session.resolve(_PLAYER)

        extract_seam.assert_called_once()
        assert resolved.stream is extract_seam.return_value
        assert resolved.embed is _EMBED
        diag.health_defer.assert_not_called()

    def test_walk_emits_player_selected_before_each_candidate(self, session, embed_seam, diag):
        embed_seam.side_effect = AntiBotError("blocked")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER, candidates=[_PLAYER, _BACKUP], policy=WALK)

        assert diag.player_selected.call_args_list == [
            call(_PLAYER.online_id, _PLAYER.player, None),
            call(_BACKUP.online_id, _BACKUP.player, None),
        ]

    def test_single_does_not_emit_player_selected(self, session, embed_seam, diag):
        embed_seam.side_effect = AntiBotError("blocked")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        diag.player_selected.assert_not_called()


@pytest.mark.unit
class TestDeferAndLastResort:
    """WALK defers a candidate whose host is already UNAVAILABLE; the last-resort pass retries it once."""

    def test_deferred_host_skips_extraction_while_alternative_succeeds(
        self, session, engine, embed_seam, extract_seam, diag, sink
    ):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        assert engine.health.should_defer("hosta.example") is True
        stream_b = make_stream("https://cdn.example/b.mp4")
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B})
        extract_seam.side_effect = _extract_by_url({_EMBED_HOST_B.url: stream_b})

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert resolved.stream is stream_b
        assert resolved.embed is _EMBED_HOST_B
        assert resolved.source is _PLAYER_B
        # host A's embed is resolved; only its extraction is skipped
        assert _resolved_ids(embed_seam) == ["a1", "b1"]
        extract_seam.assert_called_once()
        assert extract_seam.call_args.args[0] == _EMBED_HOST_B.url
        diag.health_defer.assert_called_once()
        _, kwargs = diag.health_defer.call_args
        assert kwargs["action"] == "deferred"
        assert kwargs["host"] == "hosta.example"
        assert kwargs["online_id"] == "a1"
        assert kwargs["player"] == "PlayerA"
        assert kwargs["state"] == "unavailable"
        assert [c.args[0] for c in diag.resolve_result.call_args_list] == ["hostb.example"]
        assert sink.of(HostDeferred) == [HostDeferred(host="hosta.example")]
        assert sink.of(HostLastResort) == []

    def test_last_resort_retries_deferred_candidate_on_the_same_embed(
        self, session, engine, embed_seam, extract_seam, diag, sink
    ):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        stream_a = make_stream("https://cdn.example/a.mp4")
        exc_b = _no_stream("b failed", layer="custom", category="http_error", http_status=403)
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B})
        extract_seam.side_effect = _extract_by_url({_EMBED_HOST_B.url: exc_b, _EMBED_HOST_A.url: stream_a})

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert resolved.stream is stream_a
        assert resolved.embed is _EMBED_HOST_A
        assert resolved.source is _PLAYER_A
        assert _resolved_ids(embed_seam).count("a1") == 1
        assert [c.kwargs["action"] for c in diag.health_defer.call_args_list] == ["deferred", "retry"]
        assert [c.args[0] for c in diag.player_selected.call_args_list] == ["a1", "b1", "a1"]
        assert [c.args[0] for c in diag.resolve_result.call_args_list] == ["hostb.example", "hosta.example"]
        assert sink.of(HostLastResort) == [HostLastResort(host="hosta.example")]

    def test_second_deferred_candidate_dropped_when_host_still_unavailable_after_retry(
        self, session, engine, embed_seam, extract_seam, diag, sink
    ):
        engine.health.record("hostx.example", "seed", Signal.HARD)
        embed_seam.side_effect = _embeds({"a1": _EMBED_X_A, "b1": _EMBED_X_B})
        extract_seam.side_effect = _no_stream(
            "still down", layer="custom", category="network_error", used_fallback=True, fallback_category="network_error"
        )

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert [c.kwargs["action"] for c in diag.health_defer.call_args_list] == ["deferred", "deferred", "retry", "dropped"]
        # only the real retry on A; B was dropped, not extracted
        assert diag.resolve_result.call_count == 1
        extract_seam.assert_called_once()
        assert [a.source for a in exc_info.value.attempts] == [_PLAYER_A]
        assert sink.of(HostDropped) == [HostDropped(host="hostx.example")]

    def test_second_deferred_candidate_attempted_normally_once_host_recovers(
        self, session, engine, embed_seam, extract_seam, diag, sink
    ):
        engine.health.record("hostx.example", "seed", Signal.HARD)
        stream_b = make_stream("https://cdn.example/b.mp4")
        exc_a = _no_stream("gone", layer="custom", category="http_error", http_status=404)
        embed_seam.side_effect = _embeds({"a1": _EMBED_X_A, "b1": _EMBED_X_B})
        extract_seam.side_effect = _extract_by_url({_EMBED_X_A.url: exc_a, _EMBED_X_B.url: stream_b})

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert resolved.stream is stream_b
        assert resolved.embed is _EMBED_X_B
        assert [c.kwargs["action"] for c in diag.health_defer.call_args_list] == ["deferred", "deferred", "retry", "retry"]
        assert diag.resolve_result.call_count == 2
        assert sink.of(HostDropped) == []

    def test_single_never_defers_even_when_host_unavailable(self, session, engine, embed_seam, extract_seam, diag, sink):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        embed_seam.return_value = _EMBED_HOST_A

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B])

        extract_seam.assert_called_once()
        diag.health_defer.assert_not_called()
        assert sink.of(HostDeferred) == []
        assert resolved.stream is extract_seam.return_value

    def test_walk_without_health_evidence_never_defers(self, session, embed_seam, extract_seam, diag):
        embed_seam.return_value = _EMBED_HOST_A

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        extract_seam.assert_called_once()
        diag.health_defer.assert_not_called()
        assert resolved.source is _PLAYER_A

    def test_unsupported_host_is_never_deferred(self, session, engine, embed_seam, extract_seam, diag):
        engine.health.record("unsupported.example", "seed", Signal.UNSUPPORTED)
        assert engine.health.should_defer("unsupported.example") is False
        embed_seam.return_value = EmbedURL(url="https://unsupported.example/e/a1", referer="https://shinden.pl/")
        extract_seam.side_effect = _no_stream("unsupported host", layer="unsupported", category="unsupported_host")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER_A, candidates=[_PLAYER_A], policy=WALK)

        extract_seam.assert_called_once()
        diag.health_defer.assert_not_called()
        diag.resolve_result.assert_called_once()


@pytest.fixture
def learn_label(engine) -> MagicMock:
    engine.health.learn_label = MagicMock(wraps=engine.health.learn_label)
    return engine.health.learn_label


@pytest.mark.unit
class TestLearnLabel:
    """learn_label runs on every real host discovery: before should_defer, never in the last-resort pass."""

    def test_called_with_host_before_extraction(self, session, embed_seam, extract_seam, learn_label):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = lambda *_a, **_k: (learn_label.assert_called_once(), make_stream())[1]

        session.resolve(_PLAYER)

        learn_label.assert_called_once_with(_PLAYER.player, "vidawra.cc")

    def test_called_on_cache_hit(self, session, embed_seam, learn_label):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)

        session.resolve(_PLAYER)

        embed_seam.assert_not_called()
        learn_label.assert_called_once_with(_PLAYER.player, "vidawra.cc")

    def test_called_before_should_defer_for_deferred_candidate(self, session, engine, embed_seam, extract_seam, learn_label):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B})

        session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert call(_PLAYER_A.player, "hosta.example") in learn_label.call_args_list

    def test_not_called_again_in_last_resort_retry(self, session, engine, embed_seam, extract_seam, learn_label):
        engine.health.record("hosta.example", "seed", Signal.HARD)
        exc_b = _no_stream("b failed", layer="custom", category="http_error", http_status=403)
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": _EMBED_HOST_B})
        extract_seam.side_effect = _extract_by_url({_EMBED_HOST_B.url: exc_b, _EMBED_HOST_A.url: make_stream()})

        session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert learn_label.call_args_list == [
            call(_PLAYER_A.player, "hosta.example"),
            call(_PLAYER_B.player, "hostb.example"),
        ]

    def test_stale_cache_refresh_relearns_new_host_when_it_differs(self, session, embed_seam, extract_seam, learn_label):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        embed_seam.return_value = EmbedURL(url="https://otherhost.example/e/123", referer="https://shinden.pl/")
        extract_seam.side_effect = [NoStreamError("stale token"), make_stream()]

        session.resolve(_PLAYER)

        assert learn_label.call_args_list == [
            call(_PLAYER.player, "vidawra.cc"),
            call(_PLAYER.player, "otherhost.example"),
        ]


@pytest.mark.unit
class TestEmbedCache:
    def test_cache_hit_skips_the_xhr_and_the_antibot_phase(self, session, embed_seam, extract_seam, sink):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        sink.events.clear()

        resolved = session.resolve(_PLAYER)

        embed_seam.assert_not_called()
        assert resolved.embed is _EMBED
        assert extract_seam.call_args.args[0] == _EMBED.url
        assert sink.of(PhaseStarted) == [] and sink.of(PhaseFinished) == []

    def test_fresh_resolve_is_wrapped_in_the_antibot_phase_and_cached(self, session, embed_seam, sink):
        embed_seam.return_value = _EMBED

        session.resolve(_PLAYER)
        session.resolve(_PLAYER)

        embed_seam.assert_called_once()
        assert sink.of(PhaseStarted) == [PhaseStarted(phase="antibot_delay")]
        assert sink.of(PhaseFinished) == [PhaseFinished(phase="antibot_delay")]
        assert session.known_sources[_PLAYER.online_id].embed_url == _EMBED.url

    def test_stale_cached_embed_gets_exactly_one_fresh_resolve(self, session, embed_seam, extract_seam, diag):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        fresh = EmbedURL(url="https://vidawra.cc/e/fresh", referer="https://shinden.pl/")
        stream = make_stream()
        embed_seam.return_value = fresh
        extract_seam.side_effect = [NoStreamError("stale token"), stream]

        resolved = session.resolve(_PLAYER)

        embed_seam.assert_called_once()
        assert [c.args[0] for c in extract_seam.call_args_list] == [_EMBED.url, fresh.url]
        assert (resolved.stream, resolved.embed) == (stream, fresh)
        assert session.known_sources[_PLAYER.online_id].embed_url == fresh.url
        # the stale attempt is not a failure of its own: one result for the source
        assert [c.args[1] for c in diag.resolve_result.call_args_list] == [True]

    def test_fresh_embed_failing_too_is_not_resolved_a_second_time(self, session, embed_seam, extract_seam, diag):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        embed_seam.return_value = EmbedURL(url="https://vidawra.cc/e/fresh", referer="https://shinden.pl/")
        extract_seam.side_effect = NoStreamError("dead")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER)

        embed_seam.assert_called_once()
        assert extract_seam.call_count == 2
        assert len(exc_info.value.attempts) == 1
        assert [c.args[1] for c in diag.resolve_result.call_args_list] == [False]

    def test_fresh_embed_failure_is_not_classified_by_the_stale_one(self, opened, transport, embed_seam, diag, monkeypatch):
        page = "<html><head><title>Sample</title></head><body></body></html>"
        stale, fresh = _EMBED_X_A, _EMBED_X_B
        transport.route(stale.url, page)
        transport.route(fresh.url, page)
        requested: list[str] = []

        def _urlopen(_self, req, *_args, **_kwargs):
            url = req if isinstance(req, str) else req.url
            requested.append(url)
            if url == stale.url:
                raise HTTPError(Response(io.BytesIO(b""), url, {}, status=404))
            return Response(io.BytesIO(page.encode()), url, {"Content-Type": "text/html; charset=utf-8"}, status=200)

        monkeypatch.setattr(YoutubeDL, "urlopen", _urlopen)
        session = opened()[1]
        _prime_cache(session, embed_seam, _PLAYER, stale)
        embed_seam.return_value = fresh

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER)

        embed_seam.assert_called_once()
        assert [url for url in transport.urls if "hostx.example" in url] == [stale.url, fresh.url]
        assert requested == [stale.url, fresh.url]
        assert len(exc_info.value.attempts) == 1
        diag.resolve_result.assert_called_once()
        kwargs = diag.resolve_result.call_args.kwargs
        assert (kwargs["layer"], kwargs["category"], kwargs["http_status"]) == ("jwplayer", "parser_drift", None)
        assert (kwargs["fallback_layer"], kwargs["fallback_category"], kwargs["fallback_http_status"]) == (
            "ytdlp",
            "unsupported_host",
            None,
        )
        assert diag.host_health.call_args.kwargs["signal"] == "soft"

    def test_failure_on_a_freshly_resolved_embed_is_not_retried(self, session, embed_seam, extract_seam):
        embed_seam.return_value = _EMBED
        extract_seam.side_effect = NoStreamError("dead")

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER)

        embed_seam.assert_called_once()
        extract_seam.assert_called_once()


@pytest.mark.unit
class TestRefusedApiStreamUrl:
    @pytest.mark.parametrize(
        ("embed_url", "api", "body"),
        [
            (
                "https://vidara.to/e/a1",
                "https://vidara.to/",
                '{"streaming_url": "https://cdn.example:PORT_SECRET/v.m3u8?t=QUERY_SECRET"}',
            ),
            (
                "https://flyf.lat/embed/a1",
                "https://api.flyfile.app/",
                '{"url": "https://cdn.example/PATH_SECRET?t=QUERY_SECRET", "token": "TOKEN_SECRET"}',
            ),
            (
                "https://flyf.lat/embed/a1",
                "https://api.flyfile.app/",
                '{"url": "https://cdn.example/PATH_SECRET", "token": ["TOKEN_SECRET"]}',
            ),
        ],
        ids=["vidara", "flyf-base", "flyf-token"],
    )
    def test_walk_moves_on_and_only_the_working_host_is_healthy(
        self, opened, transport, embed_seam, diag, sink, monkeypatch, embed_url, api, body
    ):
        host_a = embed_url.split("/")[2]
        embed_a = EmbedURL(url=embed_url, referer="https://shinden.pl/")
        embed_b = EmbedURL(url="https://playmate.to/embed/b1", referer="https://shinden.pl/")
        engine, session = opened()
        embed_seam.side_effect = _embeds({"a1": embed_a, "b1": embed_b})
        transport.route(api, body)
        transport.route("https://playmate.to/", '{"sx": "https://cdn.example/hls/b/master.txt"}')
        ytdlp = MagicMock(side_effect=ExtractError("Unsupported URL", "unsupported_host"))
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", ytdlp)

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert (resolved.source, resolved.stream.default.url) == (_PLAYER_B, "https://cdn.example/hls/b/master.txt")
        assert [c.args[0] for c in ytdlp.call_args_list] == [embed_a.url]
        assert engine.health.state(host_a) == HostState.UNKNOWN
        assert engine.health.state("playmate.to") == HostState.HEALTHY
        assert [(c.kwargs["host"], c.kwargs["to_state"]) for c in diag.host_health.call_args_list] == [
            ("playmate.to", "healthy")
        ]
        first, second = diag.resolve_result.call_args_list
        assert (first.args[:3], second.args[:3]) == (
            (host_a, False, "NoStreamError"),
            ("playmate.to", True, None),
        )
        names = ("layer", "category", "used_fallback", "fallback_layer", "fallback_category")
        assert [first.kwargs[name] for name in names] == ["custom", "no_stream_url", True, "ytdlp", "unsupported_host"]
        assert "SECRET" not in repr(diag.resolve_result.call_args_list) + repr(sink.events)


@pytest.mark.unit
class TestRefusedNativeStreamUrl:
    @pytest.mark.parametrize(
        ("host", "replies", "category", "state"),
        [
            ("dood.la", ["$.get('/pass_md5/1/abc')", "BODY_SECRET"], "no_stream_url", HostState.UNKNOWN),
            (
                "mp4upload.com",
                [f'{{"file": "{base64.b64encode(b"https://cdn.example:PORT_SECRET/v.mp4").decode()}"}}'],
                "parser_drift",
                HostState.DEGRADED,
            ),
        ],
        ids=["dood", "mp4upload"],
    )
    def test_refused_address_never_makes_the_host_healthy(
        self, opened, transport, embed_seam, diag, sink, monkeypatch, host, replies, category, state
    ):
        engine, session = opened()
        embed_seam.return_value = EmbedURL(url=f"https://{host}/e/a1", referer="https://shinden.pl/")
        pending = iter(replies)
        transport.route(f"https://{host}/", lambda _request: next(pending))
        ytdlp = MagicMock(side_effect=ExtractError("Unsupported URL", "unsupported_host"))
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", ytdlp)

        with pytest.raises(SourcesExhaustedError):
            session.resolve(_PLAYER_A)

        assert next(pending, None) is None
        ytdlp.assert_called_once()
        assert engine.health.state(host) == state
        (result,) = diag.resolve_result.call_args_list
        assert result.args[:3] == (host, False, "NoStreamError")
        assert (result.kwargs["category"], result.kwargs["fallback_category"]) == (category, "unsupported_host")
        assert "SECRET" not in repr(result) + repr(sink.events)


@pytest.mark.unit
class TestRefusedYtdlpStreamUrl:
    _URL_A = "https://www.cda.pl/video/a1"
    _INFO = {
        "url": "https://cdn.example:PORT_SECRET/PATH_SECRET.mp4?t=QUERY_SECRET#FRAGMENT_SECRET",
        "formats": [{"url": "https://USER_SECRET:PASS_SECRET@cdn.example/v.mp4", "height": 720}],
    }
    _GOOD_INFO = {"url": "https://cdn.example/v.mp4"}

    @pytest.fixture
    def extract_info(self, monkeypatch):
        mock = MagicMock(name="extract_info", return_value=self._INFO)
        monkeypatch.setattr(YoutubeDL, "extract_info", mock)
        return mock

    @pytest.fixture
    def embeds(self, embed_seam, transport):
        embed_a = EmbedURL(url=self._URL_A, referer="https://shinden.pl/")
        embed_b = EmbedURL(url="https://playmate.to/embed/b1", referer="https://shinden.pl/")
        embed_seam.side_effect = _embeds({"a1": embed_a, "b1": embed_b})
        transport.route("https://playmate.to/", '{"sx": "https://cdn.example/hls/b/master.txt"}')
        return embed_seam

    def test_walk_moves_on_and_only_the_working_host_is_healthy(self, opened, extract_info, embeds, diag_events, sink):
        engine, session = opened()

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert (resolved.source, resolved.stream.default.url) == (_PLAYER_B, "https://cdn.example/hls/b/master.txt")
        assert _resolved_ids(embeds) == ["a1", "b1"]
        extract_info.assert_called_once()
        assert engine.health.state("cda.pl") is HostState.UNKNOWN
        assert engine.health.state("playmate.to") is HostState.HEALTHY
        assert [(f["host"], f["to_state"]) for e, f in diag_events if e == "host_health"] == [("playmate.to", "healthy")]
        first, second = [fields for event, fields in diag_events if event == "resolve_result"]
        assert (first["host"], first["ok"], second["host"], second["ok"]) == ("cda.pl", False, "playmate.to", True)
        assert (first["layer"], first["category"], first["used_fallback"]) == ("ytdlp", "no_stream_url", False)
        assert [e.player for e in sink.of(SourceAttemptFailed)] == ["PlayerA"]
        assert "SECRET" not in repr(diag_events) + repr(sink.events)

    def test_single_exhausts_a_fresh_embed_after_one_attempt(self, opened, extract_info, embeds, sink, tmp_path):
        session = opened()[1]
        log = diagnostics.configure(tmp_path / "diag")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=SINGLE)

        assert [(a.source, a.error) for a in exc_info.value.attempts] == [(_PLAYER_A, "NoStreamError")]
        assert _resolved_ids(embeds) == ["a1"]
        extract_info.assert_called_once()
        written = log.read_text(encoding="utf-8")
        assert "host=cda.pl ok=False" in written
        shown = written + repr(sink.events) + repr(exc_info.value) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown

    def test_remembered_embed_is_refreshed_once(self, opened, extract_info, embeds, diag):
        session = opened()[1]
        assert session.probe_hosts([_PLAYER_A]) is None
        embeds.reset_mock()
        extract_info.side_effect = [self._INFO, self._GOOD_INFO]

        resolved = session.resolve(_PLAYER_A)

        assert resolved.stream.default.url == self._GOOD_INFO["url"]
        assert _resolved_ids(embeds) == ["a1"]
        assert extract_info.call_count == 2
        assert [c.args[1] for c in diag.resolve_result.call_args_list] == [True]

    def test_deferred_candidate_fails_its_last_resort_without_becoming_healthy(
        self, opened, transport, extract_info, embeds, sink
    ):
        engine, session = opened()
        engine.health.record("cda.pl", "seed", Signal.HARD)
        transport.route("https://playmate.to/", "{}")
        extract_info.side_effect = [ExtractError("Unsupported URL", "unsupported_host"), self._INFO]

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert [a.source for a in exc_info.value.attempts] == [_PLAYER_B, _PLAYER_A]
        assert len(sink.of(HostLastResort)) == 1
        assert extract_info.call_count == 2
        assert engine.health.state("cda.pl") is HostState.UNKNOWN


@pytest.mark.unit
class TestRefusedDispatchedStream:
    _STREAM = make_stream(
        qualities={
            "480p": "https://cdn.example/480.mp4",
            "1080p": "https://USER_SECRET:PASS_SECRET@cdn.example/1080.mp4?t=QUERY_SECRET",
        }
    )

    @pytest.fixture
    def ytdlp(self, embed_seam, transport, monkeypatch):
        embed_a = EmbedURL(url="https://hosta.example/e/a1", referer="https://shinden.pl/")
        embed_b = EmbedURL(url="https://playmate.to/embed/b1", referer="https://shinden.pl/")
        embed_seam.side_effect = _embeds({"a1": embed_a, "b1": embed_b})
        transport.route("https://playmate.to/", '{"sx": "https://cdn.example/hls/b/master.txt"}')
        monkeypatch.setitem(extract.HOST_RULES, "hosta.example", extract.HostRule("custom", lambda *_args: self._STREAM))
        mock = MagicMock(name="ytdlp")
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", mock)
        return mock

    def test_walk_moves_on_when_only_a_secondary_variant_is_refused(self, opened, ytdlp, diag_events, sink):
        ytdlp.side_effect = ExtractError("Unsupported URL", "unsupported_host")
        engine, session = opened()

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert (resolved.source, resolved.stream.default.url) == (_PLAYER_B, "https://cdn.example/hls/b/master.txt")
        ytdlp.assert_called_once()
        assert engine.health.state("hosta.example") is HostState.UNKNOWN
        assert [(f["host"], f["to_state"]) for e, f in diag_events if e == "host_health"] == [("playmate.to", "healthy")]
        first, second = [fields for event, fields in diag_events if event == "resolve_result"]
        assert (first["host"], first["ok"], second["host"], second["ok"]) == ("hosta.example", False, "playmate.to", True)
        assert (first["layer"], first["category"], first["fallback_category"]) == (
            "custom",
            "no_stream_url",
            "unsupported_host",
        )
        assert "SECRET" not in repr(diag_events) + repr(sink.events)

    def test_working_fallback_is_a_success_of_the_same_source(self, opened, ytdlp, diag_events):
        ytdlp.return_value = make_stream()
        engine, session = opened()

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert (resolved.source, resolved.stream) == (_PLAYER_A, ytdlp.return_value)
        assert engine.health.state("hosta.example") is HostState.HEALTHY
        (result,) = [fields for event, fields in diag_events if event == "resolve_result"]
        assert (result["ok"], result["used_fallback"]) == (True, True)


@pytest.mark.unit
class TestRedaction:
    def test_events_show_the_embed_host_while_the_extractor_gets_the_real_url(self, session, embed_seam, extract_seam, sink):
        embed_seam.return_value = EmbedURL(url="https://vidawra.cc/e/abc123?t=EMBED_SECRET", referer="https://shinden.pl/")
        extract_seam.side_effect = NoStreamError("all extractors failed: https://cdn.example/master.m3u8?token=SECRET")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER)

        assert sink.of(EmbedResolved) == [EmbedResolved(redacted_url="vidawra.cc")]
        failed = sink.of(SourceAttemptFailed)
        assert len(failed) == 1
        assert (failed[0].player, failed[0].episode) == ("Default", 1.0)
        assert "cdn.example/master.m3u8?token=<redacted>" in failed[0].redacted_text
        assert "SECRET" not in repr(sink.events)
        assert "SECRET" not in repr(exc_info.value) + str(exc_info.value) + repr(exc_info.value.attempts)
        assert extract_seam.call_args.args[0] == "https://vidawra.cc/e/abc123?t=EMBED_SECRET"

    def test_embed_secrets_stay_out_of_events_and_the_log_on_failure_and_success(
        self, opened, transport, embed_seam, sink, tmp_path, monkeypatch
    ):
        tail = "{host}:8443/e/SECRET?sig=SECRET&SECRET#SECRET"
        embed_a, embed_b = (
            EmbedURL(url="https://" + tail.format(host=host), referer="https://shinden.pl/")
            for host in ("www.hosta.example", "hostb.example")
        )
        _engine, session = opened()
        embed_seam.side_effect = _embeds({"a1": embed_a, "b1": embed_b})
        transport.route(embed_a.url, "")
        transport.route(embed_b.url, "")
        extract_info = MagicMock(side_effect=[{}, {"url": "https://cdn.example/v.mp4"}])
        monkeypatch.setattr(YoutubeDL, "extract_info", extract_info)
        log = diagnostics.configure(tmp_path / "diag")

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert (resolved.source, resolved.embed) == (_PLAYER_B, embed_b)
        assert [c.args[0] for c in extract_info.call_args_list] == [embed_a.url, embed_b.url]
        assert [e.redacted_url for e in sink.of(EmbedResolved)] == ["www.hosta.example", "hostb.example"]
        assert [(e.kind, e.host) for e in sink.of(ExtractorFallback)] == [
            ("jwplayer_fallback", "www.hosta.example"),
            ("jwplayer_fallback", "hostb.example"),
        ]
        (failed,) = sink.of(SourceAttemptFailed)
        assert "www.hosta.example" in failed.redacted_text
        written = log.read_text(encoding="utf-8")
        assert "host=hosta.example ok=False" in written and "host=hostb.example ok=True" in written
        shown = (written + repr(sink.events)).lower()
        assert [s for s in ("secret", "hosta.example:8443", "hostb.example:8443") if s in shown] == []

    def test_refreshed_embed_is_reported_by_its_own_host(self, session, embed_seam, extract_seam, sink):
        stale = EmbedURL(url="https://hosta.example/e/STALE_SECRET?STALE_SECRET", referer="https://shinden.pl/")
        fresh = EmbedURL(url="https://hostb.example/e/FRESH_SECRET#FRESH_SECRET", referer="https://shinden.pl/")
        _prime_cache(session, embed_seam, _PLAYER, stale)
        embed_seam.return_value = fresh
        extract_seam.side_effect = [NoStreamError("stale"), make_stream()]

        assert session.resolve(_PLAYER).embed == fresh

        assert sink.of(EmbedResolved) == [
            EmbedResolved(redacted_url="hosta.example"),
            EmbedResolved(redacted_url="hostb.example"),
        ]
        assert [c.args[0] for c in extract_seam.call_args_list] == [stale.url, fresh.url]
        assert "SECRET" not in repr(sink.events)

    def test_a_redirect_target_stays_out_of_errors_events_and_the_log(
        self, opened, transport, embed_seam, sink, tmp_path, monkeypatch
    ):
        _engine, session = opened()
        embed_seam.return_value = _EMBED_X_A
        final_url = "https://other.example/end/PATHSECRET?BARESECRET&sig=NAMEDSECRET"
        transport.route(_EMBED_X_A.url, FakeResponse("denied", 403, final_url=final_url))
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", MagicMock(side_effect=ValueError("no formats")))
        log = diagnostics.configure(tmp_path / "diag")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER)

        written = log.read_text(encoding="utf-8")
        assert "host=hostx.example ok=False" in written and "http_status=403" in written
        shown = written + repr(sink.events) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown
        assert "other.example" not in shown

    @pytest.mark.parametrize(("status", "category"), [(200, "unsupported_host"), (403, "http_error")])
    @pytest.mark.parametrize("policy", [SINGLE, WALK])
    def test_a_ytdlp_redirect_target_stays_out_of_errors_events_and_the_log(
        self, opened, transport, embed_seam, sink, tmp_path, monkeypatch, leaked_markers, status, category, policy
    ):
        final_url = "https://final-c5.example/PathC5b/LastC5b?sig=NamedC5b&BareC5b#FragC5b"
        requested: list[str] = []

        def _urlopen(_self, req, *_args, **_kwargs):
            requested.append(req if isinstance(req, str) else req.url)
            page = io.BytesIO(b"<html><head><title>FreeC5b</title></head><body></body></html>")
            response = Response(page, final_url, {"Content-Type": "text/html"}, status=status, reason="ReasonC5b")
            if status >= 400:
                raise HTTPError(response)
            return response

        monkeypatch.setattr(YoutubeDL, "urlopen", _urlopen)
        engine, session = opened()
        embed_b = EmbedURL(url="https://playmate.to/embed/b1", referer="https://shinden.pl/")
        embed_seam.side_effect = _embeds({"a1": _EMBED_HOST_A, "b1": embed_b})
        transport.route(_EMBED_HOST_A.url, "")
        transport.route("https://playmate.to/", '{"sx": "https://cdn.example/hls/b/master.txt"}')
        log = diagnostics.configure(tmp_path / "diag")
        error = None

        if policy is WALK:
            resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)
            assert (resolved.source, resolved.stream.default.url) == (_PLAYER_B, "https://cdn.example/hls/b/master.txt")
            assert engine.health.state("playmate.to") is HostState.HEALTHY
        else:
            with pytest.raises(SourcesExhaustedError) as exc_info:
                session.resolve(_PLAYER_A)
            error = exc_info.value
            assert [(a.source, a.error) for a in error.attempts] == [(_PLAYER_A, "NoStreamError")]

        assert requested == ([_EMBED_HOST_A.url, final_url] if status == 200 else [_EMBED_HOST_A.url])
        assert engine.health.state("hosta.example") is HostState.DEGRADED
        hosts = ["hosta.example", "playmate.to"] if policy is WALK else ["hosta.example"]
        assert [e.redacted_url for e in sink.of(EmbedResolved)] == hosts
        (notice,) = sink.of(ExtractorFallback)
        assert (notice.kind, notice.host) == ("jwplayer_fallback", "hosta.example")
        (failed,) = sink.of(SourceAttemptFailed)
        written = log.read_text(encoding="utf-8")
        (result,) = [line for line in written.splitlines() if "event=resolve_result" in line and "ok=False" in line]
        fields = {"host=hosta.example", "layer=jwplayer", "category=parser_drift", f"fallback_category={category}"}
        assert fields <= set(result.split())
        assert ("fallback_http_status=403" in result) is (status == 403)
        assert leaked_markers(error, written, sink.events) == []
        assert MESSAGES["ytdlp"][category].format(status=status) in failed.redacted_text

    def test_a_category_invented_by_a_foreign_error_stays_out_of_events_and_the_log(
        self, opened, transport, embed_seam, sink, tmp_path, monkeypatch, leaked_markers
    ):
        foreign = RuntimeError("foreign")
        foreign.category = "PathC5b"
        monkeypatch.setattr(extract.ytdlp_resolver, "resolve", MagicMock(side_effect=foreign))
        session = opened()[1]
        embed_seam.return_value = _EMBED_HOST_A
        transport.route(_EMBED_HOST_A.url, "")
        log = diagnostics.configure(tmp_path / "diag")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER_A)

        written = log.read_text(encoding="utf-8")
        (result,) = [line for line in written.splitlines() if "event=resolve_result" in line]
        assert leaked_markers(exc_info.value, written, sink.events) == []
        assert {"layer=jwplayer", "category=parser_drift", "fallback_layer=ytdlp", "fallback_category=unknown"} <= set(
            result.split()
        )
        (failed,) = sink.of(SourceAttemptFailed)
        assert MESSAGES["ytdlp"]["unknown"] in failed.redacted_text

    def test_a_failed_log_write_does_not_print_the_embed_with_the_error_chain(
        self, opened, transport, embed_seam, sink, tmp_path, monkeypatch, capsys, leaked_markers
    ):
        embed_seam.return_value = EmbedURL(
            url="https://streamwish.com:8443/e/EmbedPathC5b?sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b",
            referer="https://shinden.pl/",
        )
        transport.route("https://streamwish.com:8443/", "")
        extract_info = MagicMock(return_value={})
        monkeypatch.setattr(YoutubeDL, "extract_info", extract_info)
        monkeypatch.setattr(logging, "raiseExceptions", True)
        session = opened()[1]
        log = diagnostics.configure(tmp_path / "diag")
        disk = _FullDisk()
        handler = logging.StreamHandler(disk)
        diagnostics._logger.addHandler(handler)
        try:
            with pytest.raises(SourcesExhaustedError) as exc_info:
                session.resolve(_PLAYER, policy=SINGLE)
        finally:
            diagnostics._logger.removeHandler(handler)
            handler.close()

        stderr, written = capsys.readouterr().err, log.read_text(encoding="utf-8")
        assert len(disk.refused) == 1
        assert "--- Logging error ---" in stderr and "OSError" in stderr
        assert "ExtractError: jwplayer" in stderr and "NoStreamError" in stderr
        assert leaked_markers(stderr, exc_info.value, written, sink.events) == []
        assert "streamwish.com:8443" not in stderr + written + repr(sink.events)
        native_text = MESSAGES["jwplayer"]["no_video_url"]
        assert f"ExtractError: {native_text}\n" in stderr

        extract_info.assert_called_once_with(embed_seam.return_value.url, download=False)
        (result,) = [line for line in written.splitlines() if "event=resolve_result" in line]
        fields = {"ok=False", "layer=jwplayer", "category=parser_drift", "fallback_layer=ytdlp"}
        assert fields | {"fallback_category=no_stream_url"} <= set(result.split())
        assert sink.of(EmbedResolved) == [EmbedResolved(redacted_url="streamwish.com")]
        assert sink.of(ExtractorFallback) == [
            ExtractorFallback(kind="extractor_fallback", host="streamwish.com", redacted_text=f"ExtractError: {native_text}")
        ]
        (failed,) = sink.of(SourceAttemptFailed)
        assert failed.redacted_text == MESSAGES["extract"]["all_failed"].format(host="streamwish.com")

    def test_extractor_fallback_notice_is_forwarded_as_an_event(self, session, embed_seam, extract_seam, sink):
        embed_seam.return_value = _EMBED

        def _extract(_url, _referer, *, on_fallback, **_kwargs):
            on_fallback("extractor_fallback", "vidawra.cc", "HTTP 403")
            return make_stream()

        extract_seam.side_effect = _extract

        session.resolve(_PLAYER)

        assert sink.of(ExtractorFallback) == [
            ExtractorFallback(kind="extractor_fallback", host="vidawra.cc", redacted_text="HTTP 403")
        ]


_REFUSED_SRC = {
    "login": "https://SECRET:SECRET@hosta.example:8443/SECRET?SECRET#SECRET",
    "parameter-in-host": "https://hosta.example&amp;sig=SECRET/e",
    "bad-port": "https://hosta.example:SECRET/e",
    "broken-ipv6": "https://[::1/SECRET",
}


@pytest.mark.unit
class TestTrailingDotHost:
    @pytest.mark.parametrize("hosts", [("WWW.vidara.to.:8443", "vidara.to"), ("vidara.to", "www.vidara.to.")])
    def test_both_spellings_share_one_health_state(self, session, engine, embed_seam, extract_seam, diag, sink, hosts):
        first, second = (EmbedURL(url=f"https://{host}/e/1", referer="https://shinden.pl/") for host in hosts)
        embed_seam.side_effect = _embeds({"a1": first, "b1": second})
        dead = _no_stream(
            layer="custom",
            category="network_error",
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="network_error",
        )
        extract_seam.side_effect = [dead, make_stream()]

        resolved = session.resolve(_PLAYER_A, candidates=[_PLAYER_A, _PLAYER_B], policy=WALK)

        assert resolved.embed == second
        assert [c.args[0] for c in extract_seam.call_args_list] == [first.url, second.url]
        assert sink.of(HostDeferred) == [HostDeferred(host="vidara.to")]
        assert set(engine.health._hosts) == {"vidara.to"}
        assert {(c.kwargs["host"], c.kwargs["resolver"]) for c in diag.host_health.call_args_list} == {("vidara.to", "vidara")}


@pytest.mark.unit
class TestRefusedIframe:
    """The iframe is parsed for real: only HTTP and the extractor are replaced."""

    @pytest.fixture(params=_REFUSED_SRC.values(), ids=_REFUSED_SRC.keys())
    def refused(self, request):
        return f'<iframe src="{request.param}"></iframe>'

    @pytest.fixture
    def show(self, opened, transport):
        engine, session = opened()
        bodies: dict[str, str] = {}
        transport.route(is_show, lambda request: bodies.get(online_id_of(request.url)) or iframe(request))
        return engine, session, bodies

    def test_single_fails_without_touching_cache_health_or_the_extractor(
        self, show, refused, extract_seam, transport, sink, tmp_path
    ):
        engine, session, bodies = show
        a = session.sources[0]
        bodies[a.online_id] = refused
        log = diagnostics.configure(tmp_path / "diag")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(a)

        assert [(x.source, x.host, x.error) for x in exc_info.value.attempts] == [(a, None, "ShindenXhrError")]
        assert xhr_calls(transport) == [(a.online_id, "player_load"), (a.online_id, "player_show")]
        assert page_requests(transport) == 1
        extract_seam.assert_not_called()
        assert session.known_sources == {}
        assert (engine.health._hosts, engine.health._labels) == ({}, {})
        assert sink.of(EmbedResolved) == [] and len(sink.of(SourceAttemptFailed)) == 1
        written = log.read_text(encoding="utf-8")
        assert "reason=unexpected_iframe_src" in written and "xhr_outcome=next_player" in written
        shown = written + repr(sink.events) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown + repr(exc_info.value) + repr(exc_info.value.attempts)

    def test_walk_goes_on_to_the_next_source(self, show, refused, extract_seam, sink):
        engine, session, bodies = show
        a, b = session.sources[:2]
        bodies[a.online_id] = refused

        resolved = session.resolve(a, candidates=[a, b], policy=WALK)

        assert (resolved.source, resolved.embed.url) == (b, embed_url(b.online_id))
        assert [c.args[0] for c in extract_seam.call_args_list] == [embed_url(b.online_id)]
        assert sink.of(EmbedResolved) == [EmbedResolved(redacted_url=embed_host(b.online_id))]
        assert set(session.known_sources) == {b.online_id}
        assert set(engine.health._hosts) == {embed_host(b.online_id)}

    def test_probe_learns_only_the_valid_source(self, show, refused):
        _engine, session, bodies = show
        a, b = session.sources[:2]
        bodies[a.online_id] = refused
        assert session.probe_hosts([a, b]) is None
        assert set(session.known_sources) == {b.online_id}

    def test_refused_refresh_of_a_cached_embed_is_not_extracted(self, show, refused, extract_seam, sink, diag):
        engine, session, bodies = show
        a = session.sources[0]
        assert session.probe_hosts([a]) is None
        bodies[a.online_id] = refused
        extract_seam.side_effect = NoStreamError("stale")

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(a)

        assert [(x.source, x.host, x.error) for x in exc_info.value.attempts] == [(a, None, "ShindenXhrError")]
        diag.resolve_result.assert_called_once()
        args, kwargs = diag.resolve_result.call_args
        assert args[:3] == (None, False, "ShindenXhrError")
        assert (kwargs["stage"], kwargs["category"], kwargs["reason"]) == (
            "player_show",
            "no_stream_url",
            "unexpected_iframe_src",
        )
        diag.host_health.assert_not_called()
        assert [c.args[0] for c in extract_seam.call_args_list] == [embed_url(a.online_id)]
        assert sink.of(EmbedResolved) == [EmbedResolved(redacted_url=embed_host(a.online_id))]
        assert session.known_sources[a.online_id].embed_url == embed_url(a.online_id)
        assert engine.health._hosts == {}
        assert "SECRET" not in repr(sink.events)

    @pytest.mark.parametrize("works", [True, False])
    def test_result_after_a_refresh_belongs_to_the_new_host(self, show, extract_seam, diag, works):
        _engine, session, bodies = show
        a = session.sources[0]
        assert session.probe_hosts([a]) is None
        bodies[a.online_id] = '<iframe src="https://fresh.example/e/1"></iframe>'
        extract_seam.side_effect = [NoStreamError("stale"), make_stream() if works else NoStreamError("dead")]

        if works:
            session.resolve(a)
        else:
            with pytest.raises(SourcesExhaustedError) as exc_info:
                session.resolve(a)
            assert [x.host for x in exc_info.value.attempts] == ["fresh.example"]

        diag.resolve_result.assert_called_once()
        assert diag.resolve_result.call_args.args[:2] == ("fresh.example", works)

    @pytest.mark.parametrize("interrupt", ["cancelled", "stale"])
    def test_interrupted_operation_records_no_refusal(self, show, refused, extract_seam, transport, diag, sink, interrupt):
        engine, session, bodies = show
        a, b = session.sources[:2]
        cancel = CancelToken()

        def _show(_request):
            if interrupt == "cancelled":
                cancel.cancel()
            else:
                engine.set_access(AccessConfig())
            return refused

        transport.route(is_show, _show)

        with pytest.raises(OperationCancelled if interrupt == "cancelled" else StaleSessionError):
            session.resolve(a, candidates=[a, b], policy=WALK, cancel=cancel)

        assert xhr_calls(transport) == [(a.online_id, "player_load"), (a.online_id, "player_show")]
        extract_seam.assert_not_called()
        diag.resolve_result.assert_not_called()
        assert sink.of(SourceAttemptFailed) == []


@pytest.mark.unit
class TestXhrPolicy:
    @pytest.mark.parametrize("policy", [SINGLE, WALK])
    @pytest.mark.parametrize(
        "err",
        [
            _xhr(http_status=429),
            _xhr(http_status=200, api_code="vpnp_limit"),
            _xhr(http_status=200, api_code="invalid_token"),
            _xhr(http_status=403, api_code="invalid_token"),
            _xhr(http_status=200, api_code="brak_playera"),
            _xhr(http_status=503),
            _xhr(http_status=500),
            _xhr(category="timeout", reason="transport"),
            _xhr(category="parser_drift", reason="wait_above_limit", http_status=200),
        ],
        ids=[
            "429",
            "vpnp_limit",
            "invalid_token-200",
            "invalid_token-403",
            "unknown-code-200",
            "503",
            "500",
            "timeout",
            "invalid-wait",
        ],
    )
    def test_shared_api_failure_is_reraised_after_one_xhr(
        self, session, engine, embed_seam, extract_seam, diag, sink, err, policy
    ):
        embed_seam.side_effect = err

        with pytest.raises(ShindenXhrError) as exc_info:
            session.resolve(_PLAYER, candidates=[_PLAYER, _BACKUP], policy=policy)

        assert exc_info.value is err
        embed_seam.assert_called_once()
        extract_seam.assert_not_called()
        diag.host_health.assert_not_called()
        diag.resolve_result.assert_called_once()
        assert diag.resolve_result.call_args.args[:3] == (None, False, "ShindenXhrError")
        assert sink.of(SourceAttemptFailed) == []

    @pytest.mark.parametrize(
        "err",
        [
            _xhr(http_status=404),
            _xhr(http_status=410, api_code="brak_playera"),
            _xhr(stage="player_show", category="no_stream_url", reason="no_iframe", http_status=200),
        ],
        ids=["404", "410-with-code", "no-iframe"],
    )
    def test_player_local_failure_moves_to_next_player(self, session, embed_seam, extract_seam, sink, err):
        stream = make_stream()
        embed_seam.side_effect = [err, _EMBED]
        extract_seam.return_value = stream

        resolved = session.resolve(_PLAYER, candidates=[_PLAYER, _BACKUP], policy=WALK)

        assert (resolved.stream, resolved.embed, resolved.source) == (stream, _EMBED, _BACKUP)
        assert _resolved_ids(embed_seam) == [_PLAYER.online_id, _BACKUP.online_id]
        assert [e.player for e in sink.of(SourceAttemptFailed)] == [_PLAYER.player]

    def test_player_local_failure_on_a_single_source_exhausts_it(self, session, embed_seam):
        embed_seam.side_effect = _xhr(http_status=404)

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(_PLAYER, candidates=[_PLAYER, _BACKUP])

        assert [(a.source, a.host, a.error) for a in exc_info.value.attempts] == [(_PLAYER, None, "ShindenXhrError")]

    def test_failure_forwards_xhr_diagnostic_fields(self, session, embed_seam, diag):
        embed_seam.side_effect = _xhr(
            stage="player_show", http_status=429, api_code="turnstile", retry_after=30, reason="api_error"
        )

        with pytest.raises(ShindenXhrError):
            session.resolve(_PLAYER)

        args, kwargs = diag.resolve_result.call_args
        assert args[2] == "ShindenXhrError"
        assert {k: kwargs[k] for k in ("layer", "category", "http_status", "stage", "api_code", "retry_after", "reason")} == {
            "layer": "shinden_api",
            "category": "http_error",
            "http_status": 429,
            "stage": "player_show",
            "api_code": "turnstile",
            "retry_after": 30,
            "reason": "api_error",
        }
        assert kwargs["xhr_outcome"] == "access_blocked"
        assert kwargs["xhr_backend"] == "new_xhr"
        assert kwargs["token_refreshed"] is False
        assert kwargs["xhr_fallback"] is None

    @pytest.mark.parametrize(("status", "emitted"), [(429, 0), (404, 1)])
    def test_unknown_code_of_a_hand_built_error_is_not_recorded(self, session, embed_seam, diag, sink, status, emitted):
        error = ShindenXhrError(
            "API error code=TextC5g",
            stage="player_load",
            category="http_error",
            reason="api_error",
            http_status=status,
            api_code="CodeC5g",
            retry_after=120,
        )
        embed_seam.side_effect = error

        with pytest.raises((ShindenXhrError, SourcesExhaustedError)):
            session.resolve(_PLAYER)

        assert "TextC5g" in str(error)

        kwargs = diag.resolve_result.call_args.kwargs
        assert "C5g" not in repr(diag.resolve_result.call_args) + repr(sink.events)
        assert (kwargs["api_code"], kwargs["http_status"], kwargs["retry_after"]) == (None, status, 120)
        failed = sink.of(SourceAttemptFailed)
        assert len(failed) == emitted
        for event in failed:
            assert "player_load" in event.redacted_text and "HTTP 404" in event.redacted_text and "120 s" in event.redacted_text

    def test_a_missing_iframe_still_suggests_a_longer_delay(self, opened, transport, sink):
        _engine, session = opened()
        transport.route(is_show, "")
        with pytest.raises(SourcesExhaustedError):
            session.resolve(session.sources[0])
        (failed,) = sink.of(SourceAttemptFailed)
        assert "reason=no_iframe" in failed.redacted_text and "ALT_ANI_CLI_ANTIBOT_DELAY=7" in failed.redacted_text

    @pytest.mark.parametrize("status", [404, HTTPStatus.NOT_FOUND])
    def test_walk_reaches_the_second_source_after_a_missing_player(
        self, opened, transport, extract_seam, sink, tmp_path, status
    ):
        engine, session = opened()
        first, second = session.sources[:2]
        transport.route(
            lambda request: is_show(request) and online_id_of(request.url) == first.online_id, FakeResponse(status_code=status)
        )
        log = diagnostics.configure(tmp_path / "diag")

        resolved = session.resolve(first, candidates=[first, second], policy=WALK)

        assert resolved.source == second
        assert len(sink.of(SourceAttemptFailed)) == 1
        assert [(i, call) for i, call in xhr_calls(transport) if call == "player_show"] == [
            (first.online_id, "player_show"),
            (second.online_id, "player_show"),
        ]
        written = log.read_text(encoding="utf-8")
        assert "http_status=404" in written and "xhr_outcome=next_player" in written
        assert list(engine.health._hosts) == [embed_host(second.online_id)]

    @pytest.mark.parametrize(
        ("name", "shown"),
        [
            ("Cookie: sid=CookieC5g", "Cookie: <redacted>"),
            ('auth="Bearer abc123"', "auth=<redacted>"),
            ("Ep Basic dXNlcjpwYXNz.", "Ep Basic <redacted>."),
        ],
    )
    def test_credentials_in_a_source_name_stay_out_of_its_failure_event(
        self, opened, embed_seam, extract_seam, sink, name, shown
    ):
        _engine, session = opened()
        chosen = replace(_PLAYER, player=name)
        embed_seam.side_effect = _xhr(http_status=404)

        with pytest.raises(SourcesExhaustedError) as exc_info:
            session.resolve(chosen)

        assert [event.player for event in sink.of(SourceAttemptFailed)] == [shown]
        assert exc_info.value.attempts[0].source.player == name

    def test_xhr_failure_never_feeds_host_health(self, session, engine, embed_seam, extract_seam, diag):
        _prime_cache(session, embed_seam, _PLAYER, _EMBED)
        embed_seam.side_effect = _xhr(http_status=503)
        extract_seam.side_effect = NoStreamError("expired")

        with pytest.raises(ShindenXhrError):
            session.resolve(_PLAYER)

        assert engine.health.state("vidawra.cc") is HostState.UNKNOWN
        diag.host_health.assert_not_called()

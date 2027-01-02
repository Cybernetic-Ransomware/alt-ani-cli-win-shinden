"""Tests for the local session diagnostics log — redaction and file lifecycle."""

import itertools
import logging
import os
import shlex
from unittest.mock import patch

import pytest

from alt_ani_core import diagnostics
from alt_ani_core.redaction import display_host, safe_label


@pytest.fixture(autouse=True)
def _reset_diagnostics_logger():
    """Every test starts from a NullHandler-only logger, regardless of what ran before it."""
    yield
    for handler in [h for h in diagnostics._logger.handlers if not isinstance(h, logging.NullHandler)]:
        diagnostics._logger.removeHandler(handler)
        handler.close()


@pytest.mark.unit
class TestConfigure:
    def test_creates_session_log_under_diag_dir(self, tmp_path):
        path = diagnostics.configure(tmp_path)
        assert path.exists()
        assert path.parent == tmp_path
        assert path.name.startswith("session_")
        assert path.suffix == ".log"


@pytest.mark.unit
class TestConfigureIdempotent:
    def test_second_configure_stops_writing_to_first_file(self, tmp_path):
        first = diagnostics.configure(tmp_path)
        second = diagnostics.configure(tmp_path)
        diagnostics.series_selected("123", "Test Series")

        assert first != second
        assert "series_selected" not in first.read_text(encoding="utf-8")
        assert "series_selected" in second.read_text(encoding="utf-8")


@pytest.mark.unit
class TestPruning:
    def test_keeps_at_most_max_sessions_files_including_the_new_one(self, tmp_path):
        for i in range(5):
            f = tmp_path / f"session_old_{i}.log"
            f.write_text("stale", encoding="utf-8")
            os.utime(f, (i, i))

        with patch("alt_ani_core.diagnostics._MAX_SESSIONS", 3):
            path = diagnostics.configure(tmp_path)

        remaining = {p.name for p in tmp_path.glob("session_*.log")}
        assert remaining == {"session_old_3.log", "session_old_4.log", path.name}


@pytest.mark.unit
class TestHostOfUrl:
    def test_strips_userinfo_port_path_query(self):
        url = "https://user:token@evilcdn.example.com:8443/path?token=abc123"
        assert diagnostics.host_of_url(url) == "evilcdn.example.com"

    def test_strips_www_prefix(self):
        assert diagnostics.host_of_url("https://www.mp4upload.com/embed-xyz.html") == "mp4upload.com"

    def test_falls_back_to_unknown_host_for_garbage_input(self):
        assert diagnostics.host_of_url("not a url") == "unknown-host"

    def test_falls_back_to_unknown_host_when_hostname_missing(self):
        assert diagnostics.host_of_url("/relative/path") == "unknown-host"

    @pytest.mark.parametrize(
        "url",
        [
            "https://player.example&sig=MARK/e",
            "https://player.example\\MARK/e",
            "https://MARK%40player.example/e",
            "https://player.example:MARK/e",
            "https://[::1%25x&sig=MARK]/e",
            "https://[::1/MARK",
            "https://player..MARK.example/e",
            "https://www..MARK/e",
            "https://player.example\tMARK/e",
            "https://player.example\nMARK/e",
            "https://player.example\rMARK/e",
            "https://www./e",
            "https://www/e",
        ],
    )
    def test_a_damaged_host_is_never_shown(self, url):
        assert diagnostics.host_of_url(url) == "unknown-host"

    @pytest.mark.parametrize(
        ("url", "host"),
        [
            ("https://odtwarzacz-żółty.example/e", "odtwarzacz-żółty.example"),
            ("https://192.0.2.7:8443/e", "192.0.2.7"),
            ("https://[2001:DB8::1]:8443/e", "2001:db8::1"),
            ("https://player.example./e", "player.example"),
            ("https://WWW.Player.example.:8443/e", "player.example"),
        ],
    )
    def test_a_certain_host_is_reported(self, url, host):
        assert diagnostics.host_of_url(url) == host

    def test_a_login_is_dropped_from_both_labels(self):
        url = "https://user:token@www.player.example:8443/e/x?sig=MARK"
        assert (diagnostics.host_of_url(url), display_host(url)) == ("player.example", "www.player.example")


@pytest.mark.unit
class TestSafeValue:
    def test_collapses_newlines_and_tabs_to_single_space(self):
        # multi-word after collapsing, so it also gets quoted like any other value with a space
        assert diagnostics._safe_value("line1\nline2\tend") == "'line1 line2 end'"

    def test_collapses_repeated_whitespace(self):
        assert diagnostics._safe_value("a    b") == "'a b'"

    def test_quotes_value_containing_space(self):
        assert diagnostics._safe_value("Attack on Titan") == "'Attack on Titan'"

    def test_no_quotes_for_single_token(self):
        assert diagnostics._safe_value("mp4upload.com") == "mp4upload.com"


@pytest.mark.unit
class TestSafeValueRoundTrip:
    """The replay harness reads these logs back with shlex.split — the exact original value must survive."""

    @pytest.mark.parametrize(
        "original",
        [
            "Bob's",
            'He said "Hi"',
            r"C:\Users\Scorpos\AppData\Local\Temp",
            "Attack on Titan",
        ],
        ids=["apostrophe", "double_quotes", "windows_path", "spaces"],
    )
    def test_round_trips_through_shlex_split(self, original):
        token = f"key={diagnostics._safe_value(original)}"
        (parsed,) = shlex.split(token)
        key, _, value = parsed.partition("=")
        assert key == "key"
        assert value == original


@pytest.mark.unit
class TestEventEmission:
    @pytest.fixture
    def log_path(self, tmp_path):
        return diagnostics.configure(tmp_path)

    def test_resolve_result_failure_records_host_and_exception_class_without_full_url(self, log_path):
        secret_url = "https://evilcdn.example.com/embed/abc?token=SUPERSECRETTOKEN123"
        diagnostics.resolve_result(diagnostics.host_of_url(secret_url), False, "NoStreamError", 1.23)

        content = log_path.read_text(encoding="utf-8")
        assert "host=evilcdn.example.com" in content
        assert "exc=NoStreamError" in content
        assert "ok=False" in content
        assert secret_url not in content
        assert "SUPERSECRETTOKEN123" not in content
        assert "http://" not in content
        assert "https://" not in content

    def test_resolve_result_failure_records_layer_category_status_and_fallback(self, log_path):
        diagnostics.resolve_result(
            "vidawra.cc",
            False,
            "NoStreamError",
            6.92,
            layer="jwplayer",
            category="http_error",
            http_status=403,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="network_error",
            fallback_http_status=None,
        )

        content = log_path.read_text(encoding="utf-8")
        assert " layer=jwplayer" in content
        assert " category=http_error" in content
        assert " http_status=403" in content
        assert "used_fallback=True" in content
        assert "fallback_layer=ytdlp" in content
        assert "fallback_category=network_error" in content
        assert "fallback_http_status" not in content

    def test_resolve_result_records_xhr_fields(self, log_path):
        diagnostics.resolve_result(
            None,
            False,
            "ShindenXhrError",
            0.2,
            layer="shinden_api",
            category="parser_drift",
            http_status=200,
            stage="player_load",
            reason="wait_above_limit",
            xhr_outcome="api_protocol_error",
        )

        content = log_path.read_text(encoding="utf-8")
        for token in (
            "layer=shinden_api",
            "category=parser_drift",
            "http_status=200",
            "stage=player_load",
            "reason=wait_above_limit",
            "xhr_outcome=api_protocol_error",
        ):
            assert token in content
        assert "api_code" not in content
        assert "retry_after" not in content

    def test_resolve_result_omits_diagnostic_fields_when_not_given(self, log_path):
        diagnostics.resolve_result("mp4upload.com", True, None, 0.5)

        content = log_path.read_text(encoding="utf-8")
        assert "layer=" not in content
        assert "category=" not in content
        assert "http_status=" not in content
        assert "used_fallback=" not in content

    def test_playback_result_includes_local_mpv_log_path_but_no_urls(self, log_path, tmp_path):
        mpv_log = tmp_path / "mpv-debug.log"
        diagnostics.playback_result(kind="mpv", rc=0, elapsed=5.0, confirmed=True, mpv_log=str(mpv_log))

        content = log_path.read_text(encoding="utf-8")
        assert "kind=mpv" in content
        assert "confirmed=True" in content
        assert str(mpv_log) in content
        assert "https://" not in content

    def test_playback_result_without_an_mpv_log_omits_the_field(self, log_path):
        diagnostics.playback_result(kind="mpv", rc=0, elapsed=5.0, confirmed=True, mpv_log=None)

        content = log_path.read_text(encoding="utf-8")
        assert "event=playback_result kind=mpv rc=0 elapsed=5.000 confirmed=True" in content
        assert "mpv_log" not in content

    def test_download_result_records_host_and_exception_class_only(self, log_path):
        diagnostics.download_result("vidara.to", ok=False, exc="DownloadFailedError")

        content = log_path.read_text(encoding="utf-8")
        assert "event=download_result host=vidara.to ok=False exc=DownloadFailedError" in content

    def test_session_start_records_environment_without_urls(self, log_path):
        diagnostics.session_start("1.2.3", "3.14.0", "Windows-11-10.0.26200")

        content = log_path.read_text(encoding="utf-8")
        assert "version=1.2.3" in content
        assert "python=3.14.0" in content
        assert "https://" not in content

    def test_session_start_without_mode_omits_field(self, log_path):
        diagnostics.session_start("1.0.0", "3.14.0", "Windows")

        content = log_path.read_text(encoding="utf-8")
        assert "mode=" not in content

    @pytest.mark.parametrize("mode", ["interactive", "noninteractive"])
    def test_session_start_records_mode(self, log_path, mode):
        diagnostics.session_start("1.0.0", "3.14.0", "Windows", mode=mode)

        content = log_path.read_text(encoding="utf-8")
        assert f"mode={mode}" in content

    def test_host_health_records_states_and_context_without_urls(self, log_path):
        secret_url = "https://evilcdn.example.com/embed/abc?token=SUPERSECRETTOKEN123"
        diagnostics.host_health(
            host=diagnostics.host_of_url(secret_url),
            from_state="degraded",
            to_state="unavailable",
            signal="transient",
            online_id="123",
            category="timeout",
            http_status=None,
            resolver="vidara",
            evidence_expired=False,
        )

        content = log_path.read_text(encoding="utf-8")
        assert "host=evilcdn.example.com" in content
        assert "from_state=degraded" in content
        assert "to_state=unavailable" in content
        assert "signal=transient" in content
        assert "online_id=123" in content
        assert "category=timeout" in content
        assert "resolver=vidara" in content
        assert "evidence_expired=False" in content
        assert "http_status=" not in content
        assert secret_url not in content
        assert "SUPERSECRETTOKEN123" not in content
        assert "http://" not in content
        assert "https://" not in content

    def test_host_health_bool_and_apostrophe_values_round_trip(self, log_path):
        diagnostics.host_health(
            host="h.com",
            from_state="healthy",
            to_state="degraded",
            signal="soft",
            online_id="1",
            category="parser_drift",
            http_status=None,
            resolver="Bob's Resolver",
            evidence_expired=True,
        )

        line = log_path.read_text(encoding="utf-8").splitlines()[0]
        assert "evidence_expired=True" in line
        _date, _time, rest = line.split(" ", 2)
        (resolver_token,) = [t for t in shlex.split(rest) if t.startswith("resolver=")]
        assert resolver_token.partition("=")[2] == "Bob's Resolver"

    @pytest.mark.parametrize("action", ["deferred", "retry", "dropped"])
    def test_health_defer_action_values_round_trip(self, log_path, action):
        diagnostics.health_defer(
            action=action,
            host="vidawra.cc",
            online_id="123",
            player="vidara",
            state="unavailable",
            category="timeout",
            http_status=None,
        )

        content = log_path.read_text(encoding="utf-8")
        assert f"action={action}" in content

    def test_health_defer_records_context_without_urls(self, log_path):
        diagnostics.health_defer(
            action="deferred",
            host="vidawra.cc",
            online_id="123",
            player="vidara",
            state="unavailable",
            category="timeout",
            http_status=None,
        )

        content = log_path.read_text(encoding="utf-8")
        assert "host=vidawra.cc" in content
        assert "online_id=123" in content
        assert "player=vidara" in content
        assert "state=unavailable" in content
        assert "category=timeout" in content
        assert "http_status=" not in content
        assert "https://" not in content

    def test_health_defer_omits_none_http_status(self, log_path):
        diagnostics.health_defer(
            action="retry", host="h.com", online_id="1", player="p", state="degraded", category="timeout", http_status=None
        )

        content = log_path.read_text(encoding="utf-8")
        assert "http_status=" not in content

    def test_health_reorder_records_number_before_after_states_without_urls(self, log_path):
        diagnostics.health_reorder(number=3.0, before="1,2,3", after="2,1,3", states="healthy,unknown,unavailable")

        content = log_path.read_text(encoding="utf-8")
        assert "number=3.0" in content
        assert "before=1,2,3" in content
        assert "after=2,1,3" in content
        assert "states=healthy,unknown,unavailable" in content
        assert "http://" not in content
        assert "https://" not in content

    def test_health_reorder_comma_lists_round_trip_through_shlex(self, log_path):
        diagnostics.health_reorder(number=1.0, before="a1,b1,c1", after="c1,a1,b1", states="healthy,unknown,degraded")

        line = log_path.read_text(encoding="utf-8").splitlines()[0]
        _date, _time, rest = line.split(" ", 2)
        tokens = shlex.split(rest)
        (before_token,) = [t for t in tokens if t.startswith("before=")]
        (after_token,) = [t for t in tokens if t.startswith("after=")]
        (states_token,) = [t for t in tokens if t.startswith("states=")]
        assert before_token == "before=a1,b1,c1"
        assert after_token == "after=c1,a1,b1"
        assert states_token == "states=healthy,unknown,degraded"

    def test_all_public_events_can_be_emitted_without_raising(self, log_path):
        diagnostics.session_start("1.0.0", "3.14.0", "Windows", mode="interactive")
        diagnostics.series_selected("s1", "Test Series")
        diagnostics.episode_selected(1.0, "Episode One")
        diagnostics.player_selected("p1", "mp4upload", "mp4upload.com")
        diagnostics.resolve_result("mp4upload.com", True, None, 0.5)
        diagnostics.host_health(
            host="mp4upload.com",
            from_state="healthy",
            to_state="degraded",
            signal="soft",
            online_id="p1",
            category="parser_drift",
            http_status=None,
            resolver="mp4upload",
            evidence_expired=False,
        )
        diagnostics.health_defer(
            action="deferred",
            host="mp4upload.com",
            online_id="p1",
            player="mp4upload",
            state="degraded",
            category="parser_drift",
            http_status=None,
        )
        diagnostics.health_reorder(number=1.0, before="p1,p2", after="p2,p1", states="healthy,unknown")
        diagnostics.playback_result("mpv", 0, 10.0, True, None)
        diagnostics.history_update("s1", 1.0)
        diagnostics.session_end("ok", None)

        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 11


@pytest.mark.unit
class TestNoOpWithoutConfigure:
    def test_events_are_safe_when_not_configured(self, capsys):
        diagnostics.series_selected("s1", "Test Series")
        diagnostics.resolve_result("host.example.com", False, "NoStreamError", 1.0)
        diagnostics.session_end("ok", None)

        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err == ""


@pytest.mark.unit
class TestLabels:
    """Titles and player names come from pages; only recognisable credentials are replaced."""

    @pytest.mark.parametrize(
        "text",
        [
            "Łowcy & Smoki",
            "Kto wie?",
            "Re:Zero − Starting Life in Another World",
            "Cookie: The Movie",
            "Basic Instinct",
            "Bearer of the Extraordinarily Long Curse",
            "Fate/stay night [UBW] #1",
            "A & B = C?",
            "Token: początek",
            ".hack//SIGN",
            "100% Pascal-sensei; część 2",
            "Basic Training: Level 2",
            "Basic Chemistry101",
            "Bearer Extraordinarily-Long-Unbreakable-Curse",
            "//SIGN",
            "Fate//Zero #2?",
            "Dr.Stone?Nowy",
            "No.Six/Nine?!",
            "Vol.2/3?Finał",
            "Authorization",
            "Basic Instinct...",
            "Bearer of Basic Things.",
            'Smoki "Łowcy i Spółka" część 2',
        ],
    )
    def test_ordinary_names_stay_exact(self, text):
        assert safe_label(text) == text

    @pytest.mark.parametrize(
        ("text", "shown"),
        [
            ("Fate https://cdn.example/v.mp4?sig=C5g część 2", "Fate <redacted> część 2"),
            ("Fate https://u:C5g@cdn.example/v", "Fate <redacted>"),
            ("https%3A%2F%2Fcdn.example%2F%3Fsig%3DC5g", "<redacted>"),
            ("Fate cdn.example/v.mp4?exp=1&sig=C5g", "Fate <redacted>"),
            ("Ep Authorization: Bearer C5g", "Ep Authorization: <redacted>"),
            ("X-Api-Key: C5g", "X-Api-Key: <redacted>"),
            ("Cookie: a=1; sid=C5g; b=2", "Cookie: <redacted>"),
            ("Cookie: u=https://h.example/; sid=C5g; x C5g", "Cookie: <redacted>"),
            ("Set-Cookie:\n cf_clearance=C5g; Path=/", "Set-Cookie: <redacted>"),
            ("Ep Bearer C5gAbCdEf0123456789", "Ep Bearer <redacted>"),
            ("Ep eyJhbGciOi.eyJzdWIiC5g.c2ln", "Ep <redacted>"),
            ("Ep token=C5g część 2", "Ep token=<redacted> część 2"),
            ("cf_clearance = C5g", "cf_clearance = <redacted>"),
            ("authorization=Bearer AuthC5g", "authorization=<redacted>"),
            ("Ep AUTHORIZATION = bearer AuthC5g", "Ep AUTHORIZATION = <redacted>"),
            ("Authorization=Basic dXNlcjpwYXNz", "Authorization=<redacted>"),
            ('authorization=Digest username="u", response="C5g"', "authorization=<redacted>"),
            ("Authorization: Bearer AuthC5g", "Authorization: <redacted>"),
            ("token=Bearer AuthC5g część 2", "token=<redacted> część 2"),
            ("Ep Basic dXNlcjpwYXNz część 2", "Ep Basic <redacted> część 2"),
            ("Basic YTpi", "Basic <redacted>"),
            ("Bearer ABCDEFGHIJKLMNOPQRST", "Bearer <redacted>"),
            ("Ep bearer AuthC5g część 2", "Ep bearer <redacted> część 2"),
            ('Ep (Bearer "AuthC5g")', 'Ep (Bearer "<redacted>")'),
            ("Basic Bearer AuthC5g", "Basic Bearer <redacted>"),
            ("Ep //cdn.example/PathC5g?BareC5g#FragC5g część 2", "Ep <redacted> część 2"),
            ("//cdn.example/PathC5g#FragC5g", "<redacted>"),
            ("//u:C5g@cdn.example:8443/v", "<redacted>"),
            ("Ep cdn.example/video?BareC5g część 2", "Ep <redacted> część 2"),
            ("cdn.example/video#FragC5g", "<redacted>"),
            ("cdn.example?BareC5g", "<redacted>"),
            ("192.0.2.1:8080/v?BareC5g", "<redacted>"),
            ("Ep Basic dXNlcjpwYXNz.", "Ep Basic <redacted>."),
            ("Ep Basic dXNlcjpwYXNz, część 2", "Ep Basic <redacted>, część 2"),
            ("Ep Basic dXNlcjpwYXNz...", "Ep Basic <redacted>..."),
            ("Ep Basic dXNlcjpwYXNz…", "Ep Basic <redacted>…"),
            ("Ep Basic dXNlcjpwYQ==.", "Ep Basic <redacted>."),
            ("Bearer basic-C5gAbCdEf0123456789", "Bearer <redacted>"),
            ("Bearer bearer-C5gAbCdEf0123456789", "Bearer <redacted>"),
            ("Bearer demo-C5gAbCdEf0123456789", "Bearer <redacted>"),
            ("Basic Bearer: AuthC5g", "Basic Bearer: <redacted>"),
            ("Ep Bearer abc.C5gAbCdEf.0123 część 2", "Ep Bearer <redacted> część 2"),
            ('auth="Bearer abc123"', "auth=<redacted>"),
            ('password="Open SecretC5g" część 2', "password=<redacted> część 2"),
            ("Ep password = 'Open SecretC5g' część 2", "Ep password = <redacted> część 2"),
            ('password="it\'s SecretC5g" część 2', "password=<redacted> część 2"),
            (r'password="a \"b\" SecretC5g" część 2', "password=<redacted> część 2"),
            ('password="Open SecretC5g', "password=<redacted>"),
            ('password="Open https://h.example/x" część 2', "password=<redacted> część 2"),
            ('token="Basic A=Bearer AuthC5g"', "token=<redacted>"),
            ('token=Bearer "abc 123" część 2', "token=<redacted> część 2"),
            ("token=Basic Bearer abc123 część 2", "token=<redacted> część 2"),
            ('Cookie: sid="a b"; x=abc123', "Cookie: <redacted>"),
            ('Show (password="Open SecretC5g") część 2', "Show (password=<redacted>) część 2"),
            ('password="Open SecretC5g"—finał', "password=<redacted>—finał"),
            ('password="Open "SecretC5g część 2', "password=<redacted> część 2"),
            ("password=\"Open \"'SecretC5g x' część 2", "password=<redacted> część 2"),
            ("token=Bearer AuthC5g,abc123 część 2", "token=<redacted> część 2"),
        ],
    )
    def test_credentials_are_replaced(self, text, shown):
        once = safe_label(text)
        assert once == shown
        assert safe_label(once) == once

    def test_a_second_pass_changes_nothing(self):
        parts = (
            "Bearer",
            "basic",
            "AuthC5g",
            "authorization",
            "=",
            ":",
            "token=",
            "Cookie:",
            "sid=a",
            "//cdn.example/a?b",
            "x-api-key",
            "'",
            "dXNlcjpwYXNz.",
            "basic-",
            '"',
        )
        for combo in itertools.product(parts, repeat=3):
            for joiner in ("", " "):
                once = safe_label(joiner.join(combo))
                assert safe_label(once) == once, combo

    def test_every_label_field_of_the_log(self, tmp_path):
        log_path = diagnostics.configure(tmp_path)
        diagnostics.series_selected("7", "token=SeriesC5g")
        diagnostics.episode_selected(1, "token=EpisodeC5g", "/episode/1-fate/view/11")
        diagnostics.player_selected("42", "token=PlayerC5g", None)
        diagnostics.health_defer("retry", "host.example", "42", "token=DeferC5g", "degraded", None, None)
        diagnostics.health_defer("retry", "host.example", "42", None, "degraded", None, None)
        lines = log_path.read_text(encoding="utf-8").splitlines()
        assert [line for line in lines if "C5g" in line] == []
        assert sum("<redacted>" in line for line in lines) == 4

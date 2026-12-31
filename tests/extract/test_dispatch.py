"""Tests for extract/__init__.py — _normalize_url and resolve() dispatch."""

import base64
import io
import json
import traceback
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError as YtdlpHTTPError
from yt_dlp.networking.exceptions import TransportError as YtdlpTransportError
from yt_dlp.utils import DownloadError, LazyList, UnsupportedError

from alt_ani_core.cancel import CancelToken
from alt_ani_core.config import USER_AGENT, ExtractOptions
from alt_ani_core.diagnostics import host_of_url
from alt_ani_core.errors import (
    JavaScriptRequiredError,
    NoStreamError,
    OperationCancelled,
    StaleSessionError,
    UnsupportedHostError,
)
from alt_ani_core.extract import (
    HOST_RULES,
    HostRule,
    _exc_text,
    _normalize_url,
    dood,
    flyf,
    lycoris,
    mp4upload,
    playmate,
    resolve,
    resolver_family,
    uqload,
    vidara,
)
from alt_ani_core.extract.common import CATEGORY_NO_STREAM_URL, CATEGORY_PARSER_DRIFT, ExtractError, FinalExtractError
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import ExtractionFailure, Stream, StreamProtocol, StreamVariant
from alt_ani_core.rules.health import Signal, classify_failure
from alt_ani_core.testing import FakeResponse, FakeTransport, make_stream
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, DecodeError, HttpStatusError, NetworkError, TransportTimeout

_REFERER = "https://shinden.pl/"
_STREAM = make_stream("https://example.com/video.mp4")
# No routes: any HTTP request made through it fails the test.
_TRANSPORT = FakeTransport()


@pytest.mark.unit
class TestNormalizeUrl:
    def test_ebd_cda_rewritten_to_www_cda(self):
        result = _normalize_url("https://ebd.cda.pl/800x450/abc12")
        assert result == "https://www.cda.pl/video/abc12"

    def test_ebd_cda_non_matching_path_unchanged(self):
        url = "https://ebd.cda.pl/watch/abc"
        assert _normalize_url(url) == url

    def test_non_cda_host_passthrough(self):
        url = "https://mp4upload.com/embed-abc.html"
        assert _normalize_url(url) == url

    def test_host_case_insensitive(self):
        result = _normalize_url("https://EBD.cda.pl/620x395/xyz9")
        assert result == "https://www.cda.pl/video/xyz9"


@pytest.mark.unit
class TestErrorHierarchy:
    def test_js_required_is_unsupported_host(self):
        assert issubclass(JavaScriptRequiredError, UnsupportedHostError)

    def test_unsupported_host_is_no_stream(self):
        assert issubclass(UnsupportedHostError, NoStreamError)


@pytest.mark.unit
class TestResolveDispatch:
    def test_js_only_host_raises_js_required_error(self):
        with pytest.raises(JavaScriptRequiredError, match="voe.sx"):
            resolve("https://voe.sx/embed/abc", _REFERER, transport=_TRANSPORT)

    def test_unsupported_host_without_reason_raises_unsupported_error(self):
        rule = HostRule("unsupported")
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"deadhost.tv": rule}),
            pytest.raises(UnsupportedHostError, match="deadhost.tv"),
        ):
            resolve("https://deadhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)

    def test_ytdlp_host_skips_jwplayer_and_reports_no_fallback(self):
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve") as mock_jw,
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp,
        ):
            result = resolve("https://pixeldrain.com/u/abc123", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert result is _STREAM
        mock_jw.assert_not_called()
        mock_ytdlp.assert_called_once()
        on_fallback.assert_not_called()

    def test_ytdlp_host_failure_raises_no_stream_error(self):
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://pixeldrain.com/u/abc123", _REFERER, transport=_TRANSPORT)
        assert str(exc_info.value) == MESSAGES["extract"]["ytdlp_failed"].format(
            host="pixeldrain.com", exc="ExtractError: " + MESSAGES["ytdlp"]["unknown"]
        )

    def test_jwplayer_host_dispatches_to_jwplayer_without_fallback(self):
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.jwplayer.resolve", return_value=_STREAM) as mock_jw:
            result = resolve("https://streamwish.com/e/abc", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert result is _STREAM
        mock_jw.assert_called_once()
        on_fallback.assert_not_called()

    def test_custom_extractor_failure_reports_fallback_and_falls_back_to_ytdlp(self):
        failing_fn = MagicMock(side_effect=ValueError("parse error"))
        on_fallback = MagicMock()
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", failing_fn)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM),
        ):
            result = resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert result is _STREAM
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args[0]
        assert event == "extractor_fallback"
        assert host == "mp4upload.com"
        assert exc_text == "ValueError: parse error"

    def test_custom_extractor_receives_url_referer_and_transport(self):
        custom_fn = MagicMock(return_value=_STREAM)
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", custom_fn)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
        ):
            assert resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT) is _STREAM
        custom_fn.assert_called_once_with("https://mp4upload.com/embed-abc.html", _REFERER, _TRANSPORT)
        mock_ytdlp.assert_not_called()

    def test_jwplayer_receives_url_referer_and_transport(self):
        with patch("alt_ani_core.extract.jwplayer.resolve", return_value=_STREAM) as mock_jw:
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)
        mock_jw.assert_called_once_with("https://unknownhost.tv/embed/abc", _REFERER, _TRANSPORT)

    def test_ytdlp_host_gets_normalized_url_and_cookie_options(self):
        options = ExtractOptions(cookies_file="/tmp/cookies.txt", cookies_browser="firefox")
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp:
            resolve("https://ebd.cda.pl/800x450/abc12", _REFERER, transport=_TRANSPORT, options=options)
        mock_ytdlp.assert_called_once_with("https://www.cda.pl/video/abc12", _REFERER, options)

    def test_fallback_gets_cookie_options(self):
        options = ExtractOptions(cookies_file="/tmp/cookies.txt")
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError("no url")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp,
        ):
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT, options=options)
        mock_ytdlp.assert_called_once_with("https://unknownhost.tv/embed/abc", _REFERER, options)

    def test_custom_extractor_failure_without_callback_still_falls_back(self):
        failing_fn = MagicMock(side_effect=ValueError("parse error"))
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", failing_fn)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM),
        ):
            assert resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT) is _STREAM

    def test_custom_and_ytdlp_both_fail_raises_no_stream_error(self):
        failing_fn = MagicMock(side_effect=ValueError("parse error"))
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", failing_fn)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError),
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)

    @pytest.mark.parametrize("unknown_host", ["unknownhost.tv", "ykfrtza.com.example", "streamcash.to.example"])
    def test_unknown_host_jwplayer_fails_reports_fallback_then_ytdlp_succeeds(self, unknown_host):
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError("no url")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM),
        ):
            result = resolve(f"https://{unknown_host}/embed/abc", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert result is _STREAM
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args[0]
        assert event == "jwplayer_fallback"
        assert host == unknown_host
        assert exc_text == "ValueError: no url"

    def test_unknown_host_both_fail_raises_no_stream_error(self):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError("no url")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError),
        ):
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)

    def test_vidara_hosts_route_to_vidara_extractor(self):
        assert HOST_RULES["vidara.to"] == HostRule("custom", vidara.resolve)
        assert HOST_RULES["www.vidara.to"] == HostRule("custom", vidara.resolve)

    def test_viewdara_hosts_route_to_vidara_extractor(self):
        assert HOST_RULES["viewdara.com"] == HostRule("custom", vidara.resolve)
        assert HOST_RULES["www.viewdara.com"] == HostRule("custom", vidara.resolve)

    def test_vidara_lookalike_hosts_route_to_vidara_extractor(self):
        """vidawra/vidwara/vidvara mirrors confirmed to speak the same /api/stream protocol."""
        for host in ("vidawra.cc", "vidawra.co", "vidwara.site", "vidvara.biz"):
            assert HOST_RULES[host] == HostRule("custom", vidara.resolve)

    def test_morningmarkets_hosts_route_to_vidara_extractor(self):
        """Cosmetic JWPlayer skin, but the real source comes from vidara's /api/stream."""
        assert HOST_RULES["morningmarkets.art"] == HostRule("custom", vidara.resolve)
        assert HOST_RULES["morningmarkets.fit"] == HostRule("custom", vidara.resolve)

    def test_iosbgaigo_hosts_route_to_vidara_extractor(self):
        """JWPlayer source comes from a runtime POST /api/stream, so generic JWPlayer sees no URL."""
        assert HOST_RULES["iosbgaigo.com"] == HostRule("custom", vidara.resolve)
        assert HOST_RULES["www.iosbgaigo.com"] == HostRule("custom", vidara.resolve)

    def test_ykfrtza_embed_resolves_through_vidara_api(self, fake_session, load_fixture):
        embed = "https://ykfrtza.com/e/testfilecode"
        body = load_fixture("vidara_stream.json")
        session = fake_session(post=[body])
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", return_value=_STREAM) as jwplayer_resolve,
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as ytdlp_resolve,
        ):
            stream = resolve(embed, _REFERER, transport=session.transport, on_fallback=on_fallback)

        jwplayer_resolve.assert_not_called()
        ytdlp_resolve.assert_not_called()
        on_fallback.assert_not_called()
        session.get.assert_not_called()
        session.post.assert_called_once()
        assert session.post.call_args.args == ("https://ykfrtza.com/api/stream",)
        assert stream.default.url == body["streaming_url"]
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.headers["Origin"] == "https://ykfrtza.com"
        assert stream.default.headers["Referer"] == embed

    def test_streamcash_embed_resolves_without_fallback(self, fake_session, load_fixture):
        embed = "https://streamcash.to/embed/testvideoid"
        session = fake_session(get=[load_fixture("streamcash_embed.html")])
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", return_value=_STREAM) as jwplayer_resolve,
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as ytdlp_resolve,
        ):
            stream = resolve(embed, _REFERER, transport=session.transport, on_fallback=on_fallback)

        jwplayer_resolve.assert_not_called()
        ytdlp_resolve.assert_not_called()
        on_fallback.assert_not_called()
        session.post.assert_not_called()
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)
        session.get.assert_called_once_with(embed, headers={"Referer": _REFERER, "User-Agent": USER_AGENT})
        assert stream.default.url == (
            "https://cdn.example/videos/testvideoid/index.m3u8?token=testtoken0000&expires=1700000000&a=x%2fy%3D"
        )
        assert stream.default.protocol is StreamProtocol.HLS
        assert stream.default.headers == {"Referer": embed, "User-Agent": USER_AGENT}

    @pytest.mark.parametrize(
        "override",
        [
            pytest.param({"typ": "video/mp4"}, id="media-type"),
            pytest.param(
                {
                    "src": "https://USER_SECRET:PASS_SECRET@cdn.example/PATH_SECRET/index.m3u8"
                    "?token=QUERY_SECRET#FRAGMENT_SECRET"
                },
                id="source-with-login",
            ),
        ],
    )
    def test_streamcash_failure_falls_back_once_without_leaking_the_config(self, fake_session, load_fixture, override):
        page = load_fixture("streamcash_embed.html")
        encoded = page.split("window.__PCr='")[1].split("'")[0]
        broken = base64.b64encode(json.dumps(json.loads(base64.b64decode(encoded)) | override).encode()).decode()
        session = fake_session(get=[page.replace(encoded, broken)])
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve") as jwplayer_resolve,
            patch(
                "alt_ani_core.extract.ytdlp_resolver.resolve",
                side_effect=ExtractError("Unsupported URL", "unsupported_host"),
            ) as ytdlp_resolve,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(
                "https://streamcash.to/embed/testvideoid",
                _REFERER,
                transport=session.transport,
                on_fallback=on_fallback,
            )

        session.get.assert_called_once()
        jwplayer_resolve.assert_not_called()
        ytdlp_resolve.assert_called_once()
        assert ytdlp_resolve.call_args.args[0] == "https://streamcash.to/embed/testvideoid"
        on_fallback.assert_called_once_with(
            "extractor_fallback", "streamcash.to", "ExtractError: streamcash: no HLS source in the player configuration"
        )
        assert exc_info.value.failure == ExtractionFailure(
            layer="custom",
            category=CATEGORY_NO_STREAM_URL,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="unsupported_host",
        )
        for text in (str(exc_info.value), str(exc_info.value.__cause__), "".join(traceback.format_exception(exc_info.value))):
            assert not any(secret in text for secret in ("testtoken0000", "cdn.example", "_SECRET", broken))

    def test_dood_yt_routes_to_dood_extractor(self):
        assert HOST_RULES["dood.yt"] == HostRule("custom", dood.resolve)

    def test_lycoris_hosts_route_to_lycoris_extractor(self):
        assert HOST_RULES["lycoris.cafe"] == HostRule("custom", lycoris.resolve)
        assert HOST_RULES["www.lycoris.cafe"] == HostRule("custom", lycoris.resolve)

    def test_playmate_hosts_route_to_playmate_extractor(self):
        assert HOST_RULES["playmate.to"] == HostRule("custom", playmate.resolve)
        assert HOST_RULES["www.playmate.to"] == HostRule("custom", playmate.resolve)

    def test_uqload_hosts_route_to_uqload_extractor(self):
        assert HOST_RULES["uqload.is"] == HostRule("custom", uqload.resolve)
        assert HOST_RULES["www.uqload.is"] == HostRule("custom", uqload.resolve)

    def test_flyf_hosts_route_to_flyf_extractor(self):
        assert HOST_RULES["flyf.lat"] == HostRule("custom", flyf.resolve)
        assert HOST_RULES["www.flyf.lat"] == HostRule("custom", flyf.resolve)

    def test_morencius_hosts_route_to_jwplayer(self):
        assert HOST_RULES["morencius.com"] == HostRule("jwplayer")
        assert HOST_RULES["www.morencius.com"] == HostRule("jwplayer")

    def test_pixeldrain_hosts_route_to_ytdlp(self):
        assert HOST_RULES["pixeldrain.com"].mode == "ytdlp"
        assert HOST_RULES["www.pixeldrain.com"].mode == "ytdlp"

    def test_mega_hosts_marked_unsupported_as_encrypted(self):
        assert HOST_RULES["mega.nz"] == HostRule("unsupported", reason="encrypted_host")
        assert HOST_RULES["www.mega.nz"] == HostRule("unsupported", reason="encrypted_host")

    def test_mega_fails_fast_without_extraction_attempts(self):
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve") as mock_jw,
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(UnsupportedHostError, match="mega.nz") as exc_info,
        ):
            resolve("https://mega.nz/embed/#!abc!key", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert not isinstance(exc_info.value, JavaScriptRequiredError)
        mock_jw.assert_not_called()
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    def test_failure_messages_use_host_not_embed_url(self):
        embed_url = "https://unknownhost.tv/embed/abc"
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError(f"no video URL in {embed_url!r}")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception(f"Unsupported URL: {embed_url}")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(embed_url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert embed_url not in str(exc_info.value)
        assert "unknownhost.tv" in str(exc_info.value)
        exc_text = on_fallback.call_args[0][2]
        assert embed_url not in exc_text
        assert "unknownhost.tv" in exc_text

    def test_exc_text_redacts_other_signed_urls(self):
        embed_url = "https://player.example/e/abc"
        exc = TimeoutError(f"Timeout while fetching {embed_url} -> https://cdn.example/master.m3u8?token=SECRET")
        text = _exc_text(exc, embed_url, "player.example")
        assert embed_url not in text
        assert "-> " in text and text.startswith("TimeoutError: Timeout while fetching player.example")
        assert "SECRET" not in text
        assert "cdn.example/master.m3u8?token=<redacted>" in text

    def test_signed_url_in_failure_messages_redacted(self):
        embed_url = "https://unknownhost.tv/embed/abc"
        signed = "https://cdn.example/master.m3u8?token=SECRET&expires=999"
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError(f"Timeout while fetching {signed}")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception(f"HTTP 403 for {signed}")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(embed_url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        native_text, final_text = on_fallback.call_args[0][2], str(exc_info.value)
        assert "SECRET" not in native_text and "999" not in native_text
        assert "cdn.example/master.m3u8?token=<redacted>&expires=<redacted>" in native_text
        assert final_text == MESSAGES["extract"]["all_failed_exc"].format(
            host="unknownhost.tv", exc="ExtractError: " + MESSAGES["ytdlp"]["unknown"]
        )

    @pytest.mark.parametrize("host", ["streamwish.com", "unknownhost.tv"], ids=["known-jwplayer", "generic"])
    def test_relative_source_after_redirect_resolves_without_fallback(self, host):
        reply = FakeResponse('sources: [{file:"media/master.m3u8"}]', final_url="https://b.example/player/v2/index.html")
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp:
            stream = resolve(
                f"https://{host}/e/abc", _REFERER, transport=FakeTransport().script(reply), on_fallback=on_fallback
            )
        assert stream.default.url == "https://b.example/player/v2/media/master.m3u8"
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()


_EMBED_SECRETS = ("c5user", "c5pass", "player.example:8443", "c5path", "c5query", "c5bare", "c5frag")


def _leaked(*shown: object) -> list[str]:
    text = "".join(str(part) for part in shown).lower()
    return [secret for secret in _EMBED_SECRETS if secret in text]


@pytest.mark.unit
class TestEmbedHostReporting:
    _TAIL = "/e/C5Path?sig=C5Query&C5Bare#C5Frag"
    _FULL = f"https://player.example:8443{_TAIL}"

    @pytest.fixture
    def extract_info(self, monkeypatch):
        mock = MagicMock(name="extract_info", return_value={})
        monkeypatch.setattr(YoutubeDL, "extract_info", mock)
        return mock

    @pytest.mark.parametrize(
        "url",
        [
            _FULL,
            f"https://player.example{_TAIL}",
            "https://player.example/e/C5Path?C5Bare",
            "https://player.example/e/C5Path?=C5Query",
            "https://player.example/e/C5Path#C5Frag",
            "https://player.example/e/C5Path",
        ],
        ids=["port", "no-port", "bare", "nameless", "fragment", "path"],
    )
    def test_unknown_host_failing_in_both_layers_shows_the_host_only(self, extract_info, url):
        on_fallback = MagicMock()
        transport = FakeTransport().script("")
        with pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=transport, on_fallback=on_fallback)

        on_fallback.assert_called_once_with(
            "jwplayer_fallback",
            "player.example",
            "ExtractError: " + MESSAGES["jwplayer"]["no_video_url"],
        )
        assert str(exc_info.value) == MESSAGES["extract"]["all_failed_exc"].format(
            host="player.example",
            exc="ExtractError: " + MESSAGES["ytdlp"]["no_info"],
        )
        assert exc_info.value.failure == ExtractionFailure(
            layer="jwplayer",
            category=CATEGORY_PARSER_DRIFT,
            http_status=None,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category=CATEGORY_NO_STREAM_URL,
            fallback_http_status=None,
        )
        assert transport.urls == [url]
        extract_info.assert_called_once_with(url, download=False)

    def test_unknown_host_notice_is_safe_when_the_fallback_works(self, extract_info):
        extract_info.return_value = {"url": "https://cdn.example/v.mp4"}
        on_fallback = MagicMock()

        stream = resolve(self._FULL, _REFERER, transport=FakeTransport().script(""), on_fallback=on_fallback)

        assert stream.default.url == "https://cdn.example/v.mp4"
        extract_info.assert_called_once_with(self._FULL, download=False)
        on_fallback.assert_called_once()
        event, host, text = on_fallback.call_args.args
        assert (event, host) == ("jwplayer_fallback", "player.example")
        assert text == "ExtractError: " + MESSAGES["jwplayer"]["no_video_url"]
        assert _leaked(text) == []

    @pytest.mark.parametrize("mode", ["custom", "jwplayer"])
    def test_known_host_keeps_www_and_both_layers_get_the_full_url(self, mode):
        url = f"https://www.known.example:8443{self._TAIL}"
        native = MagicMock(side_effect=ValueError(f"{url!r} then {url} then {url!r}"))
        on_fallback, options = MagicMock(), ExtractOptions()
        with (
            patch.dict(HOST_RULES, {"www.known.example": HostRule(mode, native if mode == "custom" else None)}),
            patch("alt_ani_core.extract.jwplayer.resolve", native),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=ValueError(url)) as ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, options=options, on_fallback=on_fallback)

        host = "www.known.example"
        on_fallback.assert_called_once_with("extractor_fallback", host, f"ValueError: {host} then {host} then {host}")
        assert str(exc_info.value) == MESSAGES["extract"]["all_failed"].format(host=host)
        native.assert_called_once_with(url, _REFERER, _TRANSPORT)
        ytdlp.assert_called_once_with(url, _REFERER, options)

    def test_ytdlp_rule_shows_the_host_only(self):
        url = f"https://www.cda.pl{self._TAIL}"
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=ValueError(f"no formats in {url!r}")) as ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert str(exc_info.value) == MESSAGES["extract"]["ytdlp_failed"].format(
            host="www.cda.pl", exc="ExtractError: " + MESSAGES["ytdlp"]["unknown"]
        )
        ytdlp.assert_called_once_with(url, _REFERER, None)
        on_fallback.assert_not_called()

    def test_empty_embed_url_is_not_used_as_a_pattern(self):
        assert _exc_text(ValueError("no route"), "", "unknown-host") == "ValueError: no route"

    def test_leak_check_ignores_unrelated_digits_and_finds_real_markers(self):
        assert _leaked("c5-tests/session_20261230_111213_128443.log") == []
        assert _leaked("https://PLAYER.example:8443/e/c5PATH") == ["player.example:8443", "c5path"]


@pytest.fixture
def layers(monkeypatch):
    native, jwplayer, ytdlp = (MagicMock(name=name, return_value=_STREAM) for name in ("native", "jwplayer", "ytdlp"))
    monkeypatch.setitem(HOST_RULES, "www.mp4upload.com", HostRule("custom", native))
    monkeypatch.setitem(HOST_RULES, "2001:db8::1", HostRule("custom", native))
    monkeypatch.setattr("alt_ani_core.extract.jwplayer.resolve", jwplayer)
    monkeypatch.setattr("alt_ani_core.extract.ytdlp_resolver.resolve", ytdlp)
    return {"custom": native, "jwplayer": jwplayer, "ytdlp": ytdlp}


@pytest.mark.unit
class TestRoutingByHostname:
    @pytest.mark.parametrize(
        ("url", "layer"),
        [
            ("https://www.mp4upload.com/embed-x.html", "custom"),
            ("https://www.mp4upload.com:443/embed-x.html", "custom"),
            ("https://www.mp4upload.com:8443/embed-x.html", "custom"),
            ("HTTPS://WWW.MP4Upload.com:8443/Embed-X.html?sig=A%2Fb&x=1&x=2&bare#f", "custom"),
            ("https://www.mp4upload.com.:8443/e/x?sig=A%2Fb&x=1&x=2&bare#f", "custom"),
            ("https://[2001:DB8::1]:8443/e/x", "custom"),
            ("https://streamwish.com./e/x", "jwplayer"),
            ("https://player.example./e/x", "jwplayer"),
            ("https://streamwish.com:8443/e/x", "jwplayer"),
            ("https://player.example:8443/e/x?sig=A%2Fb&x=1&x=2#f", "jwplayer"),
            ("https://player.example/@user/x?next=a@b", "jwplayer"),
            ("https://player.example:8443/www.mp4upload.com/x", "jwplayer"),
            ("https://video.sibnet.ru:8443/shell.php?videoid=1", "ytdlp"),
        ],
    )
    def test_port_and_case_do_not_change_the_rule_and_the_url_stays_whole(self, layers, url, layer):
        on_fallback = MagicMock()
        assert resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback) is _STREAM
        last = None if layer == "ytdlp" else _TRANSPORT
        layers.pop(layer).assert_called_once_with(url, _REFERER, last)
        for other in layers.values():
            other.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize(
        "authority", ["mega.nz", "mega.nz:443", "MEGA.nz:8443", "www.mega.nz:443", "mega.nz.", "MEGA.nz.:443"]
    )
    def test_unsupported_host_is_refused_with_any_port(self, layers, authority):
        on_fallback = MagicMock()
        with pytest.raises(UnsupportedHostError) as exc_info:
            resolve(f"https://{authority}/e/x", _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        host = authority.lower().split(":")[0]
        assert str(exc_info.value) == MESSAGES["extract"]["encrypted_host"].format(host=host)
        assert exc_info.value.failure == ExtractionFailure(layer="unsupported", category="unsupported_host")
        for mock in (*layers.values(), on_fallback):
            mock.assert_not_called()

    @pytest.mark.parametrize(
        ("url", "sent"),
        [
            ("https://ebd.cda.pl/800x450/abc12", "https://www.cda.pl/video/abc12"),
            ("https://ebd.cda.pl:443/800x450/abc12", "https://ebd.cda.pl:443/800x450/abc12"),
            ("https://ebd.cda.pl:8443/800x450/abc12", "https://ebd.cda.pl:8443/800x450/abc12"),
            ("https://ebd.cda.pl./800x450/abc12", "https://ebd.cda.pl./800x450/abc12"),
            ("https://ebd.cda.pl.:443/800x450/abc12", "https://ebd.cda.pl.:443/800x450/abc12"),
            ("https://www.cda.pl:8443/video/abc12", "https://www.cda.pl:8443/video/abc12"),
        ],
    )
    def test_cda_goes_straight_to_ytdlp_and_an_explicit_port_is_not_rewritten(self, layers, url, sent):
        assert resolve(url, _REFERER, transport=_TRANSPORT) is _STREAM
        layers["ytdlp"].assert_called_once_with(sent, _REFERER, None)
        layers["jwplayer"].assert_not_called()

    @pytest.mark.parametrize(
        ("url", "layer", "event"),
        [
            ("https://www.mp4upload.com.:8443/e/x?sig=A%2Fb&x=1&x=2&bare#f", "custom", "extractor_fallback"),
            ("https://streamwish.com./e/x", "jwplayer", "extractor_fallback"),
            ("https://player.example./e/x", "jwplayer", "jwplayer_fallback"),
        ],
    )
    def test_trailing_dot_keeps_the_fallback_kind_and_the_url(self, layers, url, layer, event):
        layers[layer].side_effect = ValueError("no url")
        on_fallback = MagicMock()
        assert resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback) is _STREAM
        assert [c.args[0] for c in on_fallback.call_args_list] == [event]
        layers[layer].assert_called_once_with(url, _REFERER, _TRANSPORT)
        layers["ytdlp"].assert_called_once_with(url, _REFERER, None)

    def test_native_mp4upload_requests_the_address_with_its_trailing_dot(self):
        url = "https://www.mp4upload.com.:8443/e/x?sig=A%2Fb&x=1&x=2&bare#f"
        transport = FakeTransport().script("player.src('https://cdn.example/v.mp4')")
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as ytdlp:
            stream = resolve(url, _REFERER, transport=transport)
        assert stream.default.url == "https://cdn.example/v.mp4"
        assert transport.urls == [url]
        ytdlp.assert_not_called()


_REFUSED_EMBEDS = {
    "login": "https://C5User:C5Pass@player.example:8443/e/C5Path?sig=C5Query&C5Bare#C5Frag",
    "known-host-login": "https://C5User:C5Pass@mega.nz/e/C5Path",
    "user-only": "https://C5User@www.mp4upload.com/C5Path",
    "empty-userinfo": "https://@www.cda.pl/C5Path",
    "parameter-in-host": "https://player.example&sig=C5Query/e",
    "backslash": "https://player.example\\C5Path/e",
    "encoded-at": "https://C5User%40player.example/e",
    "bad-port": "https://player.example:C5Pass/e",
    "broken-ipv6": "https://[::1/C5Path",
    "control-char": "https://player.example/\nC5Path",
    "surrogate": "https://player.example/\ud800C5Path",
    "protocol-relative": "//player.example/C5Path",
    "not-text": None,
}


@pytest.mark.unit
class TestRefusedEmbedUrl:
    @pytest.mark.parametrize("url", _REFUSED_EMBEDS.values(), ids=_REFUSED_EMBEDS.keys())
    def test_refused_before_any_layer_runs_and_without_leaking(self, layers, url):
        on_fallback = MagicMock()
        with pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)

        err = exc_info.value
        assert type(err) is NoStreamError
        assert err.args == (MESSAGES["extract"]["invalid_embed_url"],)
        assert err.failure == ExtractionFailure(layer="embed", category=CATEGORY_NO_STREAM_URL)
        assert (err.__cause__, err.__context__) == (None, None)
        assert _leaked(err, repr(err), err.args, *traceback.format_exception(err)) == []
        for mock in (*layers.values(), on_fallback):
            mock.assert_not_called()

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_an_interrupted_operation_wins_over_the_refusal(self, interrupt):
        with pytest.raises(interrupt):
            resolve(_REFUSED_EMBEDS["login"], _REFERER, transport=_TRANSPORT, check=MagicMock(side_effect=interrupt()))

    def test_a_cancelled_token_wins_over_the_refusal(self):
        cancel = CancelToken()
        cancel.cancel()
        with pytest.raises(OperationCancelled):
            resolve(_REFUSED_EMBEDS["login"], _REFERER, transport=_TRANSPORT, cancel=cancel)


@pytest.mark.unit
class TestEveryHostRule:
    @pytest.mark.parametrize("form", ["{h}", "{h}:443", "{h}:8443", "{h}.", "{H}.:443", "{h}.:8443"])
    def test_port_case_and_trailing_dot_share_one_health_key_and_family(self, form):
        for host in HOST_RULES:
            plain = host_of_url(f"https://{host}/e/x")
            key = host_of_url(f"https://{form.format(h=host, H=host.upper())}/e/x")
            assert (key, resolver_family(key)) == (plain, resolver_family(host))


@pytest.mark.unit
class TestMp4uploadRelativeSource:
    _URL = "https://www.mp4upload.com/embed-abc.html?in=EMBED_SECRET"
    _FINAL = "https://b.example/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"

    def test_relative_source_after_redirect_resolves_without_fallback(self):
        reply = FakeResponse("player.src('../media/video.mp4?t=MEDIA_TOKEN')", final_url=self._FINAL)
        transport = FakeTransport().script(reply)
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp:
            stream = resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)
        assert stream.default.url == "https://b.example/player/media/video.mp4?t=MEDIA_TOKEN"
        assert transport.urls == [self._URL]
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize(
        ("source", "final_url"),
        [
            ("#MEDIA_TOKEN.mp4", _FINAL),
            ("/media/video.mp4?t=MEDIA_TOKEN", "https://user:DOC_SECRET@b.example/player"),
            ("https://cdn.example:MEDIA_TOKEN/video.mp4", _FINAL),
        ],
        ids=["fragment", "inherited-login", "bad-port"],
    )
    def test_rejected_source_falls_back_without_leaking(self, source, final_url, leaked_markers):
        transport = FakeTransport().script(FakeResponse(f"player.src('{source}')", final_url=final_url))
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("nope")) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)

        assert transport.urls == [self._URL]
        mock_ytdlp.assert_called_once_with(self._URL, _REFERER, None)
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args.args
        assert (event, host) == ("extractor_fallback", "www.mp4upload.com")
        failure = exc_info.value.failure
        assert (failure.layer, failure.category, failure.used_fallback) == ("custom", CATEGORY_PARSER_DRIFT, True)
        assert leaked_markers(exc_text, exc_info.value) == []
        shown = exc_text + "".join(traceback.format_exception(exc_info.value))
        assert [s for s in ("DOC_SECRET", "DOC_FRAGMENT", "MEDIA_TOKEN", "b.example") if s in shown] == []


@pytest.mark.unit
class TestStreamtapeRelativeSource:
    _URL = "https://streamtape.com/e/abc?in=EMBED_SECRET"
    _FINAL = "https://b.example/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"

    @pytest.mark.parametrize("host", ["streamtape.com", "www.streamtape.com", "streamtape.to", "streamtape.xyz"])
    def test_relative_source_after_redirect_resolves_without_fallback(self, host):
        embed_url = f"https://{host}/e/abc"
        reply = FakeResponse("robotlink.innerHTML = '../get_video?id=a' + '&token=MEDIA_TOKEN'", final_url=self._FINAL)
        transport = FakeTransport().script(reply)
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp:
            stream = resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)
        assert stream.default.url == "https://b.example/player/get_video?id=a&token=MEDIA_TOKEN"
        assert stream.default.headers["Referer"] == embed_url
        assert transport.urls == [embed_url]
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    def test_rejected_source_falls_back_once_without_leaking(self, leaked_markers):
        body = "robotlink.innerHTML = 'https://cdn.example:URL_SECRET/get_video?id=a' + '&token=MEDIA_TOKEN'"
        transport = FakeTransport().script(FakeResponse(body, final_url=self._FINAL))
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("nope")) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)

        assert transport.urls == [self._URL]
        mock_ytdlp.assert_called_once_with(self._URL, _REFERER, None)
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args.args
        assert (event, host) == ("extractor_fallback", "streamtape.com")
        failure = exc_info.value.failure
        assert (failure.layer, failure.category, failure.used_fallback) == ("custom", CATEGORY_PARSER_DRIFT, True)
        assert leaked_markers(exc_text, exc_info.value) == []
        shown = exc_text + "".join(traceback.format_exception(exc_info.value))
        assert [s for s in ("DOC_SECRET", "DOC_FRAGMENT", "URL_SECRET", "MEDIA_TOKEN", "b.example") if s in shown] == []


@pytest.mark.unit
class TestUqloadRelativeSource:
    _FINAL = "https://b.example/player/v2/index.html?sig=DOC_SECRET#DOC_FRAGMENT"

    @pytest.mark.parametrize("host", ["uqload.is", "www.uqload.is"])
    def test_relative_source_after_redirect_resolves_without_fallback(self, host):
        embed_url = f"https://{host}/e/abc"
        transport = FakeTransport().script(FakeResponse('file: "../media/v.mp4?t=MEDIA_TOKEN"', final_url=self._FINAL))
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp:
            stream = resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)
        assert stream.default.url == "https://b.example/player/media/v.mp4?t=MEDIA_TOKEN"
        assert stream.default.headers["Referer"] == embed_url
        assert [(request.method, request.url) for request in transport.requests] == [("POST", f"https://{host}/dl")]
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize(
        ("host", "source", "final_url"),
        [
            pytest.param("uqload.is", "https://cdn.example:MEDIA_TOKEN/v.mp4", _FINAL, id="bad-port"),
            pytest.param(
                "www.uqload.is", "/v.mp4?t=MEDIA_TOKEN", "https://user:DOC_SECRET@b.example/dl", id="www-inherited-login"
            ),
        ],
    )
    def test_rejected_source_falls_back_once_without_leaking(self, host, source, final_url, leaked_markers):
        embed_url = f"https://{host}/e/abc?in=EMBED_SECRET"
        transport = FakeTransport().script(FakeResponse(f'file: "{source}"', final_url=final_url))
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("nope")) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)

        assert [(request.method, request.url) for request in transport.requests] == [("POST", f"https://{host}/dl")]
        mock_ytdlp.assert_called_once_with(embed_url, _REFERER, None)
        on_fallback.assert_called_once()
        event, reported_host, exc_text = on_fallback.call_args.args
        assert (event, reported_host) == ("extractor_fallback", host)
        failure = exc_info.value.failure
        assert (failure.layer, failure.category, failure.used_fallback) == ("custom", CATEGORY_PARSER_DRIFT, True)
        assert leaked_markers(exc_text, exc_info.value) == []
        shown = exc_text + "".join(traceback.format_exception(exc_info.value))
        assert [s for s in ("DOC_SECRET", "DOC_FRAGMENT", "MEDIA_TOKEN", "b.example") if s in shown] == []


_API_EMBEDS = {
    "vidara": "https://ykfrtza.com/e/abc",
    "playmate": "https://playmate.to/embed/abc",
    "lycoris": "https://lycoris.cafe/embed?id=1&episode=2",
    "flyf": "https://flyf.lat/embed/abc",
    "flyf-www": "https://www.flyf.lat/embed/abc",
}
_API_REFUSED = {
    "vidara": {"streaming_url": "https://cdn.example:PORT_SECRET/PATH_SECRET.m3u8?t=QUERY_SECRET"},
    "playmate": {"sx": "https://USER_SECRET:PASS_SECRET@cdn.example/hls/master.txt"},
    "lycoris": {"episodeInfo": {"primarySource": {"FHD": "/PATH_SECRET/v.mp4?t=QUERY_SECRET"}}},
    "flyf": {
        "url": "https://USER_SECRET:PASS_SECRET@cdn.example:PORT_SECRET/PATH_SECRET?t=QUERY_SECRET#FRAGMENT_SECRET",
        "token": "TOKEN_SECRET",
    },
    "flyf-www": {"url": "https://cdn.example/PATH_SECRET", "token": "a/TOKEN_SECRET"},
}


@pytest.mark.unit
class TestApiStreamUrlContract:
    @pytest.mark.parametrize(
        ("api", "body", "url"),
        [
            ("vidara", {"streaming_url": "https://cdn.example/a.m3u8?t=1&t=2"}, "https://cdn.example/a.m3u8?t=1&t=2"),
            ("playmate", {"sx": "https://cdn.example/hls/a/master.txt"}, "https://cdn.example/hls/a/master.txt"),
            (
                "lycoris",
                {"episodeInfo": {"primarySource": {"FHD": "/media/v.mp4", "HD": "https://cdn.example/hd.mp4"}}},
                "https://cdn.example/hd.mp4",
            ),
            ("flyf", {"url": "https://cdn.example/base/", "token": "tok"}, "https://cdn.example/base/raw/tok"),
            ("flyf-www", {"url": "https://cdn.example/base/", "token": "tok"}, "https://cdn.example/base/raw/tok"),
        ],
        ids=["vidara", "playmate", "lycoris-mixed", "flyf", "flyf-www"],
    )
    def test_usable_answer_needs_no_fallback(self, api, body, url):
        on_fallback = MagicMock()
        transport = FakeTransport().script(json.dumps(body))
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp:
            stream = resolve(_API_EMBEDS[api], _REFERER, transport=transport, on_fallback=on_fallback)
        assert [v.url for v in stream.variants] == [url]
        assert len(transport.requests) == 1
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize("api", _API_REFUSED)
    def test_refused_answer_falls_back_once_with_the_embed_url(self, api):
        embed_url = _API_EMBEDS[api]
        on_fallback = MagicMock()
        transport = FakeTransport().script(json.dumps(_API_REFUSED[api]))
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp:
            stream = resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)
        assert stream is _STREAM
        assert len(transport.requests) == 1
        mock_ytdlp.assert_called_once_with(embed_url, _REFERER, None)
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args.args
        assert (event, host) == ("extractor_fallback", embed_url.split("/")[2])
        assert exc_text == f"ExtractError: {MESSAGES[api.removesuffix('-www')]['no_stream_url']}"

    @pytest.mark.parametrize("api", _API_REFUSED)
    def test_failed_fallback_keeps_both_causes_without_leaking(self, api):
        on_fallback = MagicMock()
        transport = FakeTransport().script(json.dumps(_API_REFUSED[api]))
        with (
            patch(
                "alt_ani_core.extract.ytdlp_resolver.resolve",
                side_effect=ExtractError("Unsupported URL", "unsupported_host"),
            ) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(_API_EMBEDS[api], _REFERER, transport=transport, on_fallback=on_fallback)

        mock_ytdlp.assert_called_once()
        on_fallback.assert_called_once()
        assert len(transport.requests) == 1
        assert exc_info.value.failure == ExtractionFailure(
            layer="custom",
            category=CATEGORY_NO_STREAM_URL,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="unsupported_host",
        )
        shown = repr(on_fallback.call_args) + repr(exc_info.value) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown and "cdn.example" not in shown


_DOOD_PAGE = "<script>$.get('/pass_md5/12/abc'); makePlay('?token=tok123');</script>"


def _mp4upload_page(url: str) -> str:
    return f'{{"file": "{base64.b64encode(url.encode()).decode()}"}}'


def _mp4upload_player_src(url: str) -> str:
    return f"player.src('{url}')"


_MP4UPLOAD_EMBED = "https://www.mp4upload.com/embed-abc.html"
_MP4UPLOAD_MALFORMED = [
    pytest.param(_MP4UPLOAD_EMBED, [page(url)], CATEGORY_PARSER_DRIFT, id=f"mp4upload-{variant}-{case}")
    for case, url in {
        "space": "https://cdn.example/PATH_SECRET/episode 6.mp4?t=QUERY_SECRET#FRAGMENT_SECRET",
        "port-zero": "https://cdn.example:0/PATH_SECRET/video.mp4",
        "login": "https://USER_SECRET:pw@cdn.example/video.mp4",
        "bad-port": "https://cdn.example:PORT_SECRET/video.mp4",
    }.items()
    for variant, page in (("player-src", _mp4upload_player_src), ("base64", _mp4upload_page))
]


@pytest.mark.unit
class TestNativeStreamUrlContract:
    _DOOD = "https://dood.yt/e/abc"
    _MP4UPLOAD = _MP4UPLOAD_EMBED
    _REFUSED = [
        pytest.param(_DOOD, [_DOOD_PAGE, "<html>BODY_SECRET https://cdn.example/v</html>"], CATEGORY_NO_STREAM_URL, id="dood"),
        pytest.param(
            _MP4UPLOAD,
            [_mp4upload_page("https://USER_SECRET:pw@cdn.example:PORT_SECRET/PATH_SECRET.mp4?t=QUERY_SECRET")],
            CATEGORY_PARSER_DRIFT,
            id="mp4upload",
        ),
        *_MP4UPLOAD_MALFORMED,
    ]

    @pytest.mark.parametrize(
        ("embed_url", "replies", "url"),
        [
            (_DOOD, [_DOOD_PAGE, "https://cdn.example/v~\n"], "https://cdn.example/v~?token=tok123&expiry=1000000"),
            (
                _DOOD,
                [_DOOD_PAGE, "https://cdn.example/v?a=1#t=5"],
                "https://cdn.example/v?a=1&token=tok123&expiry=1000000#t=5",
            ),
            (_MP4UPLOAD, [_mp4upload_page("https://cdn.example/media/v.mp4")], "https://cdn.example/media/v.mp4"),
            (_MP4UPLOAD, [_mp4upload_page("https://cdn.example/media/v%206.mp4")], "https://cdn.example/media/v%206.mp4"),
            (_MP4UPLOAD, [_mp4upload_player_src("https://cdn.example/v%206.mp4")], "https://cdn.example/v%206.mp4"),
        ],
        ids=[
            "dood",
            "dood-query-fragment",
            "mp4upload",
            "mp4upload-base64-encoded-space",
            "mp4upload-player-src-encoded-space",
        ],
    )
    def test_usable_answer_needs_no_fallback(self, embed_url, replies, url):
        on_fallback = MagicMock()
        transport = FakeTransport().script(*replies)
        with (
            patch("alt_ani_core.extract.dood.time.time", return_value=1000.0),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
        ):
            stream = resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)
        assert [v.url for v in stream.variants] == [url]
        assert len(transport.requests) == len(replies)
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize(("embed_url", "replies", "category"), _REFUSED)
    def test_refused_answer_falls_back_once_with_the_embed_url(self, embed_url, replies, category):
        on_fallback = MagicMock()
        transport = FakeTransport().script(*replies)
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp:
            stream = resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)
        assert stream is _STREAM
        assert len(transport.requests) == len(replies)
        mock_ytdlp.assert_called_once_with(embed_url, _REFERER, None)
        on_fallback.assert_called_once()
        assert on_fallback.call_args.args[:2] == ("extractor_fallback", embed_url.split("/")[2])

    @pytest.mark.parametrize(("embed_url", "replies", "category"), _REFUSED)
    def test_failed_fallback_keeps_both_causes_without_leaking(self, embed_url, replies, category):
        on_fallback = MagicMock()
        transport = FakeTransport().script(*replies)
        with (
            patch(
                "alt_ani_core.extract.ytdlp_resolver.resolve",
                side_effect=ExtractError("Unsupported URL", "unsupported_host"),
            ) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(embed_url, _REFERER, transport=transport, on_fallback=on_fallback)

        mock_ytdlp.assert_called_once()
        on_fallback.assert_called_once()
        assert len(transport.requests) == len(replies)
        assert exc_info.value.failure == ExtractionFailure(
            layer="custom",
            category=category,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="unsupported_host",
        )
        shown = repr(on_fallback.call_args) + repr(exc_info.value) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown and "cdn.example" not in shown


@pytest.mark.unit
class TestDoodEmbedRestriction:
    _URL = "https://dood.yt/e/testfilecode?token=SECRET"
    _BODY = "Video embed restricted for this domain"

    @pytest.mark.parametrize("final_url", ["", "https://b.example/SECRET?sig=SECRET#SECRET"], ids=["direct", "redirected"])
    def test_refusal_ends_the_attempt_without_any_fallback(self, final_url):
        transport = FakeTransport().script(FakeResponse(self._BODY, final_url=final_url))
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)

        assert transport.urls == [self._URL]
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()
        err = exc_info.value
        assert type(err) is NoStreamError
        assert err.failure == ExtractionFailure(
            layer="custom",
            category=CATEGORY_NO_STREAM_URL,
            http_status=None,
            used_fallback=False,
            fallback_layer=None,
            fallback_category=None,
            fallback_http_status=None,
        )
        assert isinstance(err.__cause__, FinalExtractError)
        assert str(err) == MESSAGES["dood"]["embed_restricted"]
        for text in (str(err), str(err.__cause__)):
            assert not any(leak in text for leak in ("testfilecode", "SECRET", "b.example", self._BODY))

    @pytest.mark.parametrize(
        ("body", "final_url", "key"),
        [
            ("<html>nothing here</html>", "https://b.example/SECRET?sig=SECRET#SECRET", "no_pass_md5"),
            ("$.get('/pass_md5/1/abc')", "https://b.example:SECRET/e", "bad_base_url"),
        ],
        ids=["unrecognised-page", "unusable-final-address"],
    )
    def test_other_failures_after_a_redirect_still_fall_back(self, body, final_url, key):
        transport = FakeTransport().script(FakeResponse(body, final_url=final_url))
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("nope")) as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)

        assert transport.urls == [self._URL]
        mock_ytdlp.assert_called_once_with(self._URL, _REFERER, None)
        on_fallback.assert_called_once()
        event, host, exc_text = on_fallback.call_args.args
        assert (event, host) == ("extractor_fallback", "dood.yt")
        failure = exc_info.value.failure
        assert (failure.layer, failure.category, failure.used_fallback) == ("custom", CATEGORY_PARSER_DRIFT, True)
        shown = exc_text + "".join(traceback.format_exception(exc_info.value))
        assert [leak for leak in ("testfilecode", "SECRET", "b.example") if leak in shown] == []
        cause = exc_info.value.__cause__
        assert (type(cause), str(cause)) == (ExtractError, MESSAGES["dood"][key])

    def test_refusal_in_the_pass_md5_answer_also_ends_the_attempt(self):
        transport = FakeTransport().script(_DOOD_PAGE, self._BODY)
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(self._URL, _REFERER, transport=transport, on_fallback=on_fallback)

        assert len(transport.requests) == 2
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()
        assert isinstance(exc_info.value.__cause__, FinalExtractError)
        assert exc_info.value.failure == ExtractionFailure(layer="custom", category=CATEGORY_NO_STREAM_URL)

    def test_cancel_during_the_refused_request_wins_over_the_refusal(self):
        cancel = CancelToken()

        def _cancel_then_refuse(_request):
            cancel.cancel()
            return self._BODY

        transport = FakeTransport().script(_cancel_then_refuse)
        with pytest.raises(OperationCancelled):
            resolve(self._URL, _REFERER, transport=transport, cancel=cancel)

    def test_stale_operation_wins_over_the_refusal(self):
        check = MagicMock(side_effect=[None, StaleSessionError()])
        with pytest.raises(StaleSessionError):
            resolve(self._URL, _REFERER, transport=FakeTransport().script(self._BODY), check=check)

    @pytest.mark.parametrize("page", ["<html><body>no player here</body></html>", f"<html><body>{_BODY}</body></html>"])
    def test_unrecognised_page_still_falls_back_to_ytdlp(self, page):
        on_fallback = MagicMock()
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM) as mock_ytdlp:
            stream = resolve(self._URL, _REFERER, transport=FakeTransport().script(page), on_fallback=on_fallback)
        assert stream is _STREAM
        mock_ytdlp.assert_called_once()
        on_fallback.assert_called_once()


_CUSTOM_URL = "https://mp4upload.com/embed-abc.html"
_UNKNOWN_URL = "https://unknownhost.tv/embed/abc"
_YTDLP_URL = "https://pixeldrain.com/u/abc123"


@pytest.mark.unit
class TestEngineInterrupts:
    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_interrupt_from_custom_resolver_propagates_without_fallback(self, interrupt):
        on_fallback = MagicMock()
        with (
            patch.dict(
                "alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", MagicMock(side_effect=interrupt()))}
            ),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(interrupt),
        ):
            resolve(_CUSTOM_URL, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    @pytest.mark.parametrize("url", ["https://streamwish.com/e/abc", _UNKNOWN_URL])
    def test_interrupt_from_jwplayer_propagates_without_fallback(self, interrupt, url):
        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=interrupt()),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(interrupt),
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_interrupt_from_ytdlp_is_not_wrapped_as_no_stream(self, interrupt):
        with patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=interrupt()), pytest.raises(interrupt):
            resolve(_YTDLP_URL, _REFERER, transport=_TRANSPORT)

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    def test_interrupt_from_the_fallback_is_not_wrapped_as_no_stream(self, interrupt):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError("no url")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=interrupt()),
            pytest.raises(interrupt),
        ):
            resolve(_UNKNOWN_URL, _REFERER, transport=_TRANSPORT)

    @pytest.mark.parametrize("url", [_CUSTOM_URL, _UNKNOWN_URL, _YTDLP_URL, "https://mega.nz/embed/abc"])
    def test_cancelled_token_raises_before_any_resolver_runs(self, url):
        cancel = CancelToken()
        cancel.cancel()
        custom_fn = MagicMock()
        on_fallback = MagicMock()
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", custom_fn)}),
            patch("alt_ani_core.extract.jwplayer.resolve") as mock_jw,
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(OperationCancelled),
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback, cancel=cancel)
        custom_fn.assert_not_called()
        mock_jw.assert_not_called()
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    def test_cancel_during_custom_resolver_stops_before_fallback(self):
        cancel = CancelToken()

        def _cancel_then_fail(embed_url, referer, transport):
            cancel.cancel()
            raise ValueError("parse error")

        on_fallback = MagicMock()
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", _cancel_then_fail)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(OperationCancelled),
        ):
            resolve(_CUSTOM_URL, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback, cancel=cancel)
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize("url", ["https://streamwish.com/e/abc", _UNKNOWN_URL])
    def test_cancel_during_jwplayer_stops_before_fallback(self, url):
        cancel = CancelToken()

        def _cancel_then_fail(embed_url, referer, transport):
            cancel.cancel()
            raise ValueError("no url")

        on_fallback = MagicMock()
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=_cancel_then_fail),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve") as mock_ytdlp,
            pytest.raises(OperationCancelled),
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback, cancel=cancel)
        mock_ytdlp.assert_not_called()
        on_fallback.assert_not_called()

    def test_live_token_does_not_block_the_fallback(self):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ValueError("no url")),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", return_value=_STREAM),
        ):
            assert resolve(_UNKNOWN_URL, _REFERER, transport=_TRANSPORT, cancel=CancelToken()) is _STREAM


@pytest.mark.unit
class TestFailureDiagnosticsAttrs:
    def test_failure_is_an_extraction_failure_record(self):
        with pytest.raises(UnsupportedHostError) as exc_info:
            resolve("https://mega.nz/embed/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure == ExtractionFailure(layer="unsupported", category="unsupported_host")

    def test_unsupported_host_tags_layer_and_category(self):
        with pytest.raises(UnsupportedHostError) as exc_info:
            resolve("https://mega.nz/embed/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.layer == "unsupported"
        assert exc_info.value.failure.category == "unsupported_host"
        assert exc_info.value.failure.http_status is None
        assert exc_info.value.failure.used_fallback is False

    def test_custom_extractor_tagged_category_propagates_when_ytdlp_also_fails(self):
        failing_fn = MagicMock(side_effect=ExtractError("bad shape", CATEGORY_PARSER_DRIFT))
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", failing_fn)}),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.layer == "custom"
        assert exc_info.value.failure.category == CATEGORY_PARSER_DRIFT
        assert exc_info.value.failure.used_fallback is True
        assert exc_info.value.failure.fallback_layer == "ytdlp"
        assert exc_info.value.failure.fallback_category == "unknown"

    def test_jwplayer_rule_mode_tags_layer_jwplayer(self):
        with (
            patch.dict("alt_ani_core.extract.HOST_RULES", {"streamwish.com": HostRule("jwplayer")}),
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ExtractError("no url", CATEGORY_NO_STREAM_URL)),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://streamwish.com/e/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.layer == "jwplayer"
        assert exc_info.value.failure.category == CATEGORY_NO_STREAM_URL

    def test_unknown_host_both_fail_tags_layer_jwplayer_from_first_attempt(self):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=HttpStatusError(403)),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("Unsupported URL")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.layer == "jwplayer"
        assert exc_info.value.failure.category == "http_error"
        assert exc_info.value.failure.http_status == 403
        assert exc_info.value.failure.used_fallback is True
        assert exc_info.value.failure.fallback_layer == "ytdlp"

    def test_unsupported_host_has_no_fallback_fields(self):
        with pytest.raises(UnsupportedHostError) as exc_info:
            resolve("https://mega.nz/embed/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.fallback_layer is None
        assert exc_info.value.failure.fallback_category is None
        assert exc_info.value.failure.fallback_http_status is None

    def test_timeout_classified_as_timeout_category(self):
        with (
            patch.dict(
                "alt_ani_core.extract.HOST_RULES",
                {"mp4upload.com": HostRule("custom", MagicMock(side_effect=TransportTimeout()))},
            ),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == "timeout"

    def test_dns_failure_classified_as_network_error_category(self):
        with (
            patch.dict(
                "alt_ani_core.extract.HOST_RULES",
                {"mp4upload.com": HostRule("custom", MagicMock(side_effect=NetworkError()))},
            ),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == "network_error"

    def test_json_decode_failure_classified_as_parser_drift(self):
        json_exc = DecodeError()
        with (
            patch.dict(
                "alt_ani_core.extract.HOST_RULES", {"mp4upload.com": HostRule("custom", MagicMock(side_effect=json_exc))}
            ),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == "parser_drift"

    def test_unclassifiable_exception_falls_back_to_unknown(self):
        with (
            patch.dict(
                "alt_ani_core.extract.HOST_RULES",
                {"mp4upload.com": HostRule("custom", MagicMock(side_effect=RuntimeError("boom")))},
            ),
            patch("alt_ani_core.extract.ytdlp_resolver.resolve", side_effect=Exception("ytdlp fail")),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://mp4upload.com/embed-abc.html", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == "unknown"


def _ytdlp_transport_raises(exc: Exception):
    """Fails yt-dlp at its transport layer so its real extractor and exception wrapping still run."""

    def _urlopen(self, req, *args, **kwargs):
        raise exc

    return patch.object(YoutubeDL, "urlopen", _urlopen)


def _ytdlp_serves(pages: dict[str, bytes], requested: list[str]):
    """resolve() swallows the error of an unexpected request, so ``requested`` keeps it visible."""

    def _urlopen(self, req, *args, **kwargs):
        url = req if isinstance(req, str) else req.url
        requested.append(url)
        if url not in pages:
            raise AssertionError("unexpected yt-dlp request")
        return Response(io.BytesIO(pages[url]), url, {"Content-Type": "text/html; charset=utf-8"}, status=200)

    return patch.object(YoutubeDL, "urlopen", _urlopen)


def _ytdlp_http_error(status: int) -> YtdlpHTTPError:
    return YtdlpHTTPError(Response(io.BytesIO(b""), "https://example.invalid/", {}, status=status))


@pytest.mark.unit
class TestRealYtdlpFailureDiagnostics:
    def test_ytdlp_only_route_keeps_http_status_through_real_wrapping(self):
        with _ytdlp_transport_raises(_ytdlp_http_error(403)), pytest.raises(NoStreamError) as exc_info:
            resolve("https://www.cda.pl/video/abc123", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.layer == "ytdlp"
        assert exc_info.value.failure.category == "http_error"
        assert exc_info.value.failure.http_status == 403
        assert exc_info.value.failure.used_fallback is False
        assert exc_info.value.failure.fallback_layer is None

    def test_ytdlp_only_route_timeout_is_not_flattened(self):
        with (
            _ytdlp_transport_raises(YtdlpTransportError(cause=TimeoutError("timed out"))),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://www.cda.pl/video/abc123", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == "timeout"

    def test_cda_page_without_formats_is_no_stream_url(self):
        page = b'<html><head><meta property="og:title" content="Sample"></head><body></body></html>'
        requested: list[str] = []
        with (
            _ytdlp_serves({"https://www.cda.pl/video/abc123/vfilm": page}, requested),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://ebd.cda.pl/800x450/abc123", _REFERER, transport=_TRANSPORT)
        assert requested == ["https://www.cda.pl/video/abc123/vfilm"]
        assert exc_info.value.failure == ExtractionFailure(
            layer="ytdlp", category=CATEGORY_NO_STREAM_URL, http_status=None, used_fallback=False
        )

    @pytest.mark.parametrize("mode", ["custom", "jwplayer"])
    def test_known_host_fallback_on_an_unsupported_page_is_unsupported_host(self, mode):
        url = "https://known.example/e/abc"
        native = MagicMock(side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT))
        on_fallback = MagicMock()
        requested: list[str] = []
        with (
            patch.dict(HOST_RULES, {"known.example": HostRule(mode, native if mode == "custom" else None)}),
            patch("alt_ani_core.extract.jwplayer.resolve", native),
            _ytdlp_serves({url: b"<html><head><title>Sample</title></head><body></body></html>"}, requested),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert exc_info.value.failure == ExtractionFailure(
            layer=mode,
            category=CATEGORY_PARSER_DRIFT,
            http_status=None,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category="unsupported_host",
            fallback_http_status=None,
        )
        assert exc_info.value.__cause__ is native.side_effect
        assert requested == [url]
        native.assert_called_once()
        on_fallback.assert_called_once()

    def test_unknown_host_keeps_primary_and_fallback_causes_separately(self):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT)),
            _ytdlp_transport_raises(YtdlpTransportError(cause=ConnectionResetError("reset"))),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)
        err = exc_info.value
        assert (err.failure.layer, err.failure.category, err.failure.http_status) == ("jwplayer", CATEGORY_PARSER_DRIFT, None)
        assert (err.failure.fallback_layer, err.failure.fallback_category, err.failure.fallback_http_status) == (
            "ytdlp",
            "network_error",
            None,
        )
        assert err.failure.used_fallback is True

    def test_unknown_host_fallback_http_status_is_kept(self):
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT)),
            _ytdlp_transport_raises(_ytdlp_http_error(503)),
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve("https://unknownhost.tv/embed/abc", _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == CATEGORY_PARSER_DRIFT
        assert exc_info.value.failure.fallback_category == "http_error"
        assert exc_info.value.failure.fallback_http_status == 503


_NEUTRAL_URL = "https://neutral.example/e/EmbedPathC5b?sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b"
_LANDING_URL = "https://final-c5.example/PathC5b/LastC5b?sig=NamedC5b&BareC5b#FragC5b"


def _ytdlp_lands_elsewhere(status: int, requested: list[str]):
    def _urlopen(self, req, *args, **kwargs):
        requested.append(req if isinstance(req, str) else req.url)
        page = io.BytesIO(b"<html><head><title>FreeC5b</title></head><body></body></html>")
        headers = {"Content-Type": "text/html; charset=utf-8", "Set-Cookie": "sid=CookieC5b"}
        response = Response(page, _LANDING_URL, headers, status=status, reason="ReasonC5b")
        if status >= 400:
            raise YtdlpHTTPError(response)
        return response

    return patch.object(YoutubeDL, "urlopen", _urlopen)


def _nested_http_error(status: int) -> DownloadError:
    inner = _ytdlp_http_error(status)
    return DownloadError(f"FreeC5b {_LANDING_URL}", exc_info=(type(inner), inner, None))


_READING_ERRORS = {
    "unsupported": (lambda: UnsupportedError(_LANDING_URL), "unsupported_host", None, Signal.SOFT),
    "http-404": (lambda: _ytdlp_http_error(404), "http_error", 404, Signal.FILE),
    "nested-http-503": (lambda: _nested_http_error(503), "http_error", 503, Signal.TRANSIENT),
    "timeout": (lambda: TimeoutError(f"FreeC5b {_LANDING_URL}"), "timeout", None, Signal.TRANSIENT),
    "foreign": (lambda: RuntimeError(f"FreeC5b {_LANDING_URL}"), "unknown", None, Signal.SOFT),
}


def _unreadable_info(exc: Exception) -> tuple[dict, list[bool]]:
    started: list[bool] = []

    def _formats():
        started.append(True)
        yield {"url": _GOOD_URL, "height": 480, "protocol": "https"}
        raise exc

    return {"formats": LazyList(_formats())}, started


@pytest.mark.unit
class TestYtdlpErrorsStayInsideTheAdapter:
    @pytest.fixture(params=["ytdlp", "custom", "jwplayer", None], ids=["ytdlp", "custom", "jwplayer", "unknown-host"])
    def fail(self, request, monkeypatch, leaked_markers):
        """Checks what every route shares and returns only the yt-dlp part of the failure."""
        mode = request.param
        native = MagicMock(side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT))
        monkeypatch.setattr("alt_ani_core.extract.jwplayer.resolve", native)
        if mode is not None:
            monkeypatch.setitem(HOST_RULES, "neutral.example", HostRule(mode, native if mode == "custom" else None))

        def _fail() -> tuple[str | None, int | None, str]:
            on_fallback = MagicMock()
            with pytest.raises(NoStreamError) as exc_info:
                resolve(_NEUTRAL_URL, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
            err = exc_info.value
            assert leaked_markers(err, on_fallback.call_args_list) == []
            assert type(err.__context__) is ExtractError
            failure = err.failure
            if mode == "ytdlp":
                native.assert_not_called()
                on_fallback.assert_not_called()
                assert (failure.layer, failure.used_fallback, failure.fallback_layer) == ("ytdlp", False, None)
                assert err.__cause__ is err.__context__
                return failure.category, failure.http_status, str(err)

            native.assert_called_once()
            event = "extractor_fallback" if mode else "jwplayer_fallback"
            on_fallback.assert_called_once_with(event, "neutral.example", "ExtractError: no url")
            assert (failure.layer, failure.category, failure.http_status) == (mode or "jwplayer", CATEGORY_PARSER_DRIFT, None)
            assert (failure.used_fallback, failure.fallback_layer) == (True, "ytdlp")
            assert err.__cause__ is (native.side_effect if mode else err.__context__)
            if mode:
                assert str(err) == MESSAGES["extract"]["all_failed"].format(host="neutral.example")
            return failure.fallback_category, failure.fallback_http_status, f"{err} {err.__context__}"

        return _fail

    @pytest.mark.parametrize(
        ("status", "category", "requests"),
        [(200, "unsupported_host", [_NEUTRAL_URL, _LANDING_URL]), (403, "http_error", [_NEUTRAL_URL])],
        ids=["redirect", "http-403"],
    )
    def test_real_failure_shows_only_our_reason(self, fail, status, category, requests):
        requested: list[str] = []
        with _ytdlp_lands_elsewhere(status, requested):
            found, http_status, text = fail()
        assert requested == requests
        assert (found, http_status) == (category, 403 if status == 403 else None)
        assert MESSAGES["ytdlp"][category].format(status=status) in text

    @pytest.mark.parametrize("name", ["unsupported", "http-404", "foreign"])
    def test_error_raised_while_reading_the_result_keeps_its_classification(self, fail, name):
        make, category, http_status, _signal = _READING_ERRORS[name]
        info, started = _unreadable_info(make())
        with patch.object(YoutubeDL, "extract_info", return_value=info) as extract_info:
            found, found_status, text = fail()
        extract_info.assert_called_once()
        assert started == [True]
        assert (found, found_status) == (category, http_status)
        assert MESSAGES["ytdlp"][category].format(status=http_status) in text

    @pytest.mark.parametrize(("make", "category", "http_status", "signal"), _READING_ERRORS.values(), ids=_READING_ERRORS)
    def test_error_raised_while_reading_the_result_gives_the_right_health_signal(self, make, category, http_status, signal):
        info, started = _unreadable_info(make())
        with patch.object(YoutubeDL, "extract_info", return_value=info), pytest.raises(NoStreamError) as exc_info:
            resolve(_YTDLP_URL, _REFERER, transport=_TRANSPORT)
        failure = exc_info.value.failure
        assert started == [True]
        assert failure == ExtractionFailure(layer="ytdlp", category=category, http_status=http_status)
        fields = {name: value for name, value in asdict(failure).items() if name != "fallback_layer"}
        assert classify_failure("pixeldrain.com", **fields) is signal

    @pytest.mark.parametrize("category", ["PathC5b", "no_info"])
    def test_category_invented_by_a_foreign_error_is_unknown(self, fail, monkeypatch, category):
        foreign = RuntimeError("foreign")
        foreign.category = category
        monkeypatch.setattr("alt_ani_core.extract.ytdlp_resolver.resolve", MagicMock(side_effect=foreign))
        found, http_status, text = fail()
        assert (found, http_status) == ("unknown", None)
        assert MESSAGES["ytdlp"]["unknown"] in text

    def test_unexpected_adapter_error_keeps_its_classification_but_not_its_text(self, fail, monkeypatch):
        foreign = HttpStatusError(404)
        foreign.args = (f"FreeC5b {_LANDING_URL}",)
        monkeypatch.setattr("alt_ani_core.extract.ytdlp_resolver.resolve", MagicMock(side_effect=foreign))
        category, http_status, text = fail()
        assert (category, http_status) == ("http_error", 404)
        assert MESSAGES["ytdlp"]["http_error"].format(status=404) in text


_NATIVE_TAIL = "e/EmbedPathC5b?sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b"


@pytest.mark.unit
class TestNativeErrorsStayFreeOfTheEmbed:
    @pytest.fixture(
        params=[
            ("streamwish.com", "jwplayer", "jwplayer", "extractor_fallback"),
            ("www.mp4upload.com", "mp4upload", "custom", "extractor_fallback"),
            ("generic.example", "jwplayer", "jwplayer", "jwplayer_fallback"),
        ],
        ids=["known-jwplayer", "known-custom", "generic"],
    )
    def route(self, request):
        return request.param

    @pytest.fixture
    def extract_info(self, monkeypatch):
        mock = MagicMock(name="extract_info", return_value={})
        monkeypatch.setattr(YoutubeDL, "extract_info", mock)
        return mock

    def test_failure_in_both_layers_keeps_a_safe_cause(self, route, extract_info, leaked_markers):
        host, extractor, layer, event = route
        url = f"https://{host}:8443/{_NATIVE_TAIL}"
        transport, on_fallback = FakeTransport().script(""), MagicMock()
        with pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=transport, on_fallback=on_fallback)

        err = exc_info.value
        assert leaked_markers(err, on_fallback.call_args_list) == []
        native_text = MESSAGES[extractor]["no_video_url"]
        on_fallback.assert_called_once_with(event, host, f"ExtractError: {native_text}")
        assert transport.urls == [url]
        extract_info.assert_called_once_with(url, download=False)
        assert err.failure == _after_fallback(layer, CATEGORY_PARSER_DRIFT)
        known = event == "extractor_fallback"
        assert type(err.__cause__) is ExtractError
        assert str(err.__cause__) == (native_text if known else MESSAGES["ytdlp"]["no_info"])
        assert str(err.__context__) == MESSAGES["ytdlp"]["no_info"]

    def test_undecodable_api_answer_stays_out_of_the_kept_cause(self, extract_info, leaked_markers):
        url = "https://ykfrtza.com/e/abc"
        transport, on_fallback = FakeTransport().script('{"streaming_url": "BodyC5b"'), MagicMock()
        with pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=transport, on_fallback=on_fallback)

        err = exc_info.value
        assert [(request.method, request.url) for request in transport.requests] == [("POST", "https://ykfrtza.com/api/stream")]
        on_fallback.assert_called_once_with("extractor_fallback", "ykfrtza.com", "DecodeError: decode_error")
        extract_info.assert_called_once_with(url, download=False)
        assert err.failure == _after_fallback("custom", CATEGORY_PARSER_DRIFT)
        assert type(err.__cause__) is DecodeError
        assert (err.__cause__.__cause__, err.__cause__.__context__) == (None, None)
        assert str(err.__context__) == MESSAGES["ytdlp"]["no_info"]
        assert leaked_markers(err, on_fallback.call_args_list) == []

    def test_working_fallback_gets_the_unchanged_address(self, route, extract_info, leaked_markers):
        host, extractor, _layer, event = route
        url = f"https://{host}:8443/{_NATIVE_TAIL}"
        extract_info.return_value = {"url": "https://cdn.example/v.mp4?sig=a%2Fb"}
        on_fallback = MagicMock()

        stream = resolve(url, _REFERER, transport=FakeTransport().script(""), on_fallback=on_fallback)

        assert stream.default.url == "https://cdn.example/v.mp4?sig=a%2Fb"
        extract_info.assert_called_once_with(url, download=False)
        on_fallback.assert_called_once_with(event, host, f"ExtractError: {MESSAGES[extractor]['no_video_url']}")
        assert leaked_markers(on_fallback.call_args_list) == []


_INVALID_FORMATS = [
    {"url": "https://USER_SECRET:PASS_SECRET@cdn.example/v.mp4", "height": 720, "protocol": "https"},
    {
        "url": "https://cdn.example:PORT_SECRET/PATH_SECRET.mp4?t=QUERY_SECRET#FRAGMENT_SECRET",
        "height": 1080,
        "protocol": "https",
    },
]


def _after_fallback(layer: str, category: str) -> ExtractionFailure:
    return ExtractionFailure(
        layer=layer,
        category=category,
        used_fallback=True,
        fallback_layer="ytdlp",
        fallback_category=CATEGORY_NO_STREAM_URL,
    )


_YTDLP_ROUTES = {
    "ytdlp-only": ("https://www.cda.pl/video/abc", ExtractionFailure(layer="ytdlp", category=CATEGORY_NO_STREAM_URL)),
    "custom": ("https://ykfrtza.com/e/abc", _after_fallback("custom", CATEGORY_NO_STREAM_URL)),
    "jwplayer": ("https://streamwish.com/e/abc", _after_fallback("jwplayer", CATEGORY_PARSER_DRIFT)),
    "unknown-host": ("https://unknownhost.example/e/abc", _after_fallback("jwplayer", CATEGORY_PARSER_DRIFT)),
}


@pytest.mark.unit
class TestYtdlpStreamUrlContract:
    """The yt-dlp adapter itself is never mocked here."""

    @pytest.mark.parametrize(("url", "failure"), _YTDLP_ROUTES.values(), ids=_YTDLP_ROUTES)
    def test_valid_format_among_invalid_ones_is_returned(self, url, failure):
        good = {"url": "https://cdn.example/480.mp4", "height": 480, "protocol": "https"}
        info = {**_INVALID_FORMATS[-1], "formats": [good, *_INVALID_FORMATS]}
        on_fallback = MagicMock()
        with patch.object(YoutubeDL, "extract_info", return_value=info) as extract_info:
            stream = resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert [(v.label, v.url) for v in stream.variants] == [("480p", good["url"])]
        extract_info.assert_called_once()
        assert on_fallback.call_count == failure.used_fallback

    @pytest.mark.parametrize(("url", "failure"), _YTDLP_ROUTES.values(), ids=_YTDLP_ROUTES)
    def test_only_invalid_formats_fail_without_leaking(self, url, failure):
        info = {**_INVALID_FORMATS[-1], "formats": _INVALID_FORMATS}
        on_fallback = MagicMock()
        with (
            patch.object(YoutubeDL, "extract_info", return_value=info) as extract_info,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert exc_info.value.failure == failure
        extract_info.assert_called_once()
        assert on_fallback.call_count == failure.used_fallback
        shown = repr(on_fallback.call_args) + repr(exc_info.value) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown and "cdn.example" not in shown

    @pytest.mark.parametrize(
        ("playlists", "expected"),
        [
            ([(720, "720.m3u8"), (1080, "1080.m3u8")], {"720p": "720.m3u8", "1080p": "1080.m3u8"}),
            ([(720, "720.m3u8"), (1080, "https://cdn.example:0/bad.m3u8")], {"720p": "720.m3u8"}),
            ([(720, "720.m3u8"), (720, "https://cdn.example:0/bad.m3u8")], {"720p": "720.m3u8"}),
        ],
        ids=["valid", "invalid-best-quality", "invalid-copy-of-the-same-quality"],
    )
    def test_hls_master_parsed_by_the_real_ytdlp(self, playlists, expected):
        url = "https://unknownhost.example/hls/master"
        entries = [
            f"#EXT-X-STREAM-INF:BANDWIDTH={(i + 1) * 1000000},RESOLUTION={height}x{height}\n{uri}\n"
            for i, (height, uri) in enumerate(playlists)
        ]
        pages = {
            url: ("#EXTM3U\n" + "".join(entries)).encode(),
            "https://unknownhost.example/hls/720.m3u8": b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n1.ts\n#EXT-X-ENDLIST\n",
        }
        with (
            patch("alt_ani_core.extract.jwplayer.resolve", side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT)),
            _ytdlp_serves(pages, []),
        ):
            stream = resolve(url, _REFERER, transport=_TRANSPORT)
        assert {v.label: v.url for v in stream.variants} == {
            label: f"https://unknownhost.example/hls/{name}" for label, name in expected.items()
        }
        assert stream.default.label == list(expected)[-1]


_GOOD_URL = "https://cdn.example/480.mp4"
_REFUSED_URL = "https://USER_SECRET:PASS_SECRET@cdn.example:PORT_SECRET/PATH_SECRET.mp4?t=QUERY_SECRET#FRAGMENT_SECRET"


def _variants(*urls: object, default: int = 0) -> Stream:
    variants = tuple(StreamVariant(url, StreamProtocol.PROGRESSIVE, label=f"{i}p") for i, url in enumerate(urls, 1))
    return Stream(variants, default_index=default)


# the default variant is fine, so a check of the default alone lets this one through
_REFUSED_STREAM = _variants(_GOOD_URL, _REFUSED_URL)

_NATIVE_ROUTES = {
    "custom": ("https://native.example/e/abc", "custom", "extractor_fallback"),
    "jwplayer": ("https://streamwish.com/e/abc", "jwplayer", "extractor_fallback"),
    "unknown-host": (_UNKNOWN_URL, "jwplayer", "jwplayer_fallback"),
}


@pytest.mark.unit
class TestDispatchedStreamContract:
    @pytest.fixture
    def native(self, monkeypatch):
        """Stands in for the custom resolver and JWPlayer alike; every route reaches exactly one of them."""
        mock = MagicMock(name="native")
        monkeypatch.setitem(HOST_RULES, "native.example", HostRule("custom", mock))
        monkeypatch.setattr("alt_ani_core.extract.jwplayer.resolve", mock)
        return mock

    @pytest.fixture
    def ytdlp(self, monkeypatch):
        mock = MagicMock(name="ytdlp")
        monkeypatch.setattr("alt_ani_core.extract.ytdlp_resolver.resolve", mock)
        return mock

    @pytest.mark.parametrize(
        "stream",
        [
            pytest.param(_variants(_REFUSED_URL), id="only-variant"),
            pytest.param(_variants(_GOOD_URL, _GOOD_URL, _REFUSED_URL), id="last-not-default"),
            pytest.param(_variants(_REFUSED_URL, _GOOD_URL), id="default"),
            pytest.param(_variants(_REFUSED_URL, _GOOD_URL, default=1), id="first-not-default"),
            pytest.param(_variants(_GOOD_URL, _REFUSED_URL, _GOOD_URL), id="middle"),
            pytest.param(_variants(_REFUSED_URL, _REFUSED_URL), id="all"),
        ],
    )
    def test_one_refused_variant_fails_the_ytdlp_rule_without_fallback(self, native, ytdlp, stream):
        ytdlp.return_value = stream
        on_fallback = MagicMock()
        with pytest.raises(NoStreamError) as exc_info:
            resolve(_YTDLP_URL, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert exc_info.value.failure == ExtractionFailure(layer="ytdlp", category=CATEGORY_NO_STREAM_URL)
        ytdlp.assert_called_once()
        native.assert_not_called()
        on_fallback.assert_not_called()
        self._assert_nothing_leaked(exc_info.value)

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("", id="empty"),
            pytest.param("/media/video.mp4", id="relative"),
            pytest.param("//cdn.example/video.mp4", id="no-scheme"),
            pytest.param("--script=synthetic", id="player-option"),
            pytest.param("file:///tmp/example", id="file"),
            pytest.param("ftp://cdn.example/video.mp4", id="ftp"),
            pytest.param("https://cdn.example:0/video.mp4", id="port-zero"),
            pytest.param("https://cdn.example:/video.mp4", id="port-empty"),
            pytest.param("https://cdn.example:INVALID/video.mp4", id="port-not-a-number"),
            pytest.param("https://user:password@cdn.example/video.mp4", id="login"),
            pytest.param("https://[2001:db8::1", id="broken-ipv6"),
            pytest.param("https://cdn.example/a b.mp4", id="raw-space"),
            pytest.param("https://cdn.example/a\x00b.mp4", id="control-character"),
            pytest.param(None, id="not-a-string"),
        ],
    )
    def test_unusable_address_is_refused(self, ytdlp, url):
        ytdlp.return_value = _variants(_GOOD_URL, url)
        with pytest.raises(NoStreamError) as exc_info:
            resolve(_YTDLP_URL, _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == CATEGORY_NO_STREAM_URL

    @pytest.mark.parametrize("route", [*_NATIVE_ROUTES, "ytdlp-only"])
    def test_usable_stream_is_returned_as_the_same_object(self, native, ytdlp, route):
        urls = (
            "http://cdn.example/video",
            "HTTPS://CDN.example/a//b%2Fc%20d/index.m3u8?sig=A%2Fb%3D+x&a=1&a=2#part",
            "https://[2001:db8::1]:8443/manifest.mpd",
        )
        protocols = (StreamProtocol.PROGRESSIVE, StreamProtocol.HLS, StreamProtocol.DASH)
        stream = Stream(
            tuple(StreamVariant(u, p, {"Referer": u}, p.value) for u, p in zip(urls, protocols, strict=True)),
            default_index=2,
        )
        used, unused = (ytdlp, native) if route == "ytdlp-only" else (native, ytdlp)
        used.return_value = stream
        on_fallback = MagicMock()
        url = _YTDLP_URL if route == "ytdlp-only" else _NATIVE_ROUTES[route][0]

        assert resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback) is stream
        assert tuple(v.url for v in stream.variants) == urls
        used.assert_called_once()
        unused.assert_not_called()
        on_fallback.assert_not_called()

    @pytest.mark.parametrize(("url", "layer", "event"), _NATIVE_ROUTES.values(), ids=_NATIVE_ROUTES)
    def test_refused_native_stream_falls_back_once(self, native, ytdlp, url, layer, event):
        native.return_value, ytdlp.return_value = _REFUSED_STREAM, _STREAM
        on_fallback, options = MagicMock(), ExtractOptions()

        assert resolve(url, _REFERER, transport=_TRANSPORT, options=options, on_fallback=on_fallback) is _STREAM
        native.assert_called_once()
        ytdlp.assert_called_once_with(url, _REFERER, options)
        on_fallback.assert_called_once_with(
            event, url.split("/")[2], f"ExtractError: {MESSAGES['extract']['invalid_stream_url']}"
        )

    @pytest.mark.parametrize(
        ("primary", "fallback", "category", "http_status", "fallback_category"),
        [
            pytest.param(
                _REFUSED_STREAM,
                ExtractError("Unsupported URL", "unsupported_host"),
                CATEGORY_NO_STREAM_URL,
                None,
                "unsupported_host",
                id="refused-then-error",
            ),
            pytest.param(
                _REFUSED_STREAM, _REFUSED_STREAM, CATEGORY_NO_STREAM_URL, None, CATEGORY_NO_STREAM_URL, id="both-refused"
            ),
            pytest.param(
                ExtractError("no url", CATEGORY_PARSER_DRIFT),
                _REFUSED_STREAM,
                CATEGORY_PARSER_DRIFT,
                None,
                CATEGORY_NO_STREAM_URL,
                id="parser-drift-then-refused",
            ),
            pytest.param(
                HttpStatusError(404), _REFUSED_STREAM, "http_error", 404, CATEGORY_NO_STREAM_URL, id="http-404-then-refused"
            ),
        ],
    )
    @pytest.mark.parametrize(("url", "layer", "event"), _NATIVE_ROUTES.values(), ids=_NATIVE_ROUTES)
    def test_both_causes_are_kept_when_the_fallback_fails(
        self, native, ytdlp, url, layer, event, primary, fallback, category, http_status, fallback_category
    ):
        native.side_effect, ytdlp.side_effect = [primary], [fallback]
        on_fallback = MagicMock()
        with pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback)
        assert exc_info.value.failure == ExtractionFailure(
            layer=layer,
            category=category,
            http_status=http_status,
            used_fallback=True,
            fallback_layer="ytdlp",
            fallback_category=fallback_category,
        )
        native.assert_called_once()
        ytdlp.assert_called_once()
        assert [c.args[0] for c in on_fallback.call_args_list] == [event]
        self._assert_nothing_leaked(exc_info.value, on_fallback)

    @pytest.mark.parametrize(("url", "layer", "event"), _NATIVE_ROUTES.values(), ids=_NATIVE_ROUTES)
    def test_real_ytdlp_does_not_take_over_the_refusal_as_its_cause(self, native, url, layer, event):
        native.return_value = _REFUSED_STREAM
        page = b"<html><head><title>Sample</title></head><body></body></html>"
        with _ytdlp_serves({url: page}, []), pytest.raises(NoStreamError) as exc_info:
            resolve(url, _REFERER, transport=_TRANSPORT)
        assert exc_info.value.failure.category == CATEGORY_NO_STREAM_URL
        assert exc_info.value.failure.fallback_category == "unsupported_host"

    @pytest.mark.parametrize("interrupt", [OperationCancelled, StaleSessionError])
    @pytest.mark.parametrize("during_callback", [False, True], ids=["in-resolver", "in-callback"])
    @pytest.mark.parametrize(("url", "layer", "event"), _NATIVE_ROUTES.values(), ids=_NATIVE_ROUTES)
    def test_interrupt_wins_over_a_refused_stream(self, native, ytdlp, url, layer, event, during_callback, interrupt):
        cancel, retired = CancelToken(), []

        def _interrupt(*_args):
            if interrupt is OperationCancelled:
                cancel.cancel()
            else:
                retired.append(True)
            return _REFUSED_STREAM

        def _check():
            if retired:
                raise StaleSessionError()

        native.return_value = _REFUSED_STREAM
        on_fallback = MagicMock()
        (on_fallback if during_callback else native).side_effect = _interrupt
        with pytest.raises(interrupt):
            resolve(url, _REFERER, transport=_TRANSPORT, on_fallback=on_fallback, cancel=cancel, check=_check)
        assert on_fallback.call_count == during_callback
        ytdlp.assert_not_called()

    @staticmethod
    def _assert_nothing_leaked(exc: BaseException, on_fallback: MagicMock | None = None) -> None:
        shown, pending, seen = repr(on_fallback and on_fallback.call_args_list), [exc], []
        while pending:
            current = pending.pop()
            if current is None or current in seen:
                continue
            seen.append(current)
            pending += [current.__cause__, current.__context__]
            shown += f"{current}{current!r}{current.args!r}" + "".join(traceback.format_exception(current))
        assert "SECRET" not in shown and "cdn.example" not in shown


_TRACK_HEADERS = {"X-Marker": "HEADER_SECRET"}
_SPLIT_FORMATS = [
    {
        "url": "https://tracks.example/AUDIO_SECRET.m4a?t=QUERY_SECRET",
        "protocol": "https",
        "vcodec": "none",
        "acodec": "mp4a",
        "http_headers": _TRACK_HEADERS,
    },
    {
        "url": "https://tracks.example/VIDEO_SECRET.mp4?t=QUERY_SECRET",
        "protocol": "https",
        "height": 1080,
        "vcodec": "avc1",
        "acodec": "none",
        "http_headers": _TRACK_HEADERS,
    },
]
_SPLIT_INFO = {**_SPLIT_FORMATS[1], "acodec": "mp4a", "requested_formats": _SPLIT_FORMATS[::-1], "formats": _SPLIT_FORMATS}
_TRACK_ROUTES = pytest.mark.parametrize(
    ("url", "failure"), [_YTDLP_ROUTES["ytdlp-only"], _YTDLP_ROUTES["unknown-host"]], ids=["ytdlp-only", "unknown-host"]
)


@pytest.mark.unit
class TestYtdlpIsolatedTracks:
    @_TRACK_ROUTES
    def test_film_with_sound_ends_the_attempt_with_success(self, url, failure):
        film = {"url": _GOOD_URL, "height": 480, "protocol": "https", "vcodec": "avc1", "acodec": "mp4a"}
        on_fallback = MagicMock()
        with patch.object(YoutubeDL, "extract_info", return_value={**_SPLIT_INFO, "formats": [film, *_SPLIT_FORMATS]}):
            stream = resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert [(v.label, v.url) for v in stream.variants] == [("480p", _GOOD_URL)]
        assert stream.default.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT}
        assert on_fallback.call_count == failure.used_fallback

    @_TRACK_ROUTES
    def test_split_tracks_alone_fail_without_leaking(self, url, failure):
        on_fallback = MagicMock()
        with (
            patch.object(YoutubeDL, "extract_info", return_value=_SPLIT_INFO) as extract_info,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert exc_info.value.failure == failure
        extract_info.assert_called_once()
        assert on_fallback.call_count == failure.used_fallback
        shown = repr(on_fallback.call_args) + repr(exc_info.value) + "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown and "tracks.example" not in shown


_MALFORMED_FORMATS = [
    None,
    "ENTRY_SECRET",
    ["NESTED_SECRET"],
    {
        "url": "https://cdn.example:PORT_SECRET/v.mp4",
        "height": "HEIGHT_SECRET",
        "protocol": ["PROTOCOL_SECRET"],
        "http_headers": {"X-Marker": "REFUSED_SECRET"},
    },
    {"url": {"URL_SECRET": 1}, "height": {"HEIGHT_SECRET": 1}, "http_headers": ["HEADER_SECRET"]},
    {"url": "https://tracks.example/a.mp4?t=QUERY_SECRET", "height": True, "vcodec": "none", "acodec": ["CODEC_SECRET"]},
]
_MALFORMED_INFO = {**_MALFORMED_FORMATS[3], "formats": _MALFORMED_FORMATS, "requested_formats": ["PLAN_SECRET"]}


@pytest.mark.unit
class TestYtdlpMalformedMetadata:
    @_TRACK_ROUTES
    def test_film_among_malformed_entries_is_returned_with_its_own_data(self, url, failure):
        signed = "https://cdn.example/720.mp4?b=2&a=1&sig=x%2Fy%3D"
        film = {"url": signed, "height": 720.0, "protocol": "https", "http_headers": {"X-Film": "1", "X-Bad": ["PAIR_SECRET"]}}
        low = {"url": _GOOD_URL, "height": 480, "protocol": "https", "http_headers": ["LIST_SECRET"]}
        info = {**_MALFORMED_INFO, "formats": [low, *_MALFORMED_FORMATS, film]}
        on_fallback = MagicMock()
        with patch.object(YoutubeDL, "extract_info", return_value=info) as extract_info:
            stream = resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert [(v.label, v.url) for v in stream.variants] == [("480p", _GOOD_URL), ("720p", signed)]
        defaults = {"Referer": _REFERER, "User-Agent": USER_AGENT}
        assert [v.headers for v in stream.variants] == [defaults, {**defaults, "X-Film": "1"}]
        assert stream.default is stream.select("best") is stream.variants[1]
        assert "SECRET" not in repr(stream) + repr(on_fallback.call_args)
        extract_info.assert_called_once()
        assert on_fallback.call_count == failure.used_fallback

    @_TRACK_ROUTES
    @pytest.mark.parametrize("info", [_MALFORMED_INFO, ["RESULT_SECRET"]], ids=["entries", "result"])
    def test_only_malformed_metadata_fails_without_leaking(self, url, failure, info):
        on_fallback = MagicMock()
        with (
            patch.object(YoutubeDL, "extract_info", return_value=info) as extract_info,
            pytest.raises(NoStreamError) as exc_info,
        ):
            resolve(url, _REFERER, transport=FakeTransport().script("{}"), on_fallback=on_fallback)
        assert exc_info.value.failure == failure
        extract_info.assert_called_once()
        assert on_fallback.call_count == failure.used_fallback
        chain = [exc_info.value, exc_info.value.__cause__, exc_info.value.__context__]
        shown = repr(on_fallback.call_args) + "".join(f"{exc}{exc!r}{getattr(exc, 'args', '')}" for exc in chain)
        shown += "".join(traceback.format_exception(exc_info.value))
        assert "SECRET" not in shown and "tracks.example" not in shown and "cdn.example" not in shown


_MANIFEST_DIR = "https://unknownhost.example/m"
_MANIFEST_URL = f"{_MANIFEST_DIR}/play?sig=a%2Fb"
_MEDIA_PLAYLIST = b"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n1.ts\n#EXT-X-ENDLIST\n"
_HLS_SOUND = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="snd",NAME="pl",DEFAULT=YES,URI="audio.m3u8"\n'
_DASH_SOUND = ("audio", "a", "mp4a.40.2")
_DASH_PICTURE = ("video", "v", "avc1.64001f")
_DASH_THUMBNAILS = ("image", "t", "")


def _hls_master(*playlists: tuple[int, bool]) -> bytes:
    entries = [
        f'#EXT-X-STREAM-INF:BANDWIDTH={height}000,RESOLUTION={height}x{height},CODECS="avc1.64001f,mp4a.40.2"'
        f"{',AUDIO="snd"' if external_sound else ''}\n{height}.m3u8\n"
        for height, external_sound in playlists
    ]
    return ("#EXTM3U\n" + _HLS_SOUND + "".join(entries)).encode()


def _mpd(*tracks: tuple[str, str, str], segmented: bool = True) -> bytes:
    template = '<SegmentTemplate media="$RepresentationID$-$Number$.m4s" startNumber="1" duration="4" timescale="1"/>'
    sets = [
        f'<AdaptationSet mimeType="{kind}/{"jpeg" if kind == "image" else "mp4"}">{template if segmented else ""}'
        f'<Representation id="{name}" bandwidth="1000" codecs="{codecs}"{" height='720'" if kind == "video" else ""}>'
        f"{'' if segmented else f'<BaseURL>{_MANIFEST_DIR}/{name}.mp4</BaseURL>'}</Representation></AdaptationSet>"
        for kind, name, codecs in tracks
    ]
    return (
        '<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" mediaPresentationDuration="PT8S">'
        f"<Period>{''.join(sets)}</Period></MPD>"
    ).encode()


@pytest.mark.unit
class TestTracksParsedByTheRealYtdlp:
    @pytest.fixture
    def parse(self, monkeypatch):
        monkeypatch.setattr(
            "alt_ani_core.extract.jwplayer.resolve", MagicMock(side_effect=ExtractError("no url", CATEGORY_PARSER_DRIFT))
        )
        reported: list[dict] = []
        real = YoutubeDL.extract_info

        def _extract_info(self, *args, **kwargs):
            reported.append(real(self, *args, **kwargs))
            return reported[-1]

        monkeypatch.setattr(YoutubeDL, "extract_info", _extract_info)

        def _parse(manifest: bytes) -> tuple[dict, Stream | ExtractionFailure]:
            requested: list[str] = []
            playlists = {f"{_MANIFEST_DIR}/{name}.m3u8": _MEDIA_PLAYLIST for name in ("audio", "360", "720")}
            with _ytdlp_serves({_MANIFEST_URL: manifest, **playlists}, requested):
                try:
                    outcome = resolve(_MANIFEST_URL, _REFERER, transport=_TRANSPORT)
                except NoStreamError as exc:
                    outcome = exc.failure
            assert set(requested) <= {_MANIFEST_URL, *playlists}
            (info,) = reported
            return info, outcome

        return _parse

    @staticmethod
    def _codecs(info: dict) -> dict[str, tuple]:
        return {fmt["url"].rpartition("/")[2]: (fmt.get("vcodec"), fmt.get("acodec")) for fmt in info["formats"]}

    def test_hls_playlist_with_external_sound_gives_way_to_one_with_its_own(self, parse):
        info, stream = parse(_hls_master((360, False), (720, True)))
        assert self._codecs(info) == {
            "audio.m3u8": ("none", None),
            "360.m3u8": ("avc1.64001f", "mp4a.40.2"),
            "720.m3u8": ("avc1.64001f", "none"),
        }
        assert {v.label: v.url for v in stream.variants} == {"360p": f"{_MANIFEST_DIR}/360.m3u8"}
        assert stream.default.protocol is StreamProtocol.HLS

    def test_hls_with_external_sound_only_is_no_stream(self, parse):
        info, failure = parse(_hls_master((720, True)))
        assert [fmt["protocol"] for fmt in info["requested_formats"]] == ["m3u8_native", "m3u8_native"]
        assert failure == _after_fallback("jwplayer", CATEGORY_PARSER_DRIFT)

    def test_segmented_dash_with_sound_stays_the_whole_document(self, parse):
        info, stream = parse(_mpd(_DASH_SOUND, _DASH_PICTURE))
        assert {(f["protocol"], f["url"], f["manifest_url"]) for f in (*info["formats"], *info["requested_formats"])} == {
            ("http_dash_segments", _MANIFEST_URL, _MANIFEST_URL)
        }
        assert {(f["vcodec"], f["acodec"]) for f in info["formats"]} == {("none", "mp4a.40.2"), ("avc1.64001f", "none")}
        assert [(v.label, v.url, v.protocol, v.container) for v in stream.variants] == [
            ("720p", _MANIFEST_URL, StreamProtocol.DASH, None)
        ]

    @pytest.mark.parametrize("codecs", [("mp4a.40.2", "avc1.64001f"), ("", "")], ids=["known-codecs", "unknown-codecs"])
    def test_dash_thumbnails_do_not_disqualify_the_film(self, parse, codecs):
        info, stream = parse(_mpd(("audio", "a", codecs[0]), ("video", "v", codecs[1]), _DASH_THUMBNAILS))
        (thumbnails,) = [fmt for fmt in info["formats"] if fmt["protocol"] == "mhtml"]
        assert (thumbnails["url"], thumbnails["vcodec"], thumbnails["acodec"]) == (_MANIFEST_URL, "none", "none")
        assert [(v.label, v.url, v.protocol) for v in stream.variants] == [("720p", _MANIFEST_URL, StreamProtocol.DASH)]

    @pytest.mark.parametrize("image", [None, "jpeg", "avif"])
    @pytest.mark.parametrize("sound", ["mp4a.40.2", ""], ids=["known-sound", "unknown-sound"])
    def test_dash_picture_without_codecs_and_height_is_kept(self, parse, sound, image):
        tracks = [("audio", "a", sound), ("video", "v", ""), *([_DASH_THUMBNAILS] if image else [])]
        manifest = _mpd(*tracks).replace(b" height='720'", b' width="1280" frameRate="24"')
        info, stream = parse(manifest.replace(b"image/jpeg", f"image/{image}".encode()))
        (picture,) = [fmt for fmt in info["formats"] if fmt.get("width")]
        assert (picture.get("height"), picture.get("vcodec"), picture.get("acodec")) == (None, None, None)
        assert sum(fmt["protocol"] == "mhtml" for fmt in info["formats"]) == bool(image)
        assert [(v.label, v.url, v.protocol, v.container) for v in stream.variants] == [
            ("", _MANIFEST_URL, StreamProtocol.DASH, None)
        ]

    @pytest.mark.parametrize(
        ("manifest", "urls"),
        [
            (_mpd(_DASH_SOUND, _DASH_PICTURE, segmented=False), {f"{_MANIFEST_DIR}/a.mp4", f"{_MANIFEST_DIR}/v.mp4"}),
            (_mpd(_DASH_PICTURE), {_MANIFEST_URL}),
            (_mpd(_DASH_SOUND), {_MANIFEST_URL}),
            (_mpd(_DASH_PICTURE, _DASH_THUMBNAILS), {_MANIFEST_URL}),
            (_mpd(_DASH_SOUND, _DASH_THUMBNAILS), {_MANIFEST_URL}),
        ],
        ids=["separate-files", "no-sound", "sound-only", "no-sound-with-thumbnails", "sound-only-with-thumbnails"],
    )
    def test_dash_without_picture_and_sound_under_one_address_is_no_stream(self, parse, manifest, urls):
        info, failure = parse(manifest)
        assert {fmt["url"] for fmt in info["formats"]} == urls
        assert {fmt["manifest_url"] for fmt in info["formats"]} == {_MANIFEST_URL}
        assert failure == _after_fallback("jwplayer", CATEGORY_PARSER_DRIFT)


@pytest.mark.unit
class TestResolverFamily:
    @pytest.mark.parametrize(
        ("host", "family"),
        [
            ("dood.la", "dood"),
            ("dood.yt", "dood"),
            ("vidawra.cc", "vidara"),
            ("morningmarkets.art", "vidara"),
            ("iosbgaigo.com", "vidara"),
            ("ykfrtza.com", "vidara"),
            ("streamcash.to", "streamcash"),
            ("streamcash.to.example", "generic"),
            ("streamtape.to", "streamtape"),
            ("mp4upload.com", "mp4upload"),
            ("lycoris.cafe", "lycoris"),
            ("playmate.to", "playmate"),
            ("uqload.is", "uqload"),
            ("flyf.lat", "flyf"),
            ("streamwish.com", "jwplayer"),
            ("filemoon.sx", "jwplayer"),
            ("cda.pl", "ytdlp"),
            ("sibnet.ru", "ytdlp"),
            ("voe.sx", "unsupported"),
            ("mega.nz", "unsupported"),
            ("completely-unknown-host.example", "generic"),
        ],
    )
    def test_known_and_unknown_hosts(self, host, family):
        assert resolver_family(host) == family

    def test_falls_back_to_www_variant_when_bare_host_missing(self):
        with patch.dict("alt_ani_core.extract.HOST_RULES", {"www.onlywww.example": HostRule("custom", mp4upload.resolve)}):
            assert resolver_family("onlywww.example") == "mp4upload"

    def test_bare_host_takes_priority_over_www_variant(self):
        assert resolver_family("mp4upload.com") == "mp4upload"

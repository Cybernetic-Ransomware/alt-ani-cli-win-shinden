import base64
import json
import re

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import CATEGORY_NO_STREAM_URL, CATEGORY_PARSER_DRIFT, ExtractError, Stream, StreamProtocol
from alt_ani_core.extract.streamcash import resolve
from alt_ani_core.rules.failure import classify_exception, http_status_of
from alt_ani_core.transport.api import HttpStatusError

_EMBED = "https://streamcash.to/embed/testvideoid"
_REFERER = "https://shinden.pl/"
_HLS = {"src": "https://cdn.example/v/index.m3u8", "typ": "application/x-mpegURL"}
_AD_CONFIG = base64.b64encode(json.dumps({**_HLS, "src": "https://ads.example/ad/index.m3u8"}).encode()).decode()
_AD_BLOCKS = (
    '<video src="https://ads.example/ad/index.m3u8"></video>\n'
    f"<script>window.__adCfg='{_AD_CONFIG}';</script>\n"
    '<script>var ad={file:"https://ads.example/ad/index.m3u8"};</script>\n'
)
_AD_PLAYER = f"<script>window.__PCr='{_AD_CONFIG}';</script>"


def _page(config: object) -> str:
    return f"<script>window.__PCr='{base64.b64encode(json.dumps(config).encode()).decode()}';</script>"


@pytest.mark.unit
class TestResolveStreamcash:
    def test_fixture_config_decodes_to_example_hosts_only(self, load_fixture):
        """The shared fixture check sees plain text only, not the Base64 payload."""
        encoded = re.search(r"window\.__PCr='([^']+)'", load_fixture("streamcash_embed.html"))[1]
        hosts = re.findall(r"//([^/\"'\s:?]+)", base64.b64decode(encoded).decode())
        assert hosts and all(host.endswith(".example") for host in hosts)

    def test_main_video_wins_over_preceding_ads(self, fake_session, load_fixture):
        html = load_fixture("streamcash_embed.html").replace("<body>\n", f"<body>\n{_AD_BLOCKS}")
        assert "ads.example" in html
        stream = resolve(_EMBED, _REFERER, fake_session(get=[html]).transport)
        assert stream.default.url.startswith("https://cdn.example/videos/testvideoid/index.m3u8?")

    @pytest.mark.parametrize("wrapper", ["<!-- {} -->", "<template><div>{}</div></template>", "<noscript>{}</noscript>"])
    def test_inert_player_config_is_ignored(self, fake_session, load_fixture, wrapper):
        inert = wrapper.format(_AD_PLAYER)
        html = load_fixture("streamcash_embed.html").replace("<body>", f"<body>{inert}")
        session = fake_session(get=[html, inert])

        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url.startswith("https://cdn.example/videos/testvideoid/index.m3u8?")
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("https://cdn.example:8443/v/INDEX.M3U8?b=%00%20&a=x%2fy", id="port-upper-case-suffix-encoded-query"),
            pytest.param("https://[2001:db8::1]:8443/v/index.m3u8", id="ipv6-port"),
            pytest.param(
                "https://cdn.example/a//b%2Fc/index.m3u8?sig=A%2Fb%3D+x&a=1&a=2#video.mp4", id="signed-query-fragment"
            ),
            pytest.param(
                "https://cdn.example/@user/<a>^b|c/index.m3u8?mail=a@b.example", id="host-forbidden-characters-in-path"
            ),
        ],
    )
    def test_accepted_address_is_kept_unchanged(self, fake_session, url):
        stream = resolve(_EMBED, _REFERER, fake_session(get=[_page({**_HLS, "src": url})]).transport)
        assert stream == Stream.single(url, StreamProtocol.HLS, {"Referer": _EMBED, "User-Agent": USER_AGENT})

    def test_media_type_case_is_ignored(self, fake_session):
        config = {**_HLS, "typ": "APPLICATION/X-MPEGURL"}
        stream = resolve(_EMBED, _REFERER, fake_session(get=[_page(config)]).transport)
        assert stream.default.url == _HLS["src"]

    @pytest.mark.parametrize(
        "html",
        [
            pytest.param(_AD_BLOCKS, id="ads-without-config"),
            pytest.param("<script>window.__PCr='not base64!';</script>", id="invalid-base64"),
            pytest.param("<script>window.__PCr='bm90IGpzb24=';</script>", id="invalid-json"),
            pytest.param(_page([_HLS]), id="not-an-object"),
        ],
    )
    def test_missing_or_broken_config_is_parser_drift(self, fake_session, html):
        with pytest.raises(ExtractError, match="streamcash") as exc_info:
            resolve(_EMBED, _REFERER, fake_session(get=[html]).transport)
        assert exc_info.value.category == CATEGORY_PARSER_DRIFT

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param({"typ": _HLS["typ"], "ad": _HLS["src"]}, id="only-an-ad-source"),
            pytest.param({**_HLS, "src": [_HLS["src"]]}, id="source-not-a-string"),
            pytest.param({**_HLS, "typ": "video/mp4"}, id="not-hls-type"),
            pytest.param({"src": _HLS["src"]}, id="no-type"),
            pytest.param({**_HLS, "typ": [_HLS["typ"]]}, id="type-not-a-string"),
            pytest.param({**_HLS, "typ": f"{_HLS['typ']}; charset=utf-8"}, id="type-with-parameter"),
            pytest.param({**_HLS, "src": "/v/index.m3u8"}, id="no-host"),
            pytest.param({**_HLS, "src": "ftp://cdn.example/v/index.m3u8"}, id="not-http"),
            pytest.param({**_HLS, "src": "https://[cdn.example/v/index.m3u8"}, id="malformed-url"),
            pytest.param({**_HLS, "src": f"{_EMBED}?next=index.m3u8"}, id="embed-page-with-m3u8-in-query"),
            pytest.param({**_HLS, "src": f"{_EMBED}#index.m3u8"}, id="m3u8-only-in-fragment"),
            pytest.param({**_HLS, "src": "https://cdn.example/hls/player.html"}, id="html-in-hls-directory"),
            pytest.param({**_HLS, "src": "https://cdn.example/index.m3u8.html"}, id="m3u8-inside-html-name"),
            pytest.param({**_HLS, "src": "https://cdn.example/hls/manifest.mpd"}, id="dash-in-hls-directory"),
            pytest.param({**_HLS, "src": "https://cdn.example:bad/index.m3u8"}, id="port-not-a-number"),
            pytest.param({**_HLS, "src": "https://cdn.example:70000/index.m3u8"}, id="port-out-of-range"),
            pytest.param({**_HLS, "src": "https://cdn.example/index.m3u8?x=\x00"}, id="raw-nul"),
            pytest.param({**_HLS, "src": "https://cdn.example/index.m3u8?x=a b"}, id="raw-space"),
            pytest.param({**_HLS, "src": "https://cdn.example:0/v.m3u8"}, id="port-zero"),
            pytest.param({**_HLS, "src": "https://cdn.example:/v.m3u8"}, id="port-empty"),
            pytest.param({**_HLS, "src": "https://user:pass@cdn.example/v.m3u8"}, id="login-and-password"),
            pytest.param({**_HLS, "src": "https://user@cdn.example/v.m3u8"}, id="login-only"),
            pytest.param({**_HLS, "src": "https://bad|cdn.example/v.m3u8"}, id="pipe-in-host"),
            pytest.param({**_HLS, "src": "https://<cdn.example>/v.m3u8"}, id="angle-brackets-in-host"),
            pytest.param({**_HLS, "src": "https://cdn.example/a\\b/v.m3u8"}, id="backslash-in-path"),
            pytest.param({**_HLS, "src": "https://cdn.example/\ud800/v.m3u8"}, id="lone-surrogate-in-path"),
        ],
    )
    def test_config_without_usable_source_is_no_stream_url(self, fake_session, config):
        with pytest.raises(ExtractError, match="streamcash") as exc_info:
            resolve(_EMBED, _REFERER, fake_session(get=[_page(config)]).transport)
        assert exc_info.value.category == CATEGORY_NO_STREAM_URL

    def test_refused_main_source_is_not_replaced_by_another_address(self, fake_session):
        other = "https://ads.example/ad/index.m3u8"
        config = {**_HLS, "src": "https://user@cdn.example/v.m3u8", "ad": other, "rz": other, "rzs": [other], "subs": [other]}
        session = fake_session(get=[_AD_BLOCKS + _page(config) + _AD_PLAYER])
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert exc_info.value.category == CATEGORY_NO_STREAM_URL

    def test_http_error_keeps_its_category(self, fake_session):
        session = fake_session(get=[HttpStatusError(403, url=_EMBED)])
        with pytest.raises(HttpStatusError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert classify_exception(exc_info.value) == "http_error"
        assert http_status_of(exc_info.value) == 403

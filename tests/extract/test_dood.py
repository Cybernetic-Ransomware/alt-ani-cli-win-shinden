"""Tests for extract/dood.py — stream URL resolver."""

import traceback
from unittest.mock import call, patch

import pytest

from alt_ani_core.config import USER_AGENT
from alt_ani_core.extract.common import CATEGORY_PARSER_DRIFT, ExtractError, FinalExtractError
from alt_ani_core.extract.dood import resolve
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import StreamProtocol
from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, HttpStatusError

_EMBED = "https://dood.la/e/xyz"
_REFERER = "https://shinden.pl/"

_PAGE_WITH_TOKEN = """
<script>
$.get('/pass_md5/12/abc-DEF_9', function(data) { makePlay(data); });
makePlay('?token=tok123abc');
</script>
"""

_PAGE_NO_TOKEN = """
<script>
$.get('/pass_md5/12/abc-DEF_9', function(data) { makePlay(data); });
</script>
"""

_PAGE_NO_PASS_MD5 = "<html><body>no pass_md5 here</body></html>"

_EMBED_RESTRICTED = "Video embed restricted for this domain"

_PASS_MD5_RESPONSE = "https://d1.dood.video/seg"


@pytest.mark.unit
class TestResolveDood:
    def test_happy_path_url_and_headers(self, fake_session):
        session = fake_session(get=[_PAGE_WITH_TOKEN, _PASS_MD5_RESPONSE])
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            stream = resolve(_EMBED, _REFERER, session.transport)

        assert stream.default.url == "https://d1.dood.video/seg?token=tok123abc&expiry=1000000"
        assert stream.default.headers.get("Referer") == "https://dood.la/"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.labels == ()

    def test_opens_one_extractor_session(self, fake_session):
        session = fake_session(get=[_PAGE_WITH_TOKEN, _PASS_MD5_RESPONSE])
        resolve(_EMBED, _REFERER, session.transport)
        session.transport.open.assert_called_once_with(EXTRACTOR_PROFILE)

    def test_happy_path_second_request_url_and_headers(self, fake_session):
        session = fake_session(get=[_PAGE_WITH_TOKEN, _PASS_MD5_RESPONSE])
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            resolve(_EMBED, _REFERER, session.transport)

        second_call = session.get.call_args_list[1]
        assert second_call == call(
            "https://dood.la/pass_md5/12/abc-DEF_9",
            headers={
                "Referer": _EMBED,
                "User-Agent": second_call.kwargs["headers"]["User-Agent"],
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    def test_no_token_in_page_url_has_no_query(self, fake_session):
        session = fake_session(get=[_PAGE_NO_TOKEN, _PASS_MD5_RESPONSE])
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.url == _PASS_MD5_RESPONSE

    def test_extensionless_url_is_progressive_mp4(self, fake_session):
        session = fake_session(get=[_PAGE_NO_TOKEN, _PASS_MD5_RESPONSE])
        stream = resolve(_EMBED, _REFERER, session.transport)
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"

    def test_no_pass_md5_raises_value_error_after_one_request(self, fake_session):
        session = fake_session(get=[_PAGE_NO_PASS_MD5])
        with pytest.raises(ValueError, match="dood") as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert session.get.call_count == 1
        assert exc_info.value.category == "parser_drift"
        assert not isinstance(exc_info.value, FinalExtractError)

    @pytest.mark.parametrize("body", [_EMBED_RESTRICTED, f"\r\n\t {_EMBED_RESTRICTED} \n"])
    def test_embed_restriction_is_final_after_one_request(self, fake_session, body):
        session = fake_session(get=[body])
        with pytest.raises(FinalExtractError) as exc_info:
            resolve(_EMBED, _REFERER, session.transport)
        assert session.get.call_count == 1
        assert (exc_info.value.category, exc_info.value.http_status) == ("no_stream_url", None)

    def test_bad_base_url_raises_before_http(self, fake_session):
        session = fake_session()
        with pytest.raises(ValueError, match="dood") as exc_info:
            resolve("not-a-url", _REFERER, session.transport)
        session.transport.open.assert_not_called()
        session.get.assert_not_called()
        assert exc_info.value.category == "parser_drift"


@pytest.mark.unit
class TestResolveDoodFixture:
    _EMBED = "https://dood.example/e/testfilecode"

    def test_embed_and_pass_md5_fixtures_resolve_to_tokenized_url(self, fake_session, load_fixture):
        session = fake_session(get=[load_fixture("dood_embed.html"), load_fixture("dood_pass_md5.txt")])
        with patch("alt_ani_core.extract.dood.time.time", return_value=1700000000.0):
            stream = resolve(self._EMBED, _REFERER, session.transport)

        assert stream.default.url == "https://cdn.example/stream/testfilecode~?token=testtokenAbc123&expiry=1700000000000"
        assert stream.default.protocol is StreamProtocol.PROGRESSIVE
        assert stream.default.container == "mp4"
        assert stream.default.headers["Referer"] == "https://dood.example/"
        assert "User-Agent" in stream.default.headers

        embed_call, pass_call = session.get.call_args_list
        assert embed_call.args == (self._EMBED,)
        assert embed_call.kwargs["headers"]["Referer"] == _REFERER
        assert pass_call.args == ("https://dood.example/pass_md5/42-1700000000-testhash/testfilecode",)
        assert pass_call.kwargs["headers"]["Referer"] == self._EMBED
        assert pass_call.kwargs["headers"]["X-Requested-With"] == "XMLHttpRequest"

    @pytest.mark.parametrize("wrapped", [f"<!-- {_EMBED_RESTRICTED} -->", f"<script>var m = '{_EMBED_RESTRICTED}';</script>"])
    def test_restriction_text_inside_a_working_page_is_ignored(self, fake_session, load_fixture, wrapped):
        page = load_fixture("dood_embed.html").replace("</body>", f"{wrapped}</body>")
        session = fake_session(get=[page, load_fixture("dood_pass_md5.txt")])
        stream = resolve(self._EMBED, _REFERER, session.transport)
        assert stream.default.url.startswith("https://cdn.example/stream/testfilecode~?token=testtokenAbc123&expiry=")


_REDIRECTED_EMBED = "https://a.example/e/testfilecode?sig=EMBED_SECRET"
_SECRETS = ("EMBED_SECRET", "PATH_SECRET", "QUERY_SECRET", "FRAGMENT_SECRET", "USER_SECRET", "PORT_SECRET", "HOST_SECRET")


@pytest.mark.unit
class TestResolveDoodAfterRedirect:
    def _resolve(self, load_fixture, embed, final_url, *, pass_final_url=""):
        transport = FakeTransport().script(
            FakeResponse(load_fixture("dood_embed.html"), final_url=final_url),
            FakeResponse(load_fixture("dood_pass_md5.txt"), final_url=pass_final_url),
        )
        with patch("alt_ani_core.extract.dood.time.time", return_value=1700000000.0):
            return resolve(embed, _REFERER, transport), transport

    def _assert_contract(self, stream, transport, *, embed, origin, pass_referer):
        embed_request, pass_request = transport.requests
        assert (embed_request.method, embed_request.url) == ("GET", embed)
        assert embed_request.headers == {"Referer": _REFERER, "User-Agent": USER_AGENT}
        assert (pass_request.method, pass_request.url) == (
            "GET",
            f"{origin}/pass_md5/42-1700000000-testhash/testfilecode",
        )
        assert pass_request.headers == {
            "Referer": pass_referer,
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
        }
        assert [session.profile for session in transport.sessions] == [EXTRACTOR_PROFILE]
        (variant,) = stream.variants
        assert variant.url == "https://cdn.example/stream/testfilecode~?token=testtokenAbc123&expiry=1700000000000"
        assert variant.headers == {"Referer": f"{origin}/", "User-Agent": USER_AGENT}
        assert (variant.protocol, variant.container) == (StreamProtocol.PROGRESSIVE, "mp4")

    @pytest.mark.parametrize(
        ("embed", "final_url", "origin"),
        [
            pytest.param(_REDIRECTED_EMBED, "https://a.example/player/v2/index.html", "https://a.example", id="new-directory"),
            pytest.param(_REDIRECTED_EMBED, "https://b.example/e/testfilecode", "https://b.example", id="new-host"),
            pytest.param(
                "http://a.example/e/testfilecode",
                "https://a.example:8443/e/testfilecode",
                "https://a.example:8443",
                id="scheme-port",
            ),
            pytest.param(
                _REDIRECTED_EMBED, "http://[2001:db8::1]:8080/e/testfilecode", "http://[2001:db8::1]:8080", id="ipv6-port"
            ),
            pytest.param(
                _REDIRECTED_EMBED,
                "https://b.example/PATH_SECRET/x?sig=QUERY_SECRET&u=https://c.example/#FRAGMENT_SECRET",
                "https://b.example",
                id="secrets",
            ),
            pytest.param(_REDIRECTED_EMBED, "https://b.example?sig=QUERY_SECRET", "https://b.example", id="query-without-path"),
        ],
    )
    def test_final_origin_replaces_the_embed_address(self, load_fixture, embed, final_url, origin):
        stream, transport = self._resolve(load_fixture, embed, final_url)
        self._assert_contract(stream, transport, embed=embed, origin=origin, pass_referer=f"{origin}/")

    def test_unchanged_address_keeps_the_embed_url_as_referer(self, load_fixture):
        stream, transport = self._resolve(load_fixture, _REDIRECTED_EMBED, _REDIRECTED_EMBED)
        self._assert_contract(
            stream, transport, embed=_REDIRECTED_EMBED, origin="https://a.example", pass_referer=_REDIRECTED_EMBED
        )

    @pytest.mark.parametrize(
        ("final_url", "origin", "pass_referer"),
        [
            (_REDIRECTED_EMBED, "https://a.example", _REDIRECTED_EMBED),
            ("https://b.example/e/testfilecode", "https://b.example", "https://b.example/"),
        ],
        ids=["embed-not-redirected", "embed-redirected"],
    )
    def test_redirect_of_the_second_request_does_not_change_the_origin(self, load_fixture, final_url, origin, pass_referer):
        stream, transport = self._resolve(
            load_fixture, _REDIRECTED_EMBED, final_url, pass_final_url="https://c.example/other/pass?sig=QUERY_SECRET"
        )
        self._assert_contract(stream, transport, embed=_REDIRECTED_EMBED, origin=origin, pass_referer=pass_referer)

    @pytest.mark.parametrize(
        "final_url",
        [
            pytest.param("ftp://b.example/PATH_SECRET", id="scheme"),
            pytest.param("https:///PATH_SECRET", id="no-host"),
            pytest.param("https://:8443/PATH_SECRET", id="port-without-host"),
            pytest.param("https://b.example:PORT_SECRET/e", id="port-not-a-number"),
            pytest.param("https://b.example:99999/PATH_SECRET", id="port-out-of-range"),
            pytest.param("https://USER_SECRET:pw@b.example/e", id="credentials"),
            pytest.param("https://@b.example/PATH_SECRET", id="empty-credentials"),
            pytest.param("https://[::1/PATH_SECRET", id="broken-ipv6"),
            pytest.param("https://HOST_SECRET\u2100.example/e", id="host-changed-by-nfkc"),
        ],
    )
    def test_unusable_final_address_stops_before_the_second_request(self, load_fixture, final_url):
        transport = FakeTransport().script(FakeResponse(load_fixture("dood_embed.html"), final_url=final_url))
        with pytest.raises(ExtractError, match="dood") as exc_info:
            resolve(_REDIRECTED_EMBED, _REFERER, transport)
        err = exc_info.value
        assert transport.urls == [_REDIRECTED_EMBED]
        assert (err.category, err.http_status) == (CATEGORY_PARSER_DRIFT, None)
        assert not isinstance(err, FinalExtractError)
        # urllib puts the host or port into its own message, so it must not stay reachable from the error
        assert err.__cause__ is None and err.__context__ is None
        shown = str(err) + repr(err) + "".join(traceback.format_exception(err))
        assert [s for s in (*_SECRETS, final_url) if s in shown] == []


@pytest.mark.unit
class TestDoodPassMd5Answer:
    @pytest.mark.parametrize(
        ("page", "answer"),
        [
            pytest.param(_PAGE_WITH_TOKEN, "", id="empty"),
            pytest.param(_PAGE_NO_TOKEN, " \r\n\t", id="blank"),
            pytest.param(_PAGE_WITH_TOKEN, "<html><a href='https://cdn.example/BODY_SECRET'>x</a></html>", id="html"),
            pytest.param(_PAGE_NO_TOKEN, "File BODY_SECRET is not available", id="text"),
            pytest.param(_PAGE_WITH_TOKEN, "/PATH_SECRET/v?t=QUERY_SECRET", id="relative"),
            pytest.param(_PAGE_NO_TOKEN, "//cdn.example/PATH_SECRET", id="protocol-relative"),
            pytest.param(_PAGE_WITH_TOKEN, "https://cdn.example:PORT_SECRET/v", id="bad-port"),
            pytest.param(_PAGE_NO_TOKEN, "https://USER_SECRET:pw@cdn.example/v", id="login"),
            pytest.param(_PAGE_WITH_TOKEN, "ftp://cdn.example/PATH_SECRET", id="scheme"),
            pytest.param(_PAGE_NO_TOKEN, "https://cdn.example/PATH_SECRET\nhttps://cdn.example/v", id="two-addresses"),
        ],
    )
    def test_unusable_answer_is_reported_without_repeating_it(self, page, answer):
        transport = FakeTransport().script(page, answer)
        with pytest.raises(ExtractError) as exc_info:
            resolve(_EMBED, _REFERER, transport)

        exc = exc_info.value
        assert type(exc) is ExtractError
        assert (exc.category, exc.http_status) == ("no_stream_url", None)
        assert str(exc) == MESSAGES["dood"]["no_stream_url"]
        assert exc.__cause__ is None and exc.__context__ is None
        shown = repr(exc) + "".join(traceback.format_exception(exc))
        assert "SECRET" not in shown and "cdn.example" not in shown
        assert transport.urls == [_EMBED, "https://dood.la/pass_md5/12/abc-DEF_9"]

    @pytest.mark.parametrize("newline", ["\n", "\r\n"])
    def test_valid_address_without_a_page_token_is_returned_unchanged(self, newline):
        url = "HTTPS://CDN.example:8443//A/b%2Fc/v~?b=2&a=1&b=1&sig=x%2Fy%3D"
        stream = resolve(_EMBED, _REFERER, FakeTransport().script(_PAGE_NO_TOKEN, f"{url}{newline}"))
        assert stream.default.url == url

    def test_valid_address_keeps_its_port_and_encoding_before_the_page_token(self):
        transport = FakeTransport().script(_PAGE_WITH_TOKEN, "https://cdn.example:8443/b%2Fc/v~\r\n")
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            stream = resolve(_EMBED, _REFERER, transport)
        assert stream.default.url == "https://cdn.example:8443/b%2Fc/v~?token=tok123abc&expiry=1000000"

    @pytest.mark.parametrize("ending", ["?a=1", "?a=1#f", "#f", "?", "#", "?a=1&", "?token=old&expiry=1#"])
    def test_query_and_fragment_are_untouched_without_a_page_token(self, ending):
        url = f"https://cdn.example/v{ending}"
        stream = resolve(_EMBED, _REFERER, FakeTransport().script(_PAGE_NO_TOKEN, f"{url}\r\n"))
        assert stream.default.url == url

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            ("v", "v?{P}"),
            ("v?a=1", "v?a=1&{P}"),
            ("v?a=1&b=2", "v?a=1&b=2&{P}"),
            ("v?a=1&a=2", "v?a=1&a=2&{P}"),
            ("v?", "v?{P}"),
            ("v?a=1&", "v?a=1&{P}"),
            ("v?flag&empty=", "v?flag&empty=&{P}"),
            ("v#f", "v?{P}#f"),
            ("v?a=1#f", "v?a=1&{P}#f"),
            ("v?#f", "v?{P}#f"),
            ("v#", "v?{P}#"),
            ("v?a=1#", "v?a=1&{P}#"),
            ("v#f?x=1&y=2", "v?{P}#f?x=1&y=2"),
            ("v#f#g", "v?{P}#f#g"),
            ("v?next=x?", "v?next=x?&{P}"),
            ("v&", "v&?{P}"),
            ("v%23a%3Fb", "v%23a%3Fb?{P}"),
            ("v?a=%23%3f", "v?a=%23%3f&{P}"),
            ("v?token=old&expiry=1", "v?token=old&expiry=1&{P}"),
            ("v?a=1#f\r\n", "v?a=1&{P}#f"),
        ],
    )
    def test_page_token_joins_the_query_before_the_fragment(self, answer, expected):
        transport = FakeTransport().script(_PAGE_WITH_TOKEN, f"https://cdn.example/{answer}")
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            stream = resolve(_EMBED, _REFERER, transport)
        assert stream.default.url == "https://cdn.example/" + expected.format(P="token=tok123abc&expiry=1000000")

    def test_signed_address_keeps_every_character_and_the_stream_contract(self):
        transport = FakeTransport().script(_PAGE_WITH_TOKEN, "HTTPS://cdn.example:8443/a//v?sig=A%2Fb%3D+x&x=1&x=2#t=10\r\n")
        with patch("alt_ani_core.extract.dood.time.time", return_value=1000.0):
            stream = resolve(_EMBED, _REFERER, transport)
        (variant,) = stream.variants
        assert variant.url == ("HTTPS://cdn.example:8443/a//v?sig=A%2Fb%3D+x&x=1&x=2&token=tok123abc&expiry=1000000#t=10")
        assert variant.headers == {"Referer": "https://dood.la/", "User-Agent": USER_AGENT}
        assert (variant.protocol, variant.container) == (StreamProtocol.PROGRESSIVE, "mp4")
        assert [(request.method, request.url) for request in transport.requests] == [
            ("GET", _EMBED),
            ("GET", "https://dood.la/pass_md5/12/abc-DEF_9"),
        ]

    def test_refusal_as_the_whole_answer_is_final(self):
        """Synthetic: the refusal has only been seen on the embed page of a live host."""
        transport = FakeTransport().script(_PAGE_WITH_TOKEN, f"{_EMBED_RESTRICTED}\n")
        with pytest.raises(FinalExtractError) as exc_info:
            resolve(_EMBED, _REFERER, transport)
        assert str(exc_info.value) == MESSAGES["dood"]["embed_restricted"]
        assert (exc_info.value.category, exc_info.value.http_status) == ("no_stream_url", None)
        assert len(transport.requests) == 2

    @pytest.mark.parametrize("answer", ["", _EMBED_RESTRICTED])
    def test_http_error_wins_over_the_answer_text(self, answer):
        transport = FakeTransport().script(_PAGE_WITH_TOKEN, FakeResponse(answer, status_code=403))
        with pytest.raises(HttpStatusError):
            resolve(_EMBED, _REFERER, transport)

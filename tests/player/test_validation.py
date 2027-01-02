import traceback

import pytest

from alt_ani_cli.content import EXCEPTIONS_PL, error_text
from alt_ani_cli.player.validation import InvalidStreamUrlError, is_player_url, require_player_url
from alt_ani_core.rules.stream_url import is_stream_url

_ACCEPTED = {
    "http": "http://cdn.example/v.mp4",
    "uppercase-scheme": "HTTPS://CDN.example/V.mp4",
    "port": "https://cdn.example:8443/v.mp4",
    "highest-port": "https://cdn.example:65535/v.mp4",
    "ipv4": "http://192.0.2.10:8080/v.mp4",
    "ipv6": "http://[2001:db8::1]/v.mp4",
    "ipv6-port": "http://[2001:db8::1]:8080/v.mp4",
    "no-extension": "https://cdn.example/stream/abc",
    "no-path": "https://cdn.example",
    "hls": "https://cdn.example/master.m3u8",
    "dash": "https://cdn.example/manifest.mpd",
    "signed-repeated-parameters": "https://cdn.example/v?b=2&a=1&b=1&sig=x%2Fy%3D&empty=",
    "percent-encoding": "https://cdn.example/a%2Fb%20c%0A.mp4",
    "empty-segments": "https://cdn.example//a///b.mp4",
    "at-in-path-and-query": "https://cdn.example/@user/v.mp4?mail=a@b.example",
    "host-forbidden-characters-elsewhere": "https://cdn.example/<a>^b|c?sig=<x>^y|z",
    "colon-in-path": "https://cdn.example/a:b/v:",
}
_REJECTED = {
    "none": None,
    "bytes": b"https://cdn.example/v.mp4",
    "number": 7,
    "bool": True,
    "list": ["https://cdn.example/v.mp4"],
    "dict": {"url": "https://cdn.example/v.mp4"},
    "empty": "",
    "blank": "  ",
    "long-option": "--script=https://cdn.example/x.lua",
    "short-option": "-h",
    "text": "not found",
    "http-prefixed-text": "httpfoo",
    "bare-host": "cdn.example/v.mp4",
    "relative": "/hls/v.m3u8",
    "scheme-relative": "//cdn.example/v.mp4",
    "posix-path": "/home/user/v.mp4",
    "windows-path": r"C:\video\v.mp4",
    "windows-path-slashes": "C:/video/v.mp4",
    "unc-path": r"\\server\share\v.mp4",
    "file": "file:///home/user/v.mp4",
    "file-with-host": "file://cdn.example/v.mp4",
    "ftp": "ftp://cdn.example/v.mp4",
    "data": "data:video/mp4;base64,AAAA",
    "javascript": "javascript:alert(1)",
    "no-authority": "https:cdn.example/v.mp4",
    "no-host": "https:///v.mp4",
    "port-without-host": "https://:443/v.mp4",
    "query-without-host": "https://?v=1",
    "host-pipe": "https://cdn|invalid.example/v.mp4",
    "host-angle-brackets": "https://<cdn.example>/v.mp4",
    "host-caret": "https://cdn^invalid.example:8443/v.mp4",
    "ipv6-unclosed": "http://[2001:db8::1/v.mp4",
    "ipv6-unopened": "http://2001:db8::1]/v.mp4",
    "ipv6-without-brackets": "http://2001:db8::1/v.mp4",
    "ipv6-malformed": "http://[not-an-ip]/v.mp4",
    "port-text": "https://cdn.example:abc/v.mp4",
    "port-empty": "https://cdn.example:/v.mp4",
    "port-empty-ipv6": "http://[2001:db8::1]:/v.mp4",
    "port-too-high": "https://cdn.example:65536/v.mp4",
    "port-negative": "https://cdn.example:-1/v.mp4",
    "port-zero": "https://cdn.example:0/v.mp4",
    "login": "https://user:pass@cdn.example/v.mp4",
    "login-user-only": "https://user@cdn.example/v.mp4",
    "login-empty": "https://@cdn.example/v.mp4",
    "nul": "https://cdn.example/v\0.mp4",
    "cr": "https://cdn.example/v\r.mp4",
    "lf": "https://cdn.example/v.mp4\n",
    "tab": "ht\ttps://cdn.example/v.mp4",
    "del": "https://cdn.example/v\x7f.mp4",
    "c1-control": "https://cdn.example/v\x9b.mp4",
    "leading-space": " https://cdn.example/v.mp4",
    "inner-space": "https://cdn.example/a b.mp4",
    "no-break-space": "https://cdn.example/a\xa0b.mp4",
    "backslash": "https://cdn.example\\v.mp4",
    "json-escaped-slashes": r"https:\/\/cdn.example\/v.mp4",
    "lone-surrogate": "https://cdn.example/\ud800.mp4",
}
_WITH_SECRETS = {
    "path-and-query": "/PATH_SECRET/v.mp4?token=QUERY_SECRET",
    "login": "https://USER_SECRET:PASS_SECRET@cdn.example/PATH_SECRET?token=QUERY_SECRET",
    "port": "https://cdn.example:PORT_SECRET/PATH_SECRET?token=QUERY_SECRET",
}


@pytest.mark.unit
class TestIsPlayerUrl:
    def test_players_and_extractors_share_one_rule(self):
        assert is_player_url is is_stream_url

    def test_the_address_can_be_passed_by_name(self):
        assert is_player_url(url="https://cdn.example/v.mp4") is True

    @pytest.mark.parametrize("url", _ACCEPTED.values(), ids=_ACCEPTED)
    def test_accepts_absolute_http_addresses(self, url):
        assert is_player_url(url) is True

    @pytest.mark.parametrize("url", _REJECTED.values(), ids=_REJECTED)
    def test_rejects_everything_else(self, url):
        assert is_player_url(url) is False


@pytest.mark.unit
class TestRequirePlayerUrl:
    def test_a_valid_address_passes(self):
        assert require_player_url("https://cdn.example/v.mp4") is None

    @pytest.mark.parametrize("url", _WITH_SECRETS.values(), ids=_WITH_SECRETS)
    def test_the_error_holds_no_part_of_the_address(self, url):
        with pytest.raises(InvalidStreamUrlError) as info:
            require_player_url(url)
        exc = info.value
        shown = [str(exc), repr(exc), repr(exc.args), repr(exc.params), error_text(exc), *traceback.format_exception(exc)]
        assert "SECRET" not in "".join(shown)
        assert exc.__cause__ is None and exc.__context__ is None

    def test_the_error_is_shown_in_polish(self):
        with pytest.raises(InvalidStreamUrlError) as info:
            require_player_url("--help")
        assert error_text(info.value) == EXCEPTIONS_PL["player"]["invalid_stream_url"]
        assert error_text(info.value) != str(info.value)

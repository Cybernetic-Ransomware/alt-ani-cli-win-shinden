import json
import sys
import traceback

import pytest

from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE, DecodeError

_URL = "https://host.example/e/abc"
_FINAL = "https://other.example/player/PATHSECRET?sig=NAMEDSECRET"
_BODY_SECRET, _OUTER_SECRET = "BODYSECRET", "OUTERSECRET"
_BROKEN_JSON = f'{{"token": "{_BODY_SECRET}"'


@pytest.mark.unit
class TestFakeResponseUrls:
    @pytest.mark.parametrize("reply", ["body", FakeResponse("body")], ids=["text", "response"])
    def test_final_url_defaults_to_the_request_url(self, reply):
        response = FakeTransport().script(reply).open(EXTRACTOR_PROFILE).get(_URL)
        assert (response.url, response.final_url) == (_URL, _URL)

    @pytest.mark.parametrize(
        "reply", ["body", FakeResponse("body"), FakeResponse("body", url=_URL)], ids=["text", "response", "explicit-url"]
    )
    def test_default_final_url_includes_the_params(self, reply):
        response = FakeTransport().script(reply).open(EXTRACTOR_PROFILE).get(_URL, params={"q": "x y"})
        assert (response.url, response.final_url) == (_URL, f"{_URL}?q=x+y")

    @pytest.mark.parametrize(
        ("suffix", "expected"),
        [
            ("#intro", "?q=x+y#intro"),
            ("?a=%2F1#intro", "?a=%2F1&q=x+y#intro"),
            ("?#intro", "?q=x+y#intro"),
        ],
    )
    def test_params_go_before_the_fragment(self, suffix, expected):
        response = FakeTransport().script("body").open(EXTRACTOR_PROFILE).get(f"{_URL}{suffix}", params={"q": "x y"})
        assert response.final_url == f"{_URL}{expected}"

    @pytest.mark.parametrize("final_url", [_FINAL, _URL], ids=["redirected", "same-as-url"])
    def test_explicit_final_url_is_kept(self, final_url):
        reply = FakeResponse("body", url=_URL, final_url=final_url)
        response = FakeTransport().script(reply).open(EXTRACTOR_PROFILE).get(_URL, params={"q": "x y"})
        assert (response.url, response.final_url) == (_URL, final_url)

    def test_a_response_routed_twice_follows_each_request(self):
        session = FakeTransport().route("https://host.example/", FakeResponse("body")).open(EXTRACTOR_PROFILE)
        urls = [_URL, "https://host.example/e/def"]
        assert [session.get(url).final_url for url in urls] == urls

    def test_positional_arguments_keep_their_order(self):
        response = FakeResponse("body", 201, {"X": "1"}, _URL)
        assert (response.text, response.status_code, response.headers, response.url) == ("body", 201, {"X": "1"}, _URL)

    def test_repr_hides_the_final_url(self):
        assert "SECRET" not in repr(FakeResponse("body", url=_URL, final_url=_FINAL))


@pytest.mark.unit
class TestFakeResponseJson:
    """Mirrors ``CurlResponse.json``, so tests on the fake see the same exception chain as production."""

    @pytest.fixture
    def response(self) -> FakeResponse:
        reply = FakeResponse(_BROKEN_JSON, final_url=_FINAL)
        return FakeTransport().script(reply).open(EXTRACTOR_PROFILE).get(_URL)

    @pytest.mark.parametrize(("text", "body"), [('{"a": [1]}', {"a": [1]}), ("null", None)], ids=["object", "null"])
    def test_valid_json_is_decoded(self, text, body):
        assert FakeResponse(text).json() == body

    def test_invalid_json_is_a_decode_error_without_the_decoder(self, response):
        with pytest.raises(json.JSONDecodeError) as control:
            json.loads(response.text)
        assert _BODY_SECRET in control.value.doc
        with pytest.raises(DecodeError) as exc_info:
            response.json()
        err = exc_info.value
        assert (response.url, response.final_url) == (_URL, _FINAL)
        assert vars(err) == {"url": _URL}
        assert (err.__cause__, err.__context__, err.__suppress_context__) == (None, None, True)
        assert "SECRET" not in f"{err} {err!r} {err.args!r}" + "".join(traceback.format_exception(err))

    def test_invalid_json_keeps_only_the_callers_own_exception_as_context(self, response):
        outer = RuntimeError(_OUTER_SECRET)
        try:
            raise outer
        except RuntimeError:
            with pytest.raises(DecodeError) as exc_info:
                response.json()
            assert sys.exception() is outer
        err = exc_info.value
        assert err.__context__ is outer
        assert (outer.__cause__, outer.__context__) == (None, None)
        assert (err.__cause__, err.__suppress_context__) == (None, True)
        shown = "".join(traceback.format_exception(err))
        assert [secret for secret in (_BODY_SECRET, _OUTER_SECRET) if secret in shown] == []

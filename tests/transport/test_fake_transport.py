import pytest

from alt_ani_core.testing import FakeResponse, FakeTransport
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

_URL = "https://host.example/e/abc"
_FINAL = "https://other.example/player/PATHSECRET?sig=NAMEDSECRET"


@pytest.mark.unit
class TestFakeResponseUrls:
    @pytest.mark.parametrize("reply", ["body", FakeResponse("body")], ids=["text", "response"])
    def test_final_url_defaults_to_the_request_url(self, reply):
        response = FakeTransport().script(reply).open(EXTRACTOR_PROFILE).get(_URL)
        assert (response.url, response.final_url) == (_URL, _URL)

    def test_default_final_url_includes_the_params(self):
        response = FakeTransport().script("body").open(EXTRACTOR_PROFILE).get(f"{_URL}?a=1", params={"q": "x y"})
        assert (response.url, response.final_url) == (f"{_URL}?a=1", f"{_URL}?a=1&q=x+y")

    def test_explicit_final_url_describes_a_redirect(self):
        response = FakeTransport().script(FakeResponse("body", final_url=_FINAL)).open(EXTRACTOR_PROFILE).get(_URL)
        assert (response.url, response.final_url) == (_URL, _FINAL)

    def test_a_response_routed_twice_follows_each_request(self):
        session = FakeTransport().route("https://host.example/", FakeResponse("body")).open(EXTRACTOR_PROFILE)
        urls = [_URL, "https://host.example/e/def"]
        assert [session.get(url).final_url for url in urls] == urls

    def test_positional_arguments_keep_their_order(self):
        response = FakeResponse("body", 201, {"X": "1"}, _URL)
        assert (response.text, response.status_code, response.headers, response.url) == ("body", 201, {"X": "1"}, _URL)
        assert response.final_url == _URL

    def test_repr_hides_the_final_url(self):
        assert "SECRET" not in repr(FakeResponse("body", url=_URL, final_url=_FINAL))

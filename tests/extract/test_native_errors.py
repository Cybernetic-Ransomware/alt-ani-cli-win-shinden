import base64
import json

import pytest

from alt_ani_core.extract import (
    dood,
    flyf,
    jwplayer,
    lycoris,
    mp4upload,
    playmate,
    streamcash,
    streamtape,
    uqload,
    vidara,
)
from alt_ani_core.extract.common import CATEGORY_NO_STREAM_URL, CATEGORY_PARSER_DRIFT, ExtractError, FinalExtractError
from alt_ani_core.messages import MESSAGES
from alt_ani_core.testing import FakeResponse, FakeTransport

_REFERER = "https://shinden.pl/"
_TAIL = "sig=EmbedNamedC5b&EmbedBareC5b#EmbedFragC5b"
_BAD_MEDIA = "https://cdn.example:BodyC5b/v.mp4"
_DOOD_EMBED = f"https://dood.yt/e/IdC5b/EmbedPathC5b?{_TAIL}"
_DOOD_PAGE = "$.get('/pass_md5/BodyC5b/abc'); makePlay('?token=BodyC5b');"
_DOOD_REFUSAL = "Video embed restricted for this domain"
_LYCORIS_EMBED = f"https://lycoris.cafe/EmbedPathC5b?id=IdC5b&episode=2&{_TAIL}"
_STREAMCASH_EMBED = f"https://streamcash.example/e/IdC5b/EmbedPathC5b?{_TAIL}"


def _streamcash_page(config: str) -> str:
    return f"<script>window.__PCr='{base64.b64encode(config.encode()).decode()}';</script>"


_BAD_ADDRESS = [
    pytest.param(dood, f"//dood.yt/e/IdC5b/EmbedPathC5b?{_TAIL}", "bad_base_url", id="dood"),
    pytest.param(vidara, f"https://ykfrtza.com/EmbedPathC5b/IdC5b?{_TAIL}", "bad_embed_url", id="vidara"),
    pytest.param(playmate, f"https://playmate.to/EmbedPathC5b/IdC5b?{_TAIL}", "bad_embed_url", id="playmate"),
    pytest.param(uqload, f"https://uqload.is/EmbedPathC5b/IdC5b?{_TAIL}", "bad_embed_url", id="uqload"),
    pytest.param(flyf, f"https://flyf.lat/EmbedPathC5b/IdC5b?{_TAIL}", "bad_embed_url", id="flyf"),
    pytest.param(lycoris, f"https://lycoris.cafe/EmbedPathC5b?id=IdC5b&{_TAIL}", "bad_embed_url", id="lycoris"),
]
_BAD_ANSWER = [
    pytest.param(
        dood,
        _DOOD_EMBED,
        FakeResponse(_DOOD_PAGE, final_url="https://final-c5.example:PathC5b/LastC5b?sig=NamedC5b&BareC5b#FragC5b"),
        ("bad_base_url", CATEGORY_PARSER_DRIFT),
        id="dood-final-document",
    ),
    pytest.param(dood, _DOOD_EMBED, "<html>BodyC5b</html>", ("no_pass_md5", CATEGORY_PARSER_DRIFT), id="dood-page"),
    pytest.param(
        jwplayer,
        f"https://streamwish.com:8443/e/IdC5b/EmbedPathC5b?{_TAIL}",
        f'sources: [{{file:"{_BAD_MEDIA}"}}]',
        ("no_video_url", CATEGORY_PARSER_DRIFT),
        id="jwplayer",
    ),
    pytest.param(
        mp4upload,
        f"https://www.mp4upload.com/embed-IdC5b/EmbedPathC5b?{_TAIL}",
        f"player.src('{_BAD_MEDIA}')",
        ("no_video_url", CATEGORY_PARSER_DRIFT),
        id="mp4upload",
    ),
    pytest.param(
        streamtape,
        f"https://streamtape.com/e/IdC5b/EmbedPathC5b?{_TAIL}",
        f"robotlink.innerHTML = '{_BAD_MEDIA}' + '&token=BodyC5b'",
        ("no_token", CATEGORY_PARSER_DRIFT),
        id="streamtape",
    ),
    pytest.param(
        vidara,
        f"https://ykfrtza.com/e/IdC5b/EmbedPathC5b?{_TAIL}",
        json.dumps({"streaming_url": _BAD_MEDIA}),
        ("no_stream_url", CATEGORY_NO_STREAM_URL),
        id="vidara",
    ),
    pytest.param(
        playmate,
        f"https://playmate.to/embed/IdC5b/EmbedPathC5b?{_TAIL}",
        json.dumps({"sx": _BAD_MEDIA}),
        ("no_stream_url", CATEGORY_NO_STREAM_URL),
        id="playmate",
    ),
    pytest.param(
        uqload,
        f"https://uqload.is/e/IdC5b/EmbedPathC5b?{_TAIL}",
        f'file: "{_BAD_MEDIA}"',
        ("no_video_url", CATEGORY_PARSER_DRIFT),
        id="uqload",
    ),
    pytest.param(
        flyf,
        f"https://flyf.lat/embed/IdC5b/EmbedPathC5b?{_TAIL}",
        json.dumps({"url": _BAD_MEDIA, "token": "BodyC5b"}),
        ("no_stream_url", CATEGORY_NO_STREAM_URL),
        id="flyf",
    ),
    pytest.param(
        lycoris,
        _LYCORIS_EMBED,
        json.dumps({"episodeInfo": {"title": "BodyC5b"}}),
        ("no_primary_source", CATEGORY_NO_STREAM_URL),
        id="lycoris-no-primary-source",
    ),
    pytest.param(
        lycoris,
        _LYCORIS_EMBED,
        json.dumps({"episodeInfo": {"primarySource": {"FHD": _BAD_MEDIA, "HD": "/BodyC5b.mp4"}}}),
        ("no_stream_url", CATEGORY_NO_STREAM_URL),
        id="lycoris-no-usable-variant",
    ),
]
_STREAMCASH_ANSWER = [
    pytest.param(
        streamcash, _STREAMCASH_EMBED, "<html>BodyC5b</html>", ("no_config", CATEGORY_PARSER_DRIFT), id="streamcash-no-config"
    ),
    pytest.param(
        streamcash,
        _STREAMCASH_EMBED,
        _streamcash_page('["BodyC5b"]'),
        ("bad_config", CATEGORY_PARSER_DRIFT),
        id="streamcash-bad-config",
    ),
    pytest.param(
        streamcash,
        _STREAMCASH_EMBED,
        _streamcash_page('["BodyC5b"'),
        ("bad_config", CATEGORY_PARSER_DRIFT),
        id="streamcash-invalid-json",
    ),
    pytest.param(
        streamcash,
        _STREAMCASH_EMBED,
        _streamcash_page(json.dumps({"typ": "application/x-mpegURL", "src": _BAD_MEDIA})),
        ("no_stream_url", CATEGORY_NO_STREAM_URL),
        id="streamcash-no-source",
    ),
]


@pytest.mark.unit
class TestNativeRefusal:
    @pytest.fixture
    def refusal(self, leaked_markers):
        def _refusal(module, embed_url, transport, key, category, error=ExtractError) -> None:
            with pytest.raises(ExtractError) as exc_info:
                module.resolve(embed_url, _REFERER, transport)
            exc = exc_info.value
            assert leaked_markers(exc) == []
            message = MESSAGES[module.__name__.rsplit(".", 1)[-1]][key]
            assert type(exc) is error
            assert "{" not in message
            assert (str(exc), exc.args) == (message, (message,))
            assert vars(exc) == {"category": category, "http_status": None}
            assert (exc.__cause__, exc.__context__) == (None, None)

        return _refusal

    @pytest.mark.parametrize(("module", "embed_url", "key"), _BAD_ADDRESS)
    def test_unparsable_address_is_refused_before_any_request(self, refusal, module, embed_url, key):
        transport = FakeTransport()
        refusal(module, embed_url, transport, key, CATEGORY_PARSER_DRIFT)
        assert transport.sessions == []

    @pytest.mark.parametrize(("module", "embed_url", "reply", "expected"), [*_BAD_ANSWER, *_STREAMCASH_ANSWER])
    def test_unusable_answer_is_refused_after_one_request(self, refusal, module, embed_url, reply, expected):
        transport = FakeTransport().script(reply)
        refusal(module, embed_url, transport, *expected)
        (request,) = transport.requests
        assert embed_url in (request.url, request.headers["Referer"])

    @pytest.mark.parametrize(
        ("replies", "key", "error"),
        [
            ([_DOOD_REFUSAL], "embed_restricted", FinalExtractError),
            ([_DOOD_PAGE, _DOOD_REFUSAL], "embed_restricted", FinalExtractError),
            ([_DOOD_PAGE, _BAD_MEDIA], "no_stream_url", ExtractError),
        ],
        ids=["refused-page", "refused-second-answer", "bad-second-answer"],
    )
    def test_dood_answers_with_constant_messages(self, refusal, replies, key, error):
        transport = FakeTransport().script(*replies)
        refusal(dood, _DOOD_EMBED, transport, key, CATEGORY_NO_STREAM_URL, error)
        assert len(transport.requests) == len(replies)

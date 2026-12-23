"""Tests for shinden/search.py against sanitised Shinden 2.5 search responses."""

import re
from unittest.mock import MagicMock

import pytest

from alt_ani_core.cancel import CancelToken
from alt_ani_core.config import SHINDEN_BASE
from alt_ani_core.errors import AccessBlockedError, OperationCancelled, ParseError
from alt_ani_core.shinden import search
from alt_ani_core.shinden.search import MAX_SEARCH_PAGES, _parse_page, search_series
from alt_ani_core.shinden.utils import ParseTally
from alt_ani_core.testing import RecordingCancel
from alt_ani_core.transport.api import HttpStatusError, TransportTimeout

_FRIEREN_COUNTER = '<span class="sh-tagi-liczba"><b>4</b> anime</span>'
_EMPTY_MARKER = '<div class="sh-szukaj-brak"><p>Nic nie pasuje.</p></div>'
_PAGE2_URL = f"{SHINDEN_BASE}/series?search=one+piece&page=2"
_MORE = '<div class="sh-tagi-wiecej"><a class="sh-tagi-przycisk" href="/series?search=one+piece&amp;page=3" data-sh-wiecej="">Pokaż więcej</a></div>'
_P1_IDS = ["12", "13184", "59184"]
_P2_IDS = ["34583", "59385", "61035", "71511"]
_NEXT_LINK = 'href="/series?search=one+piece&amp;page=2" data-sh-wiecej'
_CHALLENGE = "<html><head><title>Just a moment...</title></head><body></body></html>"
_ROW = 'class="sh-tagi-wynik"'
_LI = f"<li {_ROW}>"
_LOGIN = '<a class="sh-karta-lista" href="/main/login"'
_NESTED = (
    '<ul><li><a href="/series/99999-extra">Extra</a>'
    '<span class="sh-tagi-nazwa">Extra</span><span class="sh-tagi-typ">Extra</span></li></ul>'
)
_MENU = '<menu><li><a href="/series/99999-extra">Extra</a></li></menu>'
_BARE_LI = '<section><li><a href="/series/99999-extra">Extra</a><span class="sh-tagi-nazwa">Extra</span></li></section>'
_BAD_LINKS = [
    pytest.param("data-sh-wiecej", id="no-href"),
    pytest.param('href="https://evil.example/series?page=2" data-sh-wiecej', id="other-host"),
    pytest.param('href="http://shinden.pl/series?page=2" data-sh-wiecej', id="other-scheme"),
    pytest.param('href="/animelist?page=2" data-sh-wiecej', id="other-path"),
    pytest.param('href="https://[shinden.pl/series?page=2" data-sh-wiecej', id="not-a-url"),
]


@pytest.fixture(autouse=True)
def _no_page_delay(monkeypatch):
    monkeypatch.setattr(CancelToken, "wait", lambda _self, _seconds: None)


@pytest.fixture
def client_for(fake_response):
    """Client whose GET answers page 1 by its search params and later pages by their full URL."""

    def _make(page1: str, later: dict | None = None):
        later = later or {}

        def _get(url, params=None):
            body = page1 if params is not None else later[url]
            return body(url) if callable(body) else fake_response(body)

        client = MagicMock()
        client.get.side_effect = _get
        return client

    return _make


def _swap(html: str, old: str, new: str) -> str:
    assert old in html
    return html.replace(old, new, 1)


def _rows(html: str) -> list[str]:
    return re.findall(re.escape(_LI) + ".*?</li>", html, flags=re.DOTALL)


def _wrap(row: str) -> str:
    return f'<div class="featured">{row}</div>'


def _wrap_rows(html: str) -> str:
    for row in _rows(html):
        html = _swap(html, row, _wrap(row))
    return html


def _with_more(html: str) -> str:
    return html.replace("</ol>", "</ol>" + _MORE, 1)


def _without_rows(html: str) -> str:
    return html.replace('class="sh-tagi-wynik"', 'class="sh-renamed-row"')


def _with_total(html: str, total: int) -> str:
    """The counter is swapped in memory; the one-piece fixtures keep the site's 85 for 6 + 4 stored rows."""
    changed, count = re.subn(r"(?<=sh-tagi-liczba\"><b>)\d+", str(total), html)
    assert count == 1
    return changed


def _without_counter(html: str) -> str:
    return re.sub(r'<span class="sh-tagi-liczba">.*?</span>', "", html)


def _break_href(html: str, href: str) -> str:
    assert f'href="{href}"' in html
    return html.replace(f'href="{href}"', 'href="/somewhere/else"', 1)


def _break_all_hrefs(html: str) -> str:
    return re.sub(r'(<li class="sh-tagi-wynik"><a href=")/', r"\1/moved/", html)


def _state(results):
    return len(results.hits), results.complete, results.incomplete_reason, results.pages_fetched


def _event(events, name):
    return [fields for event, fields in events if event == name]


def _parse_results(html: str):
    tally = ParseTally("search")
    hits = _parse_page(html, tally, set(), first=True).hits
    tally.finish()
    return hits


@pytest.mark.unit
class TestParseResultsFixtures:
    def test_frieren_hits_in_site_order(self, shinden_html):
        hits = _parse_results(shinden_html("search_frieren.html"))
        assert [h.id for h in hits] == ["61064", "68641", "66087", "72659"]

    def test_hit_fields(self, shinden_html):
        hit = _parse_results(shinden_html("search_frieren.html"))[0]
        assert hit.slug == "sousou-no-frieren"
        assert hit.title == "Sousou no Frieren"
        assert hit.series_type == "TV"
        assert hit.url == f"{SHINDEN_BASE}/series/61064-sousou-no-frieren"

    def test_title_comes_from_name_span_not_whole_card(self, shinden_html):
        titles = [h.title for h in _parse_results(shinden_html("search_frieren.html"))]
        assert "Sousou no Frieren: ●● no Mahou" in titles
        assert not any("#" in t or "Ocena" in t for t in titles)

    @pytest.mark.parametrize(
        ("name", "title"),
        [
            pytest.param("Sou<em>sou</em> no Frieren<ul><li>Bonus</li></ul>", "Sousou no Frieren", id="after"),
            pytest.param("Sousou <menu><li>Bonus</li></menu>\n no  Frieren", "Sousou no Frieren", id="between"),
            pytest.param("<ul><li>Bonus</li></ul>", "Sousou No Frieren", id="slug-fallback"),
        ],
    )
    def test_text_of_a_nested_list_stays_out_of_the_labels(self, shinden_html, name, title):
        html = shinden_html("search_frieren.html")
        html = _swap(html, '<span class="sh-tagi-nazwa">Sousou no Frieren</span>', f'<div class="sh-tagi-nazwa">{name}</div>')
        html = _swap(html, '<span class="sh-tagi-typ">TV</span>', '<div class="sh-tagi-typ">T<ol><li>Bonus</li></ol>V</div>')
        hit = _parse_results(html)[0]
        assert (hit.id, hit.title, hit.series_type) == ("61064", title, "TV")

    def test_titles_route_hits_kept_with_their_own_url(self, shinden_html):
        hits = _parse_results(shinden_html("search_mixed.html"))
        one_piece = next(h for h in hits if h.id == "12")
        assert one_piece.url == f"{SHINDEN_BASE}/titles/12-one-piece"
        assert {h.url.split("/")[3] for h in hits} == {"series", "titles"}

    def test_mixed_order_preserved(self, shinden_html):
        hits = _parse_results(shinden_html("search_mixed.html"))
        assert hits[0].id == "12"
        assert len(hits) == 6

    def test_empty_search_returns_empty_list(self, shinden_html, diag_events):
        assert _parse_results(shinden_html("search_empty.html")) == []
        assert diag_events == []

    def test_empty_list_with_zero_counter_returns_empty(self, shinden_html, diag_events):
        html = _without_rows(shinden_html("search_frieren.html")).replace("<b>4</b>", "<b>0</b>")
        assert _parse_results(html) == []
        assert diag_events == []

    def test_empty_list_with_marker_and_no_counter_returns_empty(self, shinden_html):
        html = _without_rows(shinden_html("search_frieren.html")).replace(_FRIEREN_COUNTER, "")
        assert _parse_results(html.replace("</ol>", "</ol>" + _EMPTY_MARKER)) == []

    def test_healthy_page_emits_no_diagnostics(self, shinden_html, diag_events):
        _parse_results(shinden_html("search_mixed.html"))
        assert diag_events == []


@pytest.mark.unit
class TestParseResultsDrift:
    def test_missing_list_without_empty_marker_raises(self, shinden_html):
        html = shinden_html("search_frieren.html").replace("sh-tagi-wyniki", "sh-renamed-list")
        with pytest.raises(ParseError, match="search"):
            _parse_results(html)

    def test_counter_with_no_rows_raises(self, shinden_html):
        html = shinden_html("search_frieren.html").replace('class="sh-tagi-wynik"', 'class="sh-renamed-row"')
        with pytest.raises(ParseError, match="4 results"):
            _parse_results(html)

    @pytest.mark.parametrize(
        "counter",
        [
            pytest.param("", id="missing"),
            pytest.param('<span class="sh-tagi-liczba"><b>?</b> anime</span>', id="unrecognised"),
        ],
    )
    def test_empty_list_without_counter_or_marker_raises(self, shinden_html, counter):
        html = _without_rows(shinden_html("search_frieren.html")).replace(_FRIEREN_COUNTER, counter)
        with pytest.raises(ParseError, match="counter missing or unrecognised"):
            _parse_results(html)

    def test_empty_list_with_marker_but_positive_counter_raises(self, shinden_html):
        html = _without_rows(shinden_html("search_frieren.html")).replace("</ol>", "</ol>" + _EMPTY_MARKER)
        with pytest.raises(ParseError, match="4 results"):
            _parse_results(html)

    def test_unrelated_page_raises_instead_of_empty(self):
        with pytest.raises(ParseError):
            _parse_results("<html><head><title>Shinden</title></head><body><p>maintenance</p></body></html>")

    def test_one_broken_row_is_skipped_and_logged(self, shinden_html, diag_events):
        html = shinden_html("search_frieren.html").replace(
            'href="/series/68641-sousou-no-frieren-2nd-season"', 'href="/somewhere/else"', 1
        )
        hits = _parse_results(html)
        assert [h.id for h in hits] == ["61064", "66087", "72659"]
        (partial,) = _event(diag_events, "shinden_parse_partial")
        assert partial == {"page": "search", "found": 4, "valid": 3, "invalid": "bad_href:1", "excluded": None}

    def test_all_rows_broken_raises(self, shinden_html):
        html = shinden_html("search_frieren.html").replace('<a href="/series/', '<a href="/moved/')
        with pytest.raises(ParseError, match="all 4 expected records are invalid"):
            _parse_results(html)

    def test_duplicates_are_excluded_not_invalid(self, shinden_html, diag_events):
        html = shinden_html("search_frieren.html").replace(
            "/series/68641-sousou-no-frieren-2nd-season", "/series/61064-sousou-no-frieren"
        )
        hits = _parse_results(html)
        assert [h.id for h in hits] == ["61064", "66087", "72659"]
        assert _event(diag_events, "shinden_parse_partial") == []

    def test_more_rows_than_counter_logs_mismatch(self, shinden_html, diag_events):
        html = shinden_html("search_frieren.html").replace("<b>4</b>", "<b>2</b>")
        assert len(_parse_results(html)) == 4
        assert _event(diag_events, "shinden_count_mismatch") == [
            {"page": "search", "counter": "total", "expected": 2, "actual": 4}
        ]

    def test_cloudflare_challenge_raises_distinct_error(self):
        html = "<html><head><title>Just a moment...</title></head><body></body></html>"
        with pytest.raises(ParseError, match="Cloudflare challenge"):
            _parse_results(html)


@pytest.mark.unit
class TestSearchSeries:
    def test_requests_search_param(self, shinden_html, fake_response):
        client = MagicMock()
        client.get.return_value = fake_response(shinden_html("search_frieren.html"))
        results = search_series(client, "frieren")
        client.get.assert_called_once_with(f"{SHINDEN_BASE}/series", params={"search": "frieren"})
        assert len(results.hits) == 4

    def test_single_page_is_complete(self, shinden_html, client_for, diag_events):
        results = search_series(client_for(shinden_html("search_frieren.html")), "frieren")
        assert (results.complete, results.total, results.pages_fetched) == (True, 4, 1)
        assert diag_events == []

    def test_first_page_http_error_propagates(self, client_for, fake_response):
        client = client_for(lambda _url: fake_response("", status=503))
        with pytest.raises(HttpStatusError):
            search_series(client, "frieren")


@pytest.mark.unit
class TestSearchPagination:
    def _two_pages(self, shinden_html, total: int = 85):
        page1, page2 = (_with_total(shinden_html(name), total) for name in ("search_mixed.html", "search_mixed_p2.html"))
        return page1, {_PAGE2_URL: page2}

    def test_max_pages_is_two(self):
        assert MAX_SEARCH_PAGES == 2

    def test_follows_show_more_link_and_keeps_server_order(self, shinden_html, client_for):
        page1, later = self._two_pages(shinden_html)
        client = client_for(page1, later)
        results = search_series(client, "one piece")
        ids = [h.id for h in results.hits]
        assert ids[:3] == _P1_IDS
        assert ids[-4:] == _P2_IDS
        assert len(ids) == 10 == len(set(ids))
        assert client.get.call_args_list[1].args == (_PAGE2_URL,)

    def test_missing_show_more_on_last_page_ends_complete(self, shinden_html, client_for, diag_events):
        page1, later = self._two_pages(shinden_html, total=10)
        client = client_for(page1, later)
        results = search_series(client, "one piece")
        assert _state(results) == (10, True, None, 2)
        assert (results.total, client.get.call_count) == (10, 2)
        assert diag_events == []

    def test_no_show_more_with_a_higher_counter_is_a_count_mismatch(self, shinden_html, client_for, diag_events):
        page1, later = self._two_pages(shinden_html)
        client = client_for(page1, later)
        results = search_series(client, "one piece")
        assert _state(results) == (10, False, "count_mismatch", 2)
        assert client.get.call_count == 2
        assert _event(diag_events, "shinden_count_mismatch") == [
            {"page": "search", "counter": "total", "expected": 85, "actual": 10}
        ]
        assert _event(diag_events, "shinden_search_incomplete") == [
            {"fetched": 2, "hits": 10, "total": 85, "reason": "count_mismatch"}
        ]

    def test_lost_show_more_is_incomplete_and_never_guesses_the_next_page(self, shinden_html, client_for):
        client = client_for(shinden_html("search_mixed.html").replace('data-sh-wiecej=""', ""))
        results = search_series(client, "one piece")
        assert _state(results) == (6, False, "count_mismatch", 1)
        assert (results.total, client.get.call_count) == (85, 1)

    def test_duplicates_across_pages_are_dropped(self, shinden_html, client_for):
        page1, later = self._two_pages(shinden_html, total=9)
        later = {_PAGE2_URL: later[_PAGE2_URL].replace("/titles/34583-one-piece-cry-heart", "/titles/12-one-piece")}
        results = search_series(client_for(page1, later), "one piece")
        ids = [h.id for h in results.hits]
        assert ids.count("12") == 1
        assert "34583" not in ids
        assert _state(results) == (9, True, None, 2)

    def test_page_of_only_repeats_is_incomplete(self, shinden_html, client_for, diag_events):
        page1 = shinden_html("search_mixed.html")
        results = search_series(client_for(page1, {_PAGE2_URL: page1}), "one piece")
        assert (results.complete, results.incomplete_reason) == (False, "repeated_page")
        assert len(results.hits) == 6

    def test_empty_later_page_is_empty_page_not_drift(self, shinden_html, client_for, diag_events):
        empty = shinden_html("search_empty.html").replace("<b>0</b>", "<b>85</b>")
        results = search_series(client_for(shinden_html("search_mixed.html"), {_PAGE2_URL: empty}), "one piece")
        assert (results.complete, results.incomplete_reason, results.pages_fetched) == (False, "empty_page", 2)
        assert len(results.hits) == 6
        assert _event(diag_events, "shinden_search_incomplete") == [
            {"fetched": 2, "hits": 6, "total": 85, "reason": "empty_page"}
        ]

    def test_empty_first_page_with_positive_counter_still_raises(self, shinden_html, client_for):
        empty = shinden_html("search_empty.html").replace("<b>0</b>", "<b>85</b>")
        with pytest.raises(ParseError, match="search"):
            search_series(client_for(empty), "one piece")

    @pytest.mark.parametrize(
        "damage",
        [
            pytest.param(lambda html: html.replace("sh-tagi-wyniki", "sh-renamed-list"), id="no-list"),
            pytest.param(_without_rows, id="no-rows"),
        ],
    )
    def test_unreadable_later_page_keeps_earlier_hits(self, shinden_html, client_for, diag_events, damage):
        broken = damage(shinden_html("search_mixed_p2.html"))
        client = client_for(shinden_html("search_mixed.html"), {_PAGE2_URL: broken})
        results = search_series(client, "one piece")
        assert _state(results) == (6, False, "parse_error", 1)
        assert [h.id for h in results.hits][:3] == _P1_IDS
        assert client.get.call_count == 2
        assert _event(diag_events, "shinden_search_incomplete") == [
            {"fetched": 1, "hits": 6, "total": 85, "reason": "parse_error"}
        ]

    def test_show_more_on_last_allowed_page_is_page_limit(self, shinden_html, client_for, diag_events):
        page1, later = self._two_pages(shinden_html)
        later = {_PAGE2_URL: _with_more(later[_PAGE2_URL])}
        client = client_for(page1, later)
        results = search_series(client, "one piece")
        assert (results.complete, results.incomplete_reason, results.pages_fetched) == (False, "page_limit", 2)
        assert len(results.hits) == 10
        assert client.get.call_count == MAX_SEARCH_PAGES
        assert _event(diag_events, "shinden_search_incomplete") == [
            {"fetched": 2, "hits": 10, "total": 85, "reason": "page_limit"}
        ]

    @pytest.mark.parametrize(
        ("status", "body", "reason"),
        [
            pytest.param(502, "", "http_error", id="502"),
            pytest.param(403, "", "access_blocked", id="403"),
            pytest.param(200, _CHALLENGE, "access_blocked", id="challenge-200"),
        ],
    )
    def test_refused_later_page_keeps_earlier_hits(self, shinden_html, client_for, fake_response, status, body, reason):
        client = client_for(shinden_html("search_mixed.html"), {_PAGE2_URL: lambda _url: fake_response(body, status=status)})
        results = search_series(client, "one piece")
        assert _state(results) == (6, False, reason, 1)
        assert [h.id for h in results.hits][:3] == _P1_IDS
        assert client.get.call_count == 2

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [(TransportTimeout(), None), (RuntimeError("bug"), RuntimeError), (OperationCancelled(), OperationCancelled)],
    )
    def test_only_transport_failures_are_absorbed(self, shinden_html, client_for, exc, expected):
        def _fail(_url):
            raise exc

        client = client_for(shinden_html("search_mixed.html"), {_PAGE2_URL: _fail})
        if expected is None:
            assert _state(search_series(client, "one piece")) == (6, False, "http_error", 1)
        else:
            with pytest.raises(expected):
                search_series(client, "one piece")

    @pytest.mark.parametrize("link", _BAD_LINKS)
    def test_bad_show_more_link_keeps_the_page_and_is_not_followed(self, shinden_html, client_for, link):
        client = client_for(shinden_html("search_mixed.html").replace(_NEXT_LINK, link))
        results = search_series(client, "one piece")
        assert _state(results) == (6, False, "parse_error", 1)
        assert client.get.call_count == 1

    @pytest.mark.parametrize("link", _BAD_LINKS)
    def test_bad_show_more_link_on_the_second_page_keeps_both(self, shinden_html, client_for, link):
        page1, later = self._two_pages(shinden_html)
        more = f'<a {link}="">x</a>'
        client = client_for(page1, {_PAGE2_URL: later[_PAGE2_URL].replace("</ol>", "</ol>" + more, 1)})
        results = search_series(client, "one piece")
        assert _state(results) == (10, False, "parse_error", 2)
        assert client.get.call_count == 2

    def test_page_delay_goes_through_the_token(self, shinden_html, client_for):
        cancel = RecordingCancel()
        page1, later = self._two_pages(shinden_html)
        search_series(client_for(page1, later), "one piece", cancel=cancel)
        assert cancel.waits == [search._PAGE_DELAY_SEC]

    def test_cancel_stops_before_the_next_page(self, shinden_html, client_for):
        page1, later = self._two_pages(shinden_html)
        client = client_for(page1, later)
        with pytest.raises(OperationCancelled):
            search_series(client, "one piece", cancel=RecordingCancel(cancel_on_wait=1))
        assert client.get.call_count == 1


@pytest.mark.unit
class TestSearchLostRows:
    _FRIEREN_HREFS = (
        "/series/61064-sousou-no-frieren",
        "/series/68641-sousou-no-frieren-2nd-season",
        "/series/72659-sousou-no-frieren-ougonkyou-hen",
    )

    @pytest.mark.parametrize("href", _FRIEREN_HREFS, ids=["first", "middle", "last"])
    def test_one_broken_row_makes_the_result_incomplete(self, shinden_html, client_for, diag_events, href):
        results = search_series(client_for(_break_href(shinden_html("search_frieren.html"), href)), "frieren")
        assert _state(results) == (3, False, "invalid_rows", 1)
        assert _event(diag_events, "shinden_parse_partial") == [
            {"page": "search", "found": 4, "valid": 3, "invalid": "bad_href:1", "excluded": None}
        ]
        assert [e["reason"] for e in _event(diag_events, "shinden_search_incomplete")] == ["invalid_rows", "count_mismatch"]

    @pytest.mark.parametrize("prepare", [lambda html: html, _without_counter], ids=["counter", "no-counter"])
    def test_series_link_in_an_unrecognised_row_is_a_lost_row(self, shinden_html, client_for, diag_events, prepare):
        html = prepare(shinden_html("search_frieren.html").replace(_ROW, 'class="sh-renamed"', 1))
        results = search_series(client_for(html), "frieren")
        assert [h.id for h in results.hits] == ["68641", "66087", "72659"]
        assert _state(results) == (3, False, "invalid_rows", 1)
        assert _event(diag_events, "shinden_parse_partial")[0]["invalid"] == "unrecognised_row:1"

    def test_lost_first_occurrence_with_a_later_duplicate_is_a_lost_row(self, shinden_html, client_for):
        html = shinden_html("search_frieren.html")
        html = _swap(html, "</ol>", _rows(html)[0] + "</ol>")
        assert _state(search_series(client_for(html), "frieren")) == (4, True, None, 1)

        results = search_series(client_for(_swap(html, _ROW, 'class="sh-renamed"')), "frieren")
        assert [h.id for h in results.hits] == ["68641", "66087", "72659", "61064"]
        assert _state(results) == (4, False, "invalid_rows", 1)

    @pytest.mark.parametrize(
        "rebuild",
        [
            pytest.param(lambda rows: _swap(rows[0], "</li>", f"<ul>{rows[3]}</ul></li>"), id="result-copy-after-links"),
            pytest.param(lambda rows: _swap(rows[0], _LI, _LI + _NESTED), id="misleading-list-before-links"),
            pytest.param(lambda rows: _swap(rows[0], _LI, _LI + _MENU), id="menu-before-links"),
            pytest.param(lambda rows: _swap(rows[0], _LI, _LI + _BARE_LI), id="bare-item-before-links"),
            pytest.param(
                lambda rows: (
                    f"{_LI}<div>{_NESTED}<section>{rows[0].removeprefix(_LI).removesuffix('</li>')}</section></div></li>"
                ),
                id="plain-containers",
            ),
        ],
    )
    @pytest.mark.parametrize("prepare", [lambda html: html, _without_counter], ids=["counter", "no-counter"])
    def test_list_nested_in_a_row_changes_nothing(self, shinden_html, client_for, diag_events, prepare, rebuild):
        original = shinden_html("search_frieren.html")
        rows = _rows(original)
        expected = _parse_results(original)
        assert [h.id for h in expected] == ["61064", "68641", "66087", "72659"]

        results = search_series(client_for(prepare(_swap(original, rows[0], rebuild(rows)))), "frieren")
        assert results.hits == expected
        assert _state(results) == (4, True, None, 1)
        assert diag_events == []

    @pytest.mark.parametrize("nested", [_NESTED, _MENU, _BARE_LI], ids=["ul", "menu", "bare-item"])
    def test_nested_link_never_replaces_the_broken_link_of_its_row(self, shinden_html, client_for, diag_events, nested):
        html = _break_href(shinden_html("search_frieren.html"), self._FRIEREN_HREFS[0])
        results = search_series(client_for(_swap(html, _LI, _LI + nested)), "frieren")
        assert [h.id for h in results.hits] == ["68641", "66087", "72659"]
        assert _state(results) == (3, False, "invalid_rows", 1)
        assert _event(diag_events, "shinden_parse_partial")[0]["invalid"] == "bad_href:1"

    @pytest.mark.parametrize(
        ("prepare", "ids"),
        [
            pytest.param(lambda html, _row: _without_counter(html), ["68641", "66087", "72659"], id="no-counter"),
            pytest.param(
                lambda html, row: _swap(html, "</ol>", row + "</ol>"),
                ["68641", "66087", "72659", "61064"],
                id="later-duplicate",
            ),
            pytest.param(
                lambda html, _row: _swap(html, _LOGIN, '<a href="/titles/99999-extra">x</a>' + _LOGIN),
                ["68641", "66087", "72659"],
                id="two-lost-links",
            ),
        ],
    )
    def test_helper_link_does_not_hide_a_lost_row(self, shinden_html, client_for, diag_events, prepare, ids):
        html = shinden_html("search_frieren.html")
        row = _rows(html)[0]
        login = row[row.index(_LOGIN) : row.rindex("</li>")]
        lost = _swap(_swap(row, login, ""), _LI, '<li class="sh-renamed">' + login)
        results = search_series(client_for(prepare(_swap(html, row, lost), row)), "frieren")
        assert [h.id for h in results.hits] == ids
        assert _state(results) == (len(ids), False, "invalid_rows", 1)
        assert _event(diag_events, "shinden_parse_partial")[0]["invalid"] == "unrecognised_row:1"

    @pytest.mark.parametrize(
        ("prepare", "ids"),
        [
            pytest.param(lambda html, _row: _without_counter(html), ["68641", "66087", "72659"], id="no-counter"),
            pytest.param(
                lambda html, row: _swap(html, "</ol>", row + "</ol>"),
                ["68641", "66087", "72659", "61064"],
                id="later-duplicate",
            ),
        ],
    )
    def test_wrapped_row_is_a_lost_row(self, shinden_html, client_for, diag_events, prepare, ids):
        html = shinden_html("search_frieren.html")
        row = _rows(html)[0]
        results = search_series(client_for(prepare(_swap(html, row, _wrap(row)), row)), "frieren")
        assert [h.id for h in results.hits] == ids
        assert _state(results) == (len(ids), False, "invalid_rows", 1)
        assert _event(diag_events, "shinden_parse_partial")[0]["invalid"] == "unrecognised_row:1"

    @pytest.mark.parametrize(
        ("page2", "state", "stop"),
        [
            pytest.param(_with_more, (9, False, "invalid_rows", 2), "page_limit", id="page_limit"),
            pytest.param(_without_rows, (5, False, "invalid_rows", 1), "parse_error", id="parse_error"),
        ],
    )
    def test_wrapped_row_outranks_the_stop_reason(self, shinden_html, client_for, diag_events, page2, state, stop):
        html = shinden_html("search_mixed.html")
        row = _rows(html)[0]
        later = {_PAGE2_URL: page2(shinden_html("search_mixed_p2.html"))}
        results = search_series(client_for(_swap(html, row, _wrap(row)), later), "one piece")
        assert results.hits[0].id == "13184"
        assert (_state(results), results.total) == (state, 85)
        assert [e["reason"] for e in _event(diag_events, "shinden_search_incomplete")] == ["invalid_rows", stop]

    @pytest.mark.parametrize(
        "prepare",
        [
            pytest.param(lambda html: html, id="counter"),
            pytest.param(lambda html: _with_total(html, 0), id="zero-counter"),
            pytest.param(lambda html: _without_counter(html).replace("</ol>", "</ol>" + _EMPTY_MARKER), id="empty-marker"),
            pytest.param(lambda html: _break_all_hrefs(_with_total(html, 0)), id="zero-counter-broken-links"),
        ],
    )
    def test_only_wrapped_rows_are_no_empty_result(self, shinden_html, client_for, prepare):
        html = _wrap_rows(prepare(shinden_html("search_frieren.html")))
        with pytest.raises(ParseError, match="search"):
            search_series(client_for(html), "frieren")

    @pytest.mark.parametrize("wrapped_page", [1, 2])
    def test_page_of_only_wrapped_rows_beside_a_good_one(self, shinden_html, client_for, wrapped_page):
        pages = [shinden_html("search_mixed.html"), shinden_html("search_mixed_p2.html")]
        pages[wrapped_page - 1] = _wrap_rows(pages[wrapped_page - 1])
        results = search_series(client_for(pages[0], {_PAGE2_URL: pages[1]}), "one piece")
        assert _state(results) == ({1: 4, 2: 6}[wrapped_page], False, "invalid_rows", 2)

    def test_unrecognised_row_outranks_the_page_limit(self, shinden_html, client_for):
        page1 = shinden_html("search_mixed.html").replace(_ROW, 'class="sh-renamed"', 1)
        later = {_PAGE2_URL: _with_more(shinden_html("search_mixed_p2.html"))}
        assert _state(search_series(client_for(page1, later), "one piece")) == (9, False, "invalid_rows", 2)

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param("<li>Reklama</li>", id="no-link"),
            pytest.param('<li><a href="/reklama">x</a></li>', id="other-link"),
            pytest.param(
                '<li><a href="/reklama">x</a><a href="/series/61064-sousou-no-frieren">x</a></li>', id="listed-series"
            ),
            pytest.param(f"<li>{_NESTED}</li>", id="nested-list"),
            pytest.param(f"<li>{_MENU}</li>", id="nested-menu"),
            pytest.param(_wrap(f'{_LI}<a href="/reklama">x</a></li>'), id="wrapped-other-link"),
            pytest.param(_wrap(f'{_LI}<a href="/series/61064-sousou-no-frieren">x</a></li>'), id="wrapped-listed-series"),
            pytest.param(_wrap(f'<ul>{_LI}<a href="/series/99999-extra">x</a></li></ul>'), id="wrapped-nested-list"),
        ],
    )
    def test_list_item_that_loses_no_series_is_ignored(self, shinden_html, client_for, diag_events, extra):
        html = shinden_html("search_frieren.html").replace("</ol>", extra + "</ol>", 1)
        assert _state(search_series(client_for(html), "frieren")) == (4, True, None, 1)
        assert diag_events == []

    @pytest.mark.parametrize("broken_page", [1, 2])
    def test_page_of_only_broken_rows_beside_a_good_one(self, shinden_html, client_for, broken_page):
        pages = [shinden_html("search_mixed.html"), shinden_html("search_mixed_p2.html")]
        pages[broken_page - 1] = _break_all_hrefs(pages[broken_page - 1])
        results = search_series(client_for(pages[0], {_PAGE2_URL: pages[1]}), "one piece")
        assert _state(results) == ({1: 4, 2: 6}[broken_page], False, "invalid_rows", 2)

    @pytest.mark.parametrize(
        ("page2", "stop"),
        [
            pytest.param(lambda html, _resp: _with_more(html), "page_limit", id="page_limit"),
            pytest.param(lambda _html, resp: lambda _url: resp("", status=502), "http_error", id="http_error"),
            pytest.param(lambda _html, _resp: _CHALLENGE, "access_blocked", id="access_blocked"),
        ],
    )
    def test_broken_row_outranks_the_stop_reason_and_both_are_logged(
        self, shinden_html, client_for, fake_response, diag_events, page2, stop
    ):
        page1 = _break_href(shinden_html("search_mixed.html"), "/titles/12-one-piece")
        later = {_PAGE2_URL: page2(shinden_html("search_mixed_p2.html"), fake_response)}
        results = search_series(client_for(page1, later), "one piece")
        assert (results.complete, results.incomplete_reason) == (False, "invalid_rows")
        assert [e["reason"] for e in _event(diag_events, "shinden_search_incomplete")] == ["invalid_rows", stop]

    @pytest.mark.parametrize("later_is_broken_too", [True, False])
    def test_no_valid_row_at_all_raises(self, shinden_html, client_for, fake_response, later_is_broken_too):
        page2 = _break_all_hrefs(shinden_html("search_mixed_p2.html")) if later_is_broken_too else _CHALLENGE
        client = client_for(_break_all_hrefs(shinden_html("search_mixed.html")), {_PAGE2_URL: page2})
        with pytest.raises(ParseError, match="expected records are invalid"):
            search_series(client, "one piece")

    def test_first_page_challenge_still_raises(self, client_for):
        with pytest.raises(AccessBlockedError):
            search_series(client_for(_CHALLENGE), "frieren")


@pytest.mark.unit
class TestSearchCounter:
    @pytest.mark.parametrize(
        ("total", "reason", "mismatches"),
        [
            pytest.param(5, "count_mismatch", [(5, 4)], id="one-missing"),
            pytest.param(4, None, [], id="equal"),
            pytest.param(3, None, [(3, 4)], id="lower"),
        ],
    )
    def test_counter_against_the_hits(self, shinden_html, client_for, diag_events, total, reason, mismatches):
        results = search_series(client_for(_with_total(shinden_html("search_frieren.html"), total)), "frieren")
        assert _state(results) == (4, reason is None, reason, 1)
        assert results.total == total
        assert _event(diag_events, "shinden_count_mismatch") == [
            {"page": "search", "counter": "total", "expected": expected, "actual": actual} for expected, actual in mismatches
        ]

    def test_only_a_repeated_mismatch_of_one_search_is_left_out(self, shinden_html, client_for, diag_events):
        page1, page2 = (_with_total(shinden_html(name), 3) for name in ("search_frieren.html", "search_mixed_p2.html"))
        client = client_for(_with_more(page1), {f"{SHINDEN_BASE}/series?search=one+piece&page=3": page2})
        for _ in range(2):
            assert _state(search_series(client, "frieren")) == (8, True, None, 2)
        mismatches = [(e["expected"], e["actual"]) for e in _event(diag_events, "shinden_count_mismatch")]
        assert mismatches == [(3, 4), (3, 8)] * 2

    def test_missing_counter_alone_is_no_fault(self, shinden_html, client_for, diag_events):
        results = search_series(client_for(_without_counter(shinden_html("search_frieren.html"))), "frieren")
        assert _state(results) == (4, True, None, 1)
        assert results.total is None
        assert diag_events == []

    @pytest.mark.parametrize(
        ("first", "second", "total", "reason"),
        [(10, 85, 10, None), (0, 85, 0, None), (None, 85, 85, "count_mismatch"), (None, None, None, None)],
    )
    def test_later_counter_only_replaces_a_missing_one(self, shinden_html, client_for, first, second, total, reason):
        page1, page2 = (
            _without_counter(shinden_html(name)) if counter is None else _with_total(shinden_html(name), counter)
            for name, counter in (("search_mixed.html", first), ("search_mixed_p2.html", second))
        )
        results = search_series(client_for(page1, {_PAGE2_URL: page2}), "one piece")
        assert _state(results) == (10, reason is None, reason, 2)
        assert results.total == total

    def test_duplicate_inside_a_page_is_excluded_not_invalid(self, shinden_html, client_for):
        html = shinden_html("search_frieren.html").replace(
            "/series/68641-sousou-no-frieren-2nd-season", "/series/61064-sousou-no-frieren"
        )
        assert _state(search_series(client_for(_with_total(html, 3)), "frieren")) == (3, True, None, 1)

    def test_no_results_is_complete(self, shinden_html, client_for, diag_events):
        assert _state(search_series(client_for(shinden_html("search_empty.html")), "zzq")) == (0, True, None, 1)
        assert diag_events == []

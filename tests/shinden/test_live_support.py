import re
from dataclasses import replace
from types import SimpleNamespace

import pytest
from live import support
from live import test_dom_backends_live as dom_live
from live.support import (
    AUDIT_PROPERTY,
    BACKENDS,
    EPISODE_SAMPLES,
    Recorder,
    catalogue_records,
    check_paragraph_breaks,
    check_search_pagination,
    hit_by_id,
    parse_time_record,
    parse_times_ms,
    read_full_pages,
    series_record,
)

from alt_ani_core import dom
from alt_ani_core.dom import parse as parse_html
from alt_ani_core.models import EpisodeRow, SearchResults, SeriesHit
from alt_ani_core.shinden import search, xhr
from alt_ani_core.shinden.metadata import _parse_description
from alt_ani_core.shinden.utils import ParseTally
from alt_ani_core.testing import FakeResponse, FakeTransport, RecordingCancel
from alt_ani_core.transport.api import EXTRACTOR_PROFILE

from .conftest import EPISODE_URL, TRAP_ID


@pytest.fixture
def catalogue(shinden_html):
    return [shinden_html("episodes_titles_p1.html"), shinden_html("episodes_titles_p2.html")]


def _make_playable(html: str, count: int) -> str:
    row = '<li class="ep-row"><a class="ep-row__link" href="/episode/12-one-piece/view/{0}"><span class="ep-row__no">{0}</span></a></li>'
    numbers = iter(range(1, count + 1))
    changed, replaced = re.subn(
        r'<li class="ep-row".*?</li>', lambda _: row.format(next(numbers)), html, count=count, flags=re.DOTALL
    )
    assert replaced == count
    return changed


class _CountingSession:
    def __init__(self, shinden_html, fake_response) -> None:
        self.requests: list[str] = []
        self._answer = lambda name, url: fake_response(shinden_html(name), url=url)

    def get(self, url, *, headers=None, params=None):
        self.requests.append(url)
        return self._answer(
            {
                "https://shinden.pl/series": "search_frieren.html",
                "https://shinden.pl/series/61064-sousou-no-frieren": "series_frieren.html",
                "https://shinden.pl/series/61064-sousou-no-frieren/episodes": "episodes_frieren.html",
                "https://shinden.pl/episode/61064-sousou-no-frieren/view/227851": "episode_players.html",
            }[url],
            url,
        )


def _request(user_properties: list) -> SimpleNamespace:
    config = SimpleNamespace(getoption=lambda name, default: default)
    return SimpleNamespace(node=SimpleNamespace(user_properties=user_properties), config=config)


@pytest.fixture
def reported():
    return []


@pytest.fixture
def session(shinden_html, fake_response):
    return _CountingSession(shinden_html, fake_response)


@pytest.mark.unit
class TestReadFullPages:
    def test_full_pages_without_any_playable_episode_are_accepted(self, catalogue):
        pages = read_full_pages(catalogue)
        assert [len(page.row_keys) for page in pages] == [100, 100]
        assert [page.rows for page in pages] == [[], []]

    def test_both_backends_read_the_same_records(self, catalogue, monkeypatch):
        results = []
        for parse in BACKENDS.values():
            monkeypatch.setattr(dom, "_backend", parse)
            results.append(read_full_pages(catalogue))
        assert results[0] == results[1]

    def test_repeated_page_is_rejected(self, catalogue):
        with pytest.raises(AssertionError, match="page 2 repeats 100 earlier rows"):
            read_full_pages([catalogue[0], catalogue[0]])

    def test_short_page_is_rejected(self, shinden_html):
        with pytest.raises(AssertionError, match="page 1 has 28 rows"):
            read_full_pages([shinden_html("episodes_frieren.html")])

    @pytest.mark.parametrize("broken", [1, 100])
    def test_unreadable_rows_are_rejected(self, catalogue, broken):
        damaged = catalogue[1].replace('class="ep-row__link"', 'class="ep-row__broken"', broken)
        with pytest.raises(AssertionError, match=rf"page 2 has unreadable rows: {{'no_link': {broken}}}"):
            read_full_pages([catalogue[0], damaged])

    def test_one_time_per_page_and_run(self, catalogue):
        times = parse_times_ms(catalogue, runs=2)
        assert len(times) == 4
        assert all(ms > 0 for ms in times)


@pytest.mark.unit
class TestCatalogueRecords:
    def test_pages_without_playable_episodes(self, catalogue):
        shared = {"kind": "catalogue_page", "series_id": "12", "rows": 100, "playable": 0, "unavailable": 100}
        assert catalogue_records(read_full_pages(catalogue)) == [{**shared, "page": 1}, {**shared, "page": 2}]

    def test_mixed_page_keeps_the_fields_apart(self, catalogue):
        first, second = catalogue_records(read_full_pages([catalogue[0], _make_playable(catalogue[1], 3)]))
        assert (first["rows"], first["playable"], first["unavailable"]) == (100, 0, 100)
        assert (second["rows"], second["playable"], second["unavailable"]) == (100, 3, 97)


@pytest.mark.unit
class TestParseTimeRecord:
    def test_p95_covers_five_runs_over_every_page(self, catalogue, monkeypatch):
        asked = []

        def fixed(pages, runs):
            asked.append((pages, runs))
            return [float(ms) for ms in range(1, 11)]

        monkeypatch.setattr(support, "parse_times_ms", fixed)
        record = parse_time_record("stdlib", catalogue)
        assert asked == [(catalogue, 5)]
        assert record == {
            "kind": "parse_time",
            "backend": "stdlib",
            "rows": [100, 100],
            "bytes_max": max(len(html.encode()) for html in catalogue),
            "p95_ms": pytest.approx(10.45),
        }


@pytest.mark.unit
class TestSeriesRecord:
    @pytest.fixture
    def parsed(self, session):
        return dom_live._parse_everything(session, "frieren")

    def test_counts_come_from_the_parsed_pages(self, parsed):
        assert series_record(parsed) == {
            "kind": "series",
            "series_id": "61064",
            "hits": 4,
            "total": 4,
            "pages_fetched": 1,
            "complete": True,
            "incomplete_reason": None,
            "episode_id": "227851",
            "sources": 9,
        }

    def test_honeypot_is_not_a_source(self, parsed, shinden_html):
        listed = '"players": ['
        html = shinden_html("episode_players.html")
        assert html.count(listed) == 1
        trapped = html.replace(listed, f'{listed}{{"online_id": "{TRAP_ID}"}}, ')
        parsed["players"], _ = xhr.read_episode(trapped, EPISODE_URL, backend=xhr.BACKEND_NEW)
        assert series_record(parsed)["sources"] == 9

    @pytest.mark.parametrize("total", [None, 0, 85])
    def test_hits_and_counter_are_separate(self, parsed, total):
        parsed["search"] = replace(parsed["search"], total=total, pages_fetched=2, incomplete_reason="page_limit")
        record = series_record(parsed)
        assert (record["hits"], record["total"], record["pages_fetched"]) == (4, total, 2)
        assert (record["complete"], record["incomplete_reason"]) == (False, "page_limit")

    @pytest.mark.parametrize(
        "url", ["https://shinden.pl/episode/61064-x/view/abc", "https://example.com/episode/61064-x/view/1"]
    )
    def test_unrecognised_episode_url_gives_no_id(self, parsed, url):
        parsed["listing"] = replace(parsed["listing"], episodes=[EpisodeRow(1.0, "x", url)])
        assert series_record(parsed)["episode_id"] is None


@pytest.mark.unit
class TestRecorder:
    def test_replay_keeps_both_addresses_without_a_second_request(self):
        final_url = "https://shinden.pl/titles/1-x?sig=SECRET"
        live = FakeTransport().script(FakeResponse("page", final_url=final_url))
        recorder = Recorder(live.open(EXTRACTOR_PROFILE))
        url, params = "https://shinden.pl/series/1-x", {"strona": 1}
        recorded = recorder.get(url, params=params)
        replayed = recorder.replay().get(url, params=params)
        assert (recorded.url, recorded.final_url) == (replayed.url, replayed.final_url) == (url, final_url)
        assert list(recorder.answers) == [(url, (("strona", 1),))]
        assert live.urls == [url]
        assert "SECRET" not in repr(recorded)


@pytest.mark.unit
class TestLiveTestsReportOnce:
    """Runs the real live test functions on a stand-in session."""

    def test_series(self, session, monkeypatch, reported):
        recorder = Recorder(session)
        dom_live._parse_everything(recorder, "frieren")
        recorded_requests = list(session.requests)
        dom_live.test_both_backends_give_the_same_dtos({"frieren": recorder}, "frieren", monkeypatch, _request(reported))
        assert [(name, value["kind"]) for name, value in reported] == [(AUDIT_PROPERTY, "series")]
        assert session.requests == recorded_requests
        assert len(recorded_requests) == 4

    def test_catalogue(self, catalogue, monkeypatch, reported):
        dom_live.test_long_catalogue_pages_are_full_distinct_and_equal_on_both_backends(
            catalogue, monkeypatch, _request(reported)
        )
        assert [(name, value["page"]) for name, value in reported] == [(AUDIT_PROPERTY, 1), (AUDIT_PROPERTY, 2)]

    def test_parse_time_also_stays_on_stdout(self, catalogue, monkeypatch, reported, capsys):
        monkeypatch.setattr(support, "parse_times_ms", lambda pages, runs: [2.0] * 10)
        dom_live.test_episode_list_parse_time(catalogue, monkeypatch, _request(reported))
        assert [(name, value["backend"]) for name, value in reported] == [(AUDIT_PROPERTY, name) for name in BACKENDS]
        size = max(len(html.encode()) for html in catalogue)
        assert capsys.readouterr().out.splitlines() == [
            f"T3B_DESKTOP backend={name} rows=[100, 100] bytes_max={size} p95_ms=2.0" for name in BACKENDS
        ]


@pytest.mark.unit
class TestHitById:
    def test_ignores_result_order(self, shinden_html):
        hits = search._parse_page(shinden_html("search_frieren.html"), ParseTally("search"), set(), first=True).hits
        assert hit_by_id(hits[::-1], EPISODE_SAMPLES["frieren"]).id == EPISODE_SAMPLES["frieren"]

    def test_missing_id_fails(self):
        with pytest.raises(AssertionError, match="series 1 is missing"):
            hit_by_id([], "1")


def _show_more(query: str, page: int) -> str:
    return f'<a href="/series?search={query}&amp;page={page}" data-sh-wiecej="">Pokaż więcej</a>'


def _linked_pages(count: int) -> list[str]:
    return [_show_more("one+piece", number + 1) for number in range(1, count + 1)]


def _results(*ids: str, total: int | None, pages: int = 2, reason: str | None = None) -> SearchResults:
    hits = [SeriesHit(id=i, slug="x", title="X", url=f"https://shinden.pl/series/{i}-x", series_type="TV") for i in ids]
    return SearchResults(hits=hits, total=total, pages_fetched=pages, incomplete_reason=reason)


@pytest.mark.unit
class TestCheckSearchPagination:
    @pytest.fixture
    def searched(self, shinden_html, fake_response):
        """A request for any page but the two stored ones is a KeyError."""

        def _search(*, total: int = 85, first: str = "one+piece", more: str = "") -> tuple[SearchResults, str, list[str]]:
            link = 'search=one+piece&amp;page=2" data-sh-wiecej'
            page1 = shinden_html("search_mixed.html")
            assert page1.count(link) == 1
            pages = {
                "https://shinden.pl/series": page1.replace(link, link.replace("one+piece", first)),
                f"https://shinden.pl/series?search={first}&page=2": shinden_html("search_mixed_p2.html") + more,
            }
            requested = []

            def get(url, headers=None, params=None):
                requested.append(url)
                return fake_response(pages[url].replace("<b>85</b>", f"<b>{total}</b>"), url=url)

            recorder = Recorder(SimpleNamespace(get=get))
            results = search.search_series(recorder, "one piece", cancel=RecordingCancel())
            assert requested == list(pages)
            assert (len(results.hits), results.total) == (10, total)
            return results, "one piece", [answer.text for answer in recorder.answers.values()]

        return _search

    def test_natural_end_is_accepted(self, searched):
        found = searched(total=10)
        assert found[0].complete
        check_search_pagination(*found)

    def test_page_limit_is_accepted_and_stays_incomplete(self, searched):
        found = searched(more=_show_more("one+piece", 3))
        check_search_pagination(*found)
        assert (found[0].complete, found[0].incomplete_reason) == (False, "page_limit")

    @pytest.mark.parametrize(("query", "page"), [("one+piece", 2), ("one+piece", 1), ("frieren", 3)])
    def test_page_limit_with_a_wrong_next_link_is_rejected(self, searched, query, page):
        found = searched(more=_show_more(query, page))
        assert found[0].incomplete_reason == "page_limit"
        with pytest.raises(AssertionError, match="page 2 links to"):
            check_search_pagination(*found)

    @pytest.mark.parametrize(("total", "more"), [(10, ""), (85, _show_more("one+piece", 3))], ids=["end", "limit"])
    def test_followed_link_to_another_query_is_rejected(self, searched, total, more):
        with pytest.raises(AssertionError, match="page 1 links to"):
            check_search_pagination(*searched(total=total, first="frieren", more=more))

    def test_lost_show_more_link_is_rejected(self, searched):
        found = searched()
        assert found[0].incomplete_reason == "count_mismatch"
        with pytest.raises(AssertionError, match="count_mismatch"):
            check_search_pagination(*found)

    @pytest.mark.parametrize(
        "results",
        [
            pytest.param(_results("1", "2", total=None), id="end-no-counter"),
            pytest.param(_results("1", "2", total=2, pages=1), id="end-single-page"),
            pytest.param(_results("1", "2", total=1), id="end-counter-too-low"),
            pytest.param(_results("1", "1", total=2), id="end-repeated-id"),
            pytest.param(_results(total=0), id="end-no-hits"),
            pytest.param(_results("1", "2", total=None, reason="page_limit"), id="limit-no-counter"),
            pytest.param(_results("1", "2", total=9, pages=1, reason="page_limit"), id="limit-single-page"),
            pytest.param(_results("1", "2", total=9, pages=3, reason="page_limit"), id="limit-exceeded"),
            pytest.param(_results("1", "2", total=2, reason="page_limit"), id="limit-counter-equal"),
            pytest.param(_results("1", "2", total=1, reason="page_limit"), id="limit-counter-too-low"),
            pytest.param(_results("1", "1", total=9, reason="page_limit"), id="limit-repeated-id"),
            pytest.param(_results("1", "", total=9, reason="page_limit"), id="limit-empty-id"),
            pytest.param(_results(total=9, reason="page_limit"), id="limit-no-hits"),
            pytest.param(_results("1", "2", total=9, reason="invalid_rows"), id="invalid-rows"),
            pytest.param(_results("1", "2", total=9, reason="http_error"), id="http-error"),
        ],
    )
    def test_anything_else_is_rejected(self, results):
        with pytest.raises(AssertionError, match="hits of"):
            check_search_pagination(results, "one piece", _linked_pages(results.pages_fetched))

    def test_page_limit_must_match_the_configured_one(self, monkeypatch):
        monkeypatch.setattr(search, "MAX_SEARCH_PAGES", 3)
        check_search_pagination(_results("1", "2", total=2), "one piece", _linked_pages(2))
        with pytest.raises(AssertionError, match="hits of"):
            check_search_pagination(_results("1", "2", total=9, reason="page_limit"), "one piece", _linked_pages(2))


@pytest.mark.unit
class TestCheckParagraphBreaks:
    @pytest.mark.parametrize(
        ("inner", "count"),
        [
            ("<p>Jeden.</p><p>Dwa.</p>", 2),
            ("Przed.<p>Jeden.<br>Dwa.</p><p> </p><p>Trzy <em>x</em>.</p>Po.", 2),
            ("Jeden.<br>Dwa.", 0),
            ("To jest przykład.<p>przykład.</p><p>Dalej.</p>", 2),
            ("<p>Raz.</p><p>Raz.</p>", 2),
        ],
    )
    def test_accepts_the_parsed_description(self, inner, count):
        html = f'<div id="description">{inner}</div>'
        assert check_paragraph_breaks(html, _parse_description(parse_html(html))) == count

    @pytest.mark.parametrize(
        ("inner", "glued"),
        [
            ("<p>Jeden.</p><p>Dwa.</p>", "Jeden.Dwa."),
            ("<p>Jeden.</p><p>Dwa.</p>", "Jeden. Dwa."),
            ("<p>Jeden.<br>Dwa.</p><p>Trzy.</p>", "Jeden.\n\nDwa.Trzy."),
            ("To jest przykład.<p>przykład.</p><p>Dalej.</p>", "To jest przykład.\n\nprzykład.Dalej."),
            ("Raz.<p>Raz.</p><p>Dwa.</p>", "Raz.Raz.\n\nDwa."),
        ],
    )
    def test_lost_break_is_caught(self, inner, glued):
        with pytest.raises(AssertionError, match="is glued to its neighbour"):
            check_paragraph_breaks(f'<div id="description">{inner}</div>', glued)

    def test_lost_text_is_caught(self):
        with pytest.raises(AssertionError, match="paragraph 2 of 2 is missing"):
            check_paragraph_breaks('<div id="description"><p>Jeden.</p><p>Dwa.</p></div>', "Jeden.")

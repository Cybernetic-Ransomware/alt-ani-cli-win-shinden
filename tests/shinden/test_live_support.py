import pytest
from live.support import (
    BACKENDS,
    EPISODE_SAMPLES,
    check_paragraph_breaks,
    hit_by_id,
    parse_times_ms,
    read_full_pages,
)

from alt_ani_core import dom
from alt_ani_core.dom import parse as parse_html
from alt_ani_core.shinden import search
from alt_ani_core.shinden.metadata import _parse_description
from alt_ani_core.shinden.utils import ParseTally


@pytest.fixture
def catalogue(shinden_html):
    return [shinden_html("episodes_titles_p1.html"), shinden_html("episodes_titles_p2.html")]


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
class TestHitById:
    def test_ignores_result_order(self, shinden_html):
        hits = search._parse_page(shinden_html("search_frieren.html"), ParseTally("search"), set(), first=True).hits
        assert hit_by_id(hits[::-1], EPISODE_SAMPLES["frieren"]).id == EPISODE_SAMPLES["frieren"]

    def test_missing_id_fails(self):
        with pytest.raises(AssertionError, match="series 1 is missing"):
            hit_by_id([], "1")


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

"""Request-free parts of the live checks, so tests/shinden can verify them offline."""

import statistics
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from alt_ani_core.dom import parse as parse_html
from alt_ani_core.dom import selectolax_backend, stdlib_backend
from alt_ani_core.models import SearchResults, SeriesHit
from alt_ani_core.shinden import episode, search, series
from alt_ani_core.shinden.utils import ParseTally
from alt_ani_core.transport.api import HttpStatusError

BACKENDS = {"selectolax": selectolax_backend.parse, "stdlib": stdlib_backend.parse}

FRIEREN_ID = "61064"
FRIEREN_SEQUEL_ID = "68641"
# "one piece" itself has no online episodes, so its sample is the Fan Letter special
EPISODE_SAMPLES = {"frieren": FRIEREN_ID, "one piece": "68742", "spy x family": "67898"}
LONG_CATALOGUE_URL = "https://shinden.pl/titles/12-one-piece"
AUDIT_PROPERTY = "live_audit"


@dataclass(frozen=True)
class Recorded:
    status_code: int
    text: str
    url: str
    final_url: str = field(repr=False)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise HttpStatusError(self.status_code, url=self.url)


class Recorder:
    """Records live answers on the first pass and replays them afterwards, so every reader sees the same bytes."""

    def __init__(self, live) -> None:
        self._live = live
        self.answers: dict[tuple[str, tuple], Recorded] = {}

    def get(self, url, *, headers=None, params=None):
        key = (url, tuple(sorted((params or {}).items())))
        if key not in self.answers:
            if self._live is None:
                raise AssertionError(f"not recorded: {url} {params}")
            resp = self._live.get(url, headers=headers, params=params)
            self.answers[key] = Recorded(resp.status_code, resp.text, url, resp.final_url)
        return self.answers[key]

    def replay(self) -> Recorder:
        copy = Recorder(None)
        copy.answers = self.answers
        return copy


def hit_by_id(hits: Sequence[SeriesHit], series_id: str) -> SeriesHit:
    found = next((h for h in hits if h.id == series_id), None)
    assert found is not None, f"series {series_id} is missing from {len(hits)} search hits"
    return found


def check_search_pagination(results: SearchResults, query: str, pages: Sequence[str]) -> None:
    ids = [hit.id for hit in results.hits]
    state = f"{len(ids)} hits of {results.total}, pages={results.pages_fetched}, reason={results.incomplete_reason}"
    assert 1 < results.pages_fetched <= search.MAX_SEARCH_PAGES, state
    assert results.total is not None, state
    assert ids and all(ids), state
    assert len(set(ids)) == len(ids), f"repeated ids: {state}"
    if results.complete:
        assert len(ids) == results.total, state
    else:
        assert results.incomplete_reason == "page_limit", state
        assert results.pages_fetched == search.MAX_SEARCH_PAGES, state
        assert len(ids) < results.total, state
    assert len(pages) == results.pages_fetched, f"{len(pages)} recorded pages: {state}"
    hrefs = [search._next_href(parse_html(html)) for html in pages]
    # search_series checks only the route of a link, so a wrong page or query looks like a normal page limit
    for number, href in enumerate(hrefs[:-1] if results.complete else hrefs, start=1):
        params = parse_qs(urlsplit(href or "").query)
        followed = params.get("search"), params.get("page")
        assert followed == ([query], [str(number + 1)]), f"page {number} links to {followed}"


@dataclass(frozen=True)
class FullPage(series._EpisodePage):
    unavailable: int


def read_full_pages(pages: Sequence[str]) -> list[FullPage]:
    """Raw rows only: a long catalogue may have no playable episode at all."""
    parsed = []
    seen: set[str] = set()
    for number, html in enumerate(pages, start=1):
        tally = ParseTally("episodes")
        page = series._parse_page(html, tally)
        parsed.append(FullPage(**vars(page), unavailable=tally.excluded["unavailable"]))
        keys = set(page.row_keys)
        assert not tally.invalid, f"page {number} has unreadable rows: {dict(tally.invalid)}"
        assert len(page.row_keys) == series.EPISODES_PER_PAGE, f"page {number} has {len(page.row_keys)} rows"
        assert len(keys) == len(page.row_keys), f"page {number} repeats its own rows"
        repeated = len(keys & seen)
        assert repeated <= series.MAX_PAGE_OVERLAP, f"page {number} repeats {repeated} earlier rows"
        seen |= keys
    return parsed


def parse_times_ms(pages: Sequence[str], runs: int) -> list[float]:
    times = []
    for _ in range(runs):
        for html in pages:
            tally = ParseTally("episodes")
            start = time.perf_counter()
            series._parse_page(html, tally)
            times.append((time.perf_counter() - start) * 1000)
    return times


def report(request, record: dict) -> None:
    # pytest would copy it into the JUnit testcase, which the default xunit2 schema forbids
    if not request.config.getoption("xmlpath", None):
        request.node.user_properties.append((AUDIT_PROPERTY, record))


def parse_time_record(backend: str, pages: Sequence[str]) -> dict:
    """Times whatever parser is active; the caller switches it to the named backend first."""
    return {
        "kind": "parse_time",
        "backend": backend,
        "rows": [len(page.row_keys) for page in read_full_pages(pages)],
        "bytes_max": max(len(html.encode()) for html in pages),
        "p95_ms": statistics.quantiles(parse_times_ms(pages, runs=5), n=20)[-1],
    }


def catalogue_records(pages: Sequence[FullPage]) -> list[dict]:
    series_id = series.parse_series_url(LONG_CATALOGUE_URL).id
    return [
        {
            "kind": "catalogue_page",
            "series_id": series_id,
            "page": number,
            "rows": len(page.row_keys),
            "playable": len(page.rows),
            "unavailable": page.unavailable,
        }
        for number, page in enumerate(pages, start=1)
    ]


def series_record(parsed: dict) -> dict:
    found, listing = parsed["search"], parsed["listing"]
    # an unexpected URL shape must not fail the test just for reporting
    path = episode.episode_path(listing.episodes[-1].url)
    return {
        "kind": "series",
        "series_id": listing.ref.id,
        "hits": len(found.hits),
        "total": found.total,
        "pages_fetched": found.pages_fetched,
        "complete": found.complete,
        "incomplete_reason": found.incomplete_reason,
        "episode_id": path.rsplit("/", 1)[1] if path else None,
        "sources": len(parsed["players"]),
    }


def _squeeze(text: str) -> str:
    return "".join(text.split())


def check_paragraph_breaks(html: str, description: str) -> int:
    """Every non-empty source <p> must start and end at a paragraph break of the parsed description."""
    source = [text for p in parse_html(html).css("div#description p") if (text := _squeeze(p.text()))]
    joined = ""
    breaks = {0}
    for paragraph in description.split("\n\n"):
        joined += _squeeze(paragraph)
        breaks.add(len(joined))
    position = 0
    for number, text in enumerate(source, start=1):
        starts = [at for at in sorted(breaks) if at >= position and joined.startswith(text, at) and at + len(text) in breaks]
        # booleans only, so a failure never prints the description
        found, separated = text in joined[position:], bool(starts)
        assert found, f"source paragraph {number} of {len(source)} is missing from the description"
        assert separated, f"source paragraph {number} of {len(source)} is glued to its neighbour"
        position = starts[0] + len(text)
    return len(source)

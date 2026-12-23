"""T3b, opt-in: full live Shinden pages, fetched once, parse to the same DTOs on the selectolax and stdlib backends."""

import statistics
import tempfile
from pathlib import Path

import pytest

from alt_ani_cli.paths import flaresolverr_url
from alt_ani_core import dom
from alt_ani_core.config import AccessConfig
from alt_ani_core.shinden import metadata, search, series, xhr
from alt_ani_core.transport import clearance
from alt_ani_core.transport.curl import CurlTransport

from .support import (
    BACKENDS,
    EPISODE_SAMPLES,
    LONG_CATALOGUE_URL,
    Recorder,
    hit_by_id,
    parse_times_ms,
    read_full_pages,
)

FLARESOLVERR_URL = flaresolverr_url()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not FLARESOLVERR_URL, reason="ALT_ANI_CLI_FLARESOLVERR_URL is not set"),
]


def _parse_everything(client, query: str) -> dict:
    hits = search.search_series(client, query).hits
    ref = series.parse_series_url(hit_by_id(hits, EPISODE_SAMPLES[query]).url)
    listing = series.list_episodes(client, ref)
    meta = metadata.fetch_series_metadata(client, ref)
    assert listing.episodes, f"series {ref.id} has no online episodes left; pick another sample"
    episode_url = listing.episodes[-1].url
    players, page_xhr = xhr.read_episode(client.get(episode_url).text, episode_url, backend=xhr.BACKEND_NEW)
    return {
        "hits": hits,
        "listing": listing,
        "metadata": meta,
        "players": players,
        "xhr": (page_xhr.backend, page_xhr.fallback_reason, page_xhr.context is not None),
    }


@pytest.fixture(scope="module")
def live():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(clearance, "save_cached", lambda *a, **k: None)
        found = clearance.get_clearance(
            AccessConfig(flaresolverr_url=FLARESOLVERR_URL), Path(tempfile.mkdtemp(prefix="t3b-clearance-"))
        )
    with CurlTransport().open(clearance.shinden_profile(found)) as session:
        yield session


@pytest.fixture(scope="module")
def recorded(live):
    recorders = {}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dom, "_backend", BACKENDS["selectolax"])
        for query in EPISODE_SAMPLES:
            recorders[query] = Recorder(live)
            _parse_everything(recorders[query], query)
    return recorders


@pytest.fixture(scope="module")
def catalogue_pages(live):
    pages = []
    for number in (1, 2):
        resp = series._get_page(live, LONG_CATALOGUE_URL, number)
        resp.raise_for_status()
        pages.append(resp.text)
    return pages


@pytest.mark.parametrize("query", EPISODE_SAMPLES)
def test_both_backends_give_the_same_dtos(recorded, query, monkeypatch):
    results = {}
    for name, parse in BACKENDS.items():
        monkeypatch.setattr(dom, "_backend", parse)
        results[name] = _parse_everything(recorded[query].replay(), query)
    for part in results["selectolax"]:
        assert results["stdlib"][part] == results["selectolax"][part], part
    assert results["stdlib"]["listing"].complete


def test_long_catalogue_pages_are_full_distinct_and_equal_on_both_backends(catalogue_pages, monkeypatch):
    results = {}
    for name, parse in BACKENDS.items():
        monkeypatch.setattr(dom, "_backend", parse)
        results[name] = read_full_pages(catalogue_pages)
    assert results["stdlib"] == results["selectolax"]


def test_episode_list_parse_time(catalogue_pages, monkeypatch):
    """Desktop numbers for comparison with the device; the 300 ms p95 limit applies to the phone only."""
    for name, parse in BACKENDS.items():
        monkeypatch.setattr(dom, "_backend", parse)
        rows = [len(page.row_keys) for page in read_full_pages(catalogue_pages)]
        p95 = statistics.quantiles(parse_times_ms(catalogue_pages, runs=5), n=20)[-1]
        bytes_max = max(len(html.encode()) for html in catalogue_pages)
        print(f"T3B_DESKTOP backend={name} rows={rows} bytes_max={bytes_max} p95_ms={p95:.1f}")

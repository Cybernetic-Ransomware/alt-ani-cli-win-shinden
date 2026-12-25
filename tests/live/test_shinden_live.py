"""Opt-in live checks (``just test-live``): structural asserts only, ~20 requests, CF cache never written."""

import json

import pytest

from alt_ani_cli.paths import flaresolverr_url
from alt_ani_core.config import GUEST_AUTH, SHINDEN_API_BASE, SHINDEN_XHR_BASE, AccessConfig
from alt_ani_core.dom import parse as parse_html
from alt_ani_core.redaction import redact_text
from alt_ani_core.shinden import api, episode, metadata, search, series, xhr
from alt_ani_core.transport import clearance
from alt_ani_core.transport.curl import CurlTransport

from .support import (
    EPISODE_SAMPLES,
    FRIEREN_ID,
    FRIEREN_SEQUEL_ID,
    Recorder,
    check_paragraph_breaks,
    check_search_pagination,
    hit_by_id,
)

FLARESOLVERR_URL = flaresolverr_url()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not FLARESOLVERR_URL, reason="ALT_ANI_CLI_FLARESOLVERR_URL is not set"),
]


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    cache_dir = tmp_path_factory.mktemp("clearance-cache")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(clearance, "save_cached", lambda *a, **k: None)
        found = clearance.get_clearance(AccessConfig(flaresolverr_url=FLARESOLVERR_URL), cache_dir)
    session = CurlTransport().open(clearance.shinden_profile(found))
    yield session
    session.close()


@pytest.fixture(scope="module")
def frieren_hit(client):
    return hit_by_id(search.search_series(client, "frieren").hits, FRIEREN_ID)


@pytest.fixture(scope="module")
def listing(client, frieren_hit):
    return series.list_episodes(client, series.parse_series_url(frieren_hit.url))


def test_search_follows_show_more_to_the_end_or_the_page_limit(client):
    recorder = Recorder(client)
    results = search.search_series(recorder, "one piece")
    check_search_pagination(results, "one piece", [answer.text for answer in recorder.answers.values()])


def test_search_hits_are_well_formed(frieren_hit):
    assert frieren_hit.id.isdigit()
    assert frieren_hit.title
    assert frieren_hit.series_type


def test_series_metadata_is_parsed(client, frieren_hit):
    page = Recorder(client)
    meta = metadata.fetch_series_metadata(page, series.parse_series_url(frieren_hit.url))
    assert meta.air_date_sort is not None
    assert meta.description
    assert meta.tags
    assert FRIEREN_SEQUEL_ID in {r.id for r in meta.related}
    assert all(r.id.isdigit() and ("/series/" in r.url or "/titles/" in r.url) for r in meta.related)
    check_paragraph_breaks(page.get(frieren_hit.url).text, meta.description)


def test_episode_list_is_complete_and_ascending(listing):
    assert listing.complete
    numbers = [ep.number for ep in listing.episodes]
    assert numbers and numbers == sorted(numbers)
    assert all("/episode/" in ep.url for ep in listing.episodes)


@pytest.mark.parametrize(("query", "series_id"), EPISODE_SAMPLES.items())
def test_honeypot_contract_holds_across_series(client, query, series_id):
    """Page reads only, no XHR; one fixture is no proof that every page shares the honeypot contract."""
    hit = hit_by_id(search.search_series(client, query).hits, series_id)
    found = series.list_episodes(client, series.parse_series_url(hit.url))
    assert found.episodes
    resp = client.get(found.episodes[-1].url)
    resp.raise_for_status()
    tree = parse_html(resp.text)
    data = json.loads(tree.css_first("script#episode-players-data").text())
    assert "pulapka" in data
    page = episode.read_players(tree)
    assert page.trap_id is not None
    assert page.trap_id not in page.player_ids
    hidden = [
        n
        for n in tree.css(".ep-pl-list li.ep-pl-row, .ep-pl-list [data-online-id]")
        if "hidden" in n.attributes or n.attributes.get("aria-hidden") == "true"
    ]
    assert all(n.attributes.get("data-online-id") == page.trap_id for n in hidden)


def test_players_parse_and_exclude_honeypot(client, listing):
    resp = client.get(listing.episodes[-1].url)
    resp.raise_for_status()
    page = episode.read_players(parse_html(resp.text))
    assert page.players
    assert page.trap_id not in {p.online_id for p in page.players}


def test_player_load_body_is_whole_seconds(client, listing):
    # contract gate for api.resolve_embed's wait parser; one player_load, no player_show
    resp = client.get(listing.episodes[-1].url)
    resp.raise_for_status()
    online_id = episode.parse_players(resp.text)[0].online_id
    load = client.get(f"{SHINDEN_API_BASE}/xhr/{online_id}/player_load?auth={GUEST_AUTH}")
    body = load.text.strip()
    shape = f"status={load.status_code} content_type={load.headers.get('content-type')!r} len={len(load.text)} head={redact_text(body[:40])!r}"
    assert load.status_code == 200, shape
    seconds, reason = api._wait_reason(body)
    assert seconds is not None, f"{reason} {shape}"


def test_new_xhr_resolves_an_iframe_with_the_page_token(client, listing):
    players, page_xhr = xhr.load_episode(client, listing.episodes[-1].url, backend=xhr.BACKEND_NEW)
    assert players
    assert page_xhr.backend == xhr.BACKEND_NEW, f"fallback_reason={page_xhr.fallback_reason}"
    assert page_xhr.context is not None
    assert page_xhr.context.endpoint == SHINDEN_XHR_BASE
    page_xhr.begin_operation()
    embed = api.resolve_embed(client, players[0].online_id, xhr=page_xhr)
    assert embed.url.startswith("https://")
    assert page_xhr.refresh_used is False

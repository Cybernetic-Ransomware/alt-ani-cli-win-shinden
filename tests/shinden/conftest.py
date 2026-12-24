from pathlib import Path
from unittest.mock import MagicMock

import pytest

from alt_ani_core import dom
from alt_ani_core.dom import selectolax_backend, stdlib_backend
from alt_ani_core.transport.api import HttpStatusError

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "shinden"


@pytest.fixture(autouse=True, params=["selectolax", "stdlib"])
def dom_backend(request, monkeypatch) -> str:
    """Every parser test runs on both backends: selectolax on desktop, the stdlib one on Android."""
    backends = {"selectolax": selectolax_backend.parse, "stdlib": stdlib_backend.parse}
    monkeypatch.setattr(dom, "_backend", backends[request.param])
    return request.param


@pytest.fixture
def shinden_html():
    """Sanitised Shinden 2.5 responses from tests/fixtures/shinden/."""

    def _load(name: str) -> str:
        return (FIXTURES_DIR / name).read_text(encoding="utf-8")

    return _load


TEST_TOKEN = "VGVzdFRva2VuRm9yVW5pdFRlc3RzT25seQ+/=="
EPISODE_URL = "https://shinden.pl/episode/61064-sousou-no-frieren/view/227851"
TRAP_ID = "2045542847"
_ISLAND = '<div class="ep-players__island" data-sh-module="episode-players">'


@pytest.fixture
def episode_page(shinden_html):
    """episode_players.html with a test token injected; fixture files never hold data-player-auth themselves."""

    def _make(token: str | None = TEST_TOKEN, xhr: str | None = "//shinden.pl/xhr") -> str:
        html = shinden_html("episode_players.html")
        if token is not None:
            html = html.replace(_ISLAND, _ISLAND[:-1] + f' data-player-auth="{token}">', 1)
        if xhr is None:
            html = html.replace('"xhr": "//shinden.pl/xhr", ', "", 1)
        else:
            html = html.replace('"xhr": "//shinden.pl/xhr"', f'"xhr": "{xhr}"', 1)
        return html

    return _make


@pytest.fixture
def diag_events(monkeypatch):
    """Record diagnostics events as (event, fields) instead of writing the log."""
    from alt_ani_core import diagnostics

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(diagnostics, "_emit", lambda event, **fields: events.append((event, fields)))
    return events


@pytest.fixture
def fake_response():
    """Build an HttpResponse double; status >= 400 makes raise_for_status() raise."""

    def _make(text: str = "", status: int = 200, url: str = "") -> MagicMock:
        resp = MagicMock(status_code=status, text=text, url=url, final_url=url)
        if status >= 400:
            resp.raise_for_status.side_effect = HttpStatusError(status)
        else:
            resp.raise_for_status.return_value = None
        return resp

    return _make

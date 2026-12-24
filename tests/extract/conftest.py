import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from alt_ani_core.testing import requested_url

FIXTURES_DIR = Path(__file__).parent.parent / "fixtures" / "extract"


@pytest.fixture
def load_fixture():
    def _load(name: str):
        text = (FIXTURES_DIR / name).read_text(encoding="utf-8")
        return json.loads(text) if name.endswith(".json") else text

    return _load


def _fake_response(body):
    resp = MagicMock(status_code=200, **{"raise_for_status.return_value": None})
    if isinstance(body, Exception):
        resp.raise_for_status.side_effect = body
    elif isinstance(body, str):
        resp.text = body
    else:
        resp.json.return_value = body
    return resp


def _replies(bodies):
    responses = iter([_fake_response(body) for body in bodies])

    def _reply(url, *, params=None, **_kwargs):
        response = next(responses)
        response.url, response.final_url = url, requested_url(url, params)
        return response

    return _reply


@pytest.fixture
def fake_session():
    """Serve bodies in call order (``str`` as ``.text``, an exception from ``raise_for_status``, else ``.json()``)."""

    def _install(*, get=(), post=()):
        session = MagicMock()
        session.get.side_effect = _replies(get)
        session.post.side_effect = _replies(post)
        session.__enter__.return_value = session
        session.__exit__.return_value = False
        session.transport = MagicMock()
        session.transport.open.return_value = session
        return session

    return _install

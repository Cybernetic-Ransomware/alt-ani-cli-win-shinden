import webbrowser

from alt_ani_cli.content import CONTENT
from alt_ani_cli.ui import progress
from alt_ani_core.models import EpisodeRow
from alt_ani_core.shinden import episode as shinden_episode

_PROG = CONTENT["progress"]


def open_episode_page(ep: EpisodeRow) -> None:
    path = shinden_episode.episode_path(ep.url)
    url = shinden_episode.episode_url_from_path(path) if path is not None else None
    if url is None:
        progress.warn(_PROG["browser_bad_url"].format(number=ep.number))
        return
    try:
        opened = webbrowser.open(url)
    except Exception:  # a broken desktop or $BROWSER setup must not end the session
        opened = False
    if opened:
        progress.info(_PROG["browser_opened"].format(number=ep.number))
    else:
        progress.warn(_PROG["browser_failed"].format(url=url))

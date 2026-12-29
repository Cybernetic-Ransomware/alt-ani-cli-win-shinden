from alt_ani_cli.content import EXCEPTIONS
from alt_ani_core.errors import NoStreamError
from alt_ani_core.rules.stream_url import is_stream_url as is_player_url


class InvalidStreamUrlError(NoStreamError):
    """Carries no part of the refused address."""


def require_player_url(url: object) -> None:
    if not is_player_url(url):
        raise InvalidStreamUrlError(EXCEPTIONS["player"]["invalid_stream_url"]).coded("player.invalid_stream_url")

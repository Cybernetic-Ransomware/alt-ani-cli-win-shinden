from typing import Literal

from alt_ani_cli.player import mpv, vlc
from alt_ani_core.models import StreamVariant


def writes_mpv_log(kind: Literal["mpv", "vlc"], mpv_log: bool) -> bool:
    return kind == "mpv" and mpv_log


def build_command(
    kind: Literal["mpv", "vlc"],
    stream: StreamVariant,
    *,
    title: str,
    no_detach: bool = False,
    mpv_log: bool = False,
) -> list[str]:
    if kind == "vlc":
        return vlc.build(stream, title=title)
    return mpv.build(stream, title=title, no_detach=no_detach, mpv_log=mpv_log)

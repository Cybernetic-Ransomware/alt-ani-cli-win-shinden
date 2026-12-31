import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Literal

from alt_ani_cli.content import CONTENT
from alt_ani_cli.player import build_command, writes_mpv_log
from alt_ani_cli.ui import progress
from alt_ani_core.models import StreamVariant


@dataclass
class PlayResult:
    rc: int
    elapsed: float  # seconds; 0.0 in detached mode, where it isn't measured


def play(
    stream: StreamVariant,
    *,
    kind: Literal["mpv", "vlc"],
    title: str,
    no_detach: bool = False,
    mpv_log: bool = False,
) -> PlayResult:
    cmd = build_command(kind, stream, title=title, no_detach=no_detach, mpv_log=mpv_log)
    if writes_mpv_log(kind, mpv_log):
        progress.warn(CONTENT["progress"]["mpv_log_warning"])

    if no_detach:
        start = time.monotonic()
        rc = subprocess.run(cmd).returncode
        return PlayResult(rc=rc, elapsed=time.monotonic() - start)

    kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True

    subprocess.Popen(cmd, **kwargs)
    return PlayResult(rc=0, elapsed=0.0)

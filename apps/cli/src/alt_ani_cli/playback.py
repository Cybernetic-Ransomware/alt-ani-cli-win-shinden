"""Desktop playback reporting: what counts as started, failed or confirmed is a property of mpv/VLC, not of the engine."""

import re
from collections.abc import Iterable

from alt_ani_cli.args import CliOptions
from alt_ani_cli.content import CONTENT
from alt_ani_cli.player import mpv, vlc, writes_mpv_log
from alt_ani_cli.player.runner import PlayResult
from alt_ani_cli.ui import progress
from alt_ani_core import diagnostics
from alt_ani_core.models import EmbedURL, Stream, StreamProtocol, StreamVariant
from alt_ani_core.redaction import display_host

_PROG = CONTENT["progress"]

# narrower than HTTP allows: a damaged name may hold a value or a URL, e.g. "Cookie: sid=1"
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")
# the container comes from the site's metadata and may be any text
_EXT_RE = re.compile(r"[A-Za-z0-9]{1,5}")
_MANIFEST_EXT = {StreamProtocol.HLS: "m3u8", StreamProtocol.DASH: "mpd"}
_UNKNOWN_EXT = "unknown"

# rc == 0 this fast rarely means real playback — mpv.net forwards the URL to an
# already-running window over IPC and exits instantly regardless of what happened next.
_FAST_EXIT_THRESHOLD_SEC = 2.0


def episode_title(series_title: str, number: float) -> str:
    return f"{series_title} — Odcinek {number:g}"


def playback_confirmed(result: PlayResult, no_detach: bool) -> bool:
    """Whether playback should count toward watch history — same verdict as report_playback."""
    if not no_detach:
        return True  # detached mode can't measure rc/elapsed; keep the prior behavior
    return result.rc == 0 and result.elapsed >= _FAST_EXIT_THRESHOLD_SEC


def warn_unsupported_headers(variant: StreamVariant, kind: str) -> None:
    """Names only: header values can carry tokens."""
    if kind != "vlc":
        return
    dropped = _safe_header_names(vlc.unsupported_headers(variant.headers))
    if dropped:
        progress.warn(_PROG["vlc_headers_dropped"].format(names=", ".join(dropped)))


def report_playback(result: PlayResult, options: CliOptions, title: str) -> None:
    kind = options.player_kind
    if not options.no_detach:
        progress.success(_PROG["playing"].format(kind=kind, title=title))
    elif result.rc != 0:
        progress.error(_PROG["playing_failed"].format(kind=kind, title=title, rc=result.rc))
    elif result.elapsed < _FAST_EXIT_THRESHOLD_SEC:
        progress.warn(_PROG["playing_unconfirmed"].format(kind=kind, title=title, secs=result.elapsed))
    else:
        progress.success(_PROG["playing"].format(kind=kind, title=title))

    mpv_log: str | None = None
    if writes_mpv_log(kind, options.mpv_log):
        mpv_log = str(mpv.log_file())
        progress.info(_PROG["mpv_log_hint"].format(path=mpv_log))

    diagnostics.playback_result(
        kind=kind,
        rc=result.rc,
        elapsed=result.elapsed,
        confirmed=playback_confirmed(result, options.no_detach),
        mpv_log=mpv_log,
    )


def _safe_header_names(names: Iterable[str]) -> list[str]:
    return [name for name in names if _HEADER_NAME_RE.fullmatch(name)]


def _ext(variant: StreamVariant) -> str:
    ext = variant.container or _MANIFEST_EXT.get(variant.protocol, "")
    return ext if _EXT_RE.fullmatch(ext) else _UNKNOWN_EXT


def print_debug(stream: Stream, chosen: StreamVariant, embed: EmbedURL) -> None:
    """Hosts and header names only: URLs and header values can carry tokens."""
    from rich.table import Table
    from rich.text import Text

    def field(label: str, value: str) -> Text:
        return Text.assemble((label, "bold"), " ", value)

    con = progress._get()
    con.print(Text.assemble("\n", field("Embed host:", display_host(embed.url))))
    con.print(field("Stream host:", display_host(chosen.url)))
    if chosen.label:
        con.print(field("Quality:", chosen.label))
    con.print(field("Protocol:", chosen.protocol.value))
    con.print(field("Ext:", _ext(chosen)))

    names = _safe_header_names(chosen.headers)
    if names:
        t = Table("Header", title="HTTP headers (names only)")
        for name in names:
            t.add_row(Text(name))
        con.print(t)

    labelled = [v for v in stream.variants if v.label]
    if labelled:
        t = Table("", "Quality", "Host", title="Available qualities (* = selected)")
        for variant in sorted(labelled, key=lambda v: v.label):
            t.add_row("*" if variant is chosen else "", Text(variant.label), Text(display_host(variant.url)))
        con.print(t)

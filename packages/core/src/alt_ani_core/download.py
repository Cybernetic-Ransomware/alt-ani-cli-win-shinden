import gc
import os
import re
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from alt_ani_core.cancel import NEVER, CancelToken
from alt_ani_core.config import USER_AGENT, YTDLP_SOCKET_TIMEOUT_SEC
from alt_ani_core.errors import FAILED, DownloadFailedError, DownloadTargetError, EngineInterrupt, classify_os_error
from alt_ani_core.events import (
    NULL_SINK,
    DownloadLog,
    DownloadSaved,
    DownloadStarted,
    EventSink,
    LegacyPartMoved,
)
from alt_ani_core.messages import text
from alt_ani_core.models import EpisodeRow, SeriesRef, StreamProtocol, StreamVariant
from alt_ani_core.redaction import REDACTED, safe_label

_LEGACY_PART_SUFFIX = ".legacy-ffmpeg"
_STAGING_INFIX = ".redownload"
# closed set: any other ending may come from the title
_KNOWN_ENDING_RE = re.compile(
    rf"(?:{re.escape(_STAGING_INFIX)})?(?:\.temp)?\.(?:mp4|mkv|webm|m4v|mov|avi|flv|ts|m2ts|3gp|ogv|wmv|mpg|mpeg|m4a|mp3|aac|ogg|opus)"
    rf"(?:\.ytdl|\.part(?:-Frag[0-9]{{1,6}}(?:\.part)?)?)?(?:{re.escape(_LEGACY_PART_SUFFIX)}(?:\.[0-9]{{1,4}})?)?"
)


class _SilentLogger:
    """Any yt-dlp line may repeat a signed path, a header or a server message."""

    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        pass


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    pending: list[object] = [exc]
    while pending and len(chain) < 16:
        cur = pending.pop(0)
        if not isinstance(cur, BaseException) or any(cur is seen for seen in chain):
            continue
        chain.append(cur)
        exc_info = getattr(cur, "exc_info", None)
        nested = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) > 1 else None
        pending += [nested, getattr(cur, "cause", None), cur.__cause__, cur.__context__]
    return chain


def classify_failure(exc: BaseException) -> tuple[str, int | None]:
    """Reads exception types and numbers only, never yt-dlp's text."""
    from yt_dlp.networking.exceptions import HTTPError, TransportError

    for cur in _cause_chain(exc):
        if isinstance(cur, HTTPError):
            status = getattr(cur, "status", None)
            return "http_error", status if isinstance(status, int) else None
    for cur in _cause_chain(exc):
        if isinstance(cur, OSError) and not isinstance(cur, TimeoutError | ConnectionError):
            code = classify_os_error(cur)
            if code != FAILED:
                return code, None
    if any(isinstance(cur, TimeoutError) for cur in _cause_chain(exc)):
        return "timeout", None
    if any(isinstance(cur, TransportError | ConnectionError) for cur in _cause_chain(exc)):
        return "network_error", None
    return "unknown", None


def report_failure(events: EventSink, category: str, http_status: int | None) -> None:
    """An unrecognised reason gives no event."""
    if category == "http_error" and http_status is not None:
        reason = text("ytdlp.http_error", status=http_status)
    elif category in ("timeout", "network_error"):
        reason = text(f"ytdlp.{category}")
    else:
        return
    events.emit(DownloadLog(redacted_line=f"[error] {reason}"))


def base_options(
    stream: StreamVariant, logger: object, progress_hooks: list, *, socket_timeout: float = YTDLP_SOCKET_TIMEOUT_SEC
) -> dict:
    """yt-dlp options shared by the CLI download and the offline executor's transfer."""
    return {
        "http_headers": {
            **stream.headers,
            "User-Agent": stream.headers.get("User-Agent", USER_AGENT),
        },
        # Match yt-dlp CLI retry counts, but fail instead of silently skipping unavailable HLS fragments.
        "retries": 10,
        "fragment_retries": 10,
        "skip_unavailable_fragments": False,
        "socket_timeout": socket_timeout,
        "quiet": True,
        "noprogress": True,
        "logger": logger,
        "progress_hooks": progress_hooks,
    }


def _file_title(title: str) -> str:
    return "".join(c for c in title if c.isalnum() or c in " _-").strip()


def _file_stem(title: str, ep: EpisodeRow) -> str:
    return f"{title} - ep{ep.number:g}"


def shown_path(path: Path, series: SeriesRef, ep: EpisodeRow) -> str:
    """Display only. Decided on the original title: the file name lacks the ``=`` or ``:`` that marks a credential."""
    if safe_label(series.title) == series.title:
        return str(path)
    stem = _file_stem(_file_title(series.title), ep)
    ending = path.name.removeprefix(stem)
    if not path.name.startswith(stem) or _KNOWN_ENDING_RE.fullmatch(ending) is None:
        return str(path.parent / REDACTED)
    return str(path.parent / f"{_file_stem(REDACTED, ep)}{ending}")


def _output_template(stream: StreamVariant, base: Path) -> str:
    # Generic extraction names extensionless direct URLs "unknown_video"; segmented streams keep yt-dlp's ext (remux).
    ext = stream.container if stream.protocol is StreamProtocol.PROGRESSIVE and stream.container else "%(ext)s"
    return f"{base}.{ext}"


def _quarantine_legacy_hls_part(final_path: Path) -> Path | None:
    """Move aside a .part left by the old external-ffmpeg downloader, which HlsFD would otherwise append to."""
    part = final_path.with_name(f"{final_path.name}.part")
    if not part.is_file() or final_path.with_name(f"{final_path.name}.ytdl").exists():
        return None
    backup = part.with_name(f"{part.name}{_LEGACY_PART_SUFFIX}")
    n = 1
    while backup.exists():
        backup = part.with_name(f"{part.name}{_LEGACY_PART_SUFFIX}.{n}")
        n += 1
    part.rename(backup)
    return backup


def _staging_path(final_path: Path) -> Path:
    return final_path.with_name(f"{final_path.stem}{_STAGING_INFIX}{final_path.suffix}")


def _staging_artifacts(final_path: Path) -> list[Path]:
    prefix = f"{final_path.stem}{_STAGING_INFIX}."
    return [path for path in final_path.parent.iterdir() if path.name.startswith(prefix)]


def _discard_staging(final_path: Path) -> list[Path]:
    """Remove every artifact of a redownload attempt (staged file, .part/.ytdl, fragments, fixup temp); return leftovers."""
    for path in _staging_artifacts(final_path):
        if path.is_file():
            with suppress(OSError):
                path.unlink()
    return _staging_artifacts(final_path)


def _target_error(code: str, path: str) -> DownloadTargetError:
    return DownloadTargetError(text(code, path=path)).coded(code, path=path)


def _failed() -> DownloadFailedError:
    return DownloadFailedError(text("download.failed")).coded("download.failed")


def _redirect_to_staging(ydl, info: dict, final_path: Path, shown: Callable[[Path], str]) -> Path:
    """Point yt-dlp at a sibling staging file so the existing final stays intact until the new copy is complete."""
    # A staging partial may come from another source or a crashed run; resuming or promoting it could splice stale data.
    if leftovers := _discard_staging(final_path):
        raise _target_error("download.staging_locked", shown(leftovers[0]))
    staging = _staging_path(final_path)
    ydl.params["outtmpl"]["default"] = str(staging).replace("%", "%%")
    if Path(ydl.prepare_filename(info)) != staging:
        raise _target_error("download.staging_mismatch", shown(final_path))
    return staging


def _promote_staging(staging: Path, final_path: Path, shown: Callable[[Path], str]) -> None:
    try:
        os.replace(staging, final_path)
        return
    except OSError:
        pass
    # raised outside except: __context__ would hold the real paths
    _discard_staging(final_path)
    raise _target_error("download.replace_failed", shown(final_path))


def run(
    stream: StreamVariant,
    ep: EpisodeRow,
    series: SeriesRef,
    dest_dir: Path,
    *,
    confirm_overwrite: Callable[[Path], bool] | None = None,
    events: EventSink = NULL_SINK,
    cancel: CancelToken = NEVER,
) -> bool:
    """Returns False when the final was kept; the post-yt-dlp cancel check is the commit point for replacing it."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    dest_dir.mkdir(parents=True, exist_ok=True)
    ep_label = f"{ep.number:g}"

    def shown(path: Path) -> str:
        return shown_path(path, series, ep)

    def _stop_when_cancelled(_status: dict) -> None:
        cancel.raise_if_cancelled()

    opts = base_options(stream, _SilentLogger(), [_stop_when_cancelled])
    opts["outtmpl"] = _output_template(stream, dest_dir / _file_stem(_file_title(series.title), ep))

    label = safe_label(series.title)
    shown_title = _file_title(series.title) if label == series.title else label
    events.emit(DownloadStarted(title=shown_title, episode_label=ep_label, directory=str(dest_dir)))
    failure: tuple[str, int | None] | None = None
    interrupted = False
    staging: Path | None = None
    final_path: Path | None = None
    try:
        with YoutubeDL(opts) as ydl:
            cancel.raise_if_cancelled()
            info = ydl.extract_info(stream.url, download=False)
            final_path = Path(ydl.prepare_filename(info))
            if confirm_overwrite is not None and final_path.exists():
                if not confirm_overwrite(final_path):
                    return False
                staging = _redirect_to_staging(ydl, info, final_path, shown)
            target = staging or final_path
            if str(info.get("protocol", "")).startswith("m3u8") and (backup := _quarantine_legacy_hls_part(target)):
                events.emit(LegacyPartMoved(path=shown(backup)))
            cancel.raise_if_cancelled()
            ydl.process_ie_result(info, download=True)
            cancel.raise_if_cancelled()
    except DownloadError as exc:
        failure = classify_failure(exc)
    except (EngineInterrupt, KeyboardInterrupt) as exc:
        interrupted = True
        # may have been raised while yt-dlp handled its own error, whose text holds the URL
        exc.__cause__ = exc.__context__ = None
        raise
    finally:
        if interrupted and staging is not None and final_path is not None:
            # same handle caveat as below; an interrupted redownload must not leave a stale staging copy to be promoted
            gc.collect()
            _discard_staging(final_path)

    if failure is not None or final_path is None:
        # Outside except on purpose: yt-dlp's leaked .part handle sits in a traceback cycle (WinError 32 on reuse).
        gc.collect()
        if staging is not None and final_path is not None:
            _discard_staging(final_path)
        cancel.raise_if_cancelled()
        if failure is not None:
            report_failure(events, *failure)
        raise _failed()

    if staging is not None:
        if not staging.is_file():
            _discard_staging(final_path)
            raise _failed()
        _promote_staging(staging, final_path, shown)

    if final_path.exists():
        events.emit(DownloadSaved(path=shown(final_path)))
    return True

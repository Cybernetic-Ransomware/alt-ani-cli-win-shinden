import logging
import re
import socket
import subprocess
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from curl_cffi.const import CurlInfo, CurlOpt
from curl_cffi.curl import Curl

from alt_ani_cli import paths
from alt_ani_cli.paths import CliPaths
from alt_ani_cli.player import mpv, runner, vlc
from alt_ani_core import diagnostics
from alt_ani_core.config import EngineConfig
from alt_ani_core.services.engine import Engine
from alt_ani_core.testing import FakeTransport, InMemoryHistory, RecordingSink


@pytest.fixture(autouse=True)
def cli_paths(tmp_path, monkeypatch) -> CliPaths:
    """Every test gets its own state, cache and download directories; the real user profile is never touched."""
    isolated = CliPaths(state_dir=tmp_path / "state", cache_dir=tmp_path / "cache", downloads_dir=tmp_path / "videos")
    monkeypatch.setattr(paths, "load_paths", lambda: isolated)
    return isolated


@pytest.fixture(autouse=True)
def _close_diagnostics_log():
    yield
    for handler in [h for h in diagnostics._logger.handlers if not isinstance(h, logging.NullHandler)]:
        diagnostics._logger.removeHandler(handler)
        handler.close()


LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


@pytest.fixture(scope="session")
def _sinkhole_port() -> Iterator[int]:
    """A local listener that drops every connection: the proxy libcurl gets for any host that is not loopback."""
    listener = socket.create_server(("127.0.0.1", 0))

    def drop() -> None:
        with suppress(OSError):
            while True:
                conn, _ = listener.accept()
                conn.close()

    threading.Thread(target=drop, daemon=True).start()
    yield listener.getsockname()[1]
    listener.close()


def _loopback_curl(real_perform, sinkhole_port: int):
    """libcurl bypasses Python sockets and follows redirects itself; only loopback hosts skip the dead proxy."""

    def perform(curl, *args, **kwargs):
        curl.setopt(CurlOpt.PROXY, f"http://127.0.0.1:{sinkhole_port}")
        curl.setopt(CurlOpt.NOPROXY, ",".join(LOOPBACK_HOSTS))
        try:
            return real_perform(curl, *args, **kwargs)
        finally:
            url = curl.getinfo(CurlInfo.EFFECTIVE_URL)
            host = urlsplit(url.decode() if isinstance(url, bytes) else str(url)).hostname
            if host not in LOOPBACK_HOSTS:
                raise AssertionError("non-loopback network attempted in a loopback test")

    return perform


@pytest.fixture(autouse=True)
def _no_outbound_network(request, monkeypatch):
    """Fail fast if a missing fake would let a unit test reach libcurl or a raw socket."""
    if request.node.get_closest_marker("integration"):
        return

    def _blocked(*args, **kwargs):
        raise AssertionError("outbound network attempted in a unit test")

    if request.node.get_closest_marker("loopback"):
        real_connect = socket.socket.connect

        def _loopback_only(sock, address):
            host = address[0] if isinstance(address, tuple) else address
            if host not in LOOPBACK_HOSTS:
                raise AssertionError("non-loopback network attempted in a loopback test")
            return real_connect(sock, address)

        monkeypatch.setattr(socket.socket, "connect", _loopback_only)
        monkeypatch.setattr(Curl, "perform", _loopback_curl(Curl.perform, request.getfixturevalue("_sinkhole_port")))
        return
    monkeypatch.setattr(Curl, "perform", _blocked)
    monkeypatch.setattr(socket.socket, "connect", _blocked)


class PlayerProcesses:
    def __init__(self) -> None:
        self.rc = 0
        self.seconds = 5.0
        self.now = 0.0
        self.on_start: Callable[[], None] = lambda: None
        self.run = MagicMock(side_effect=self._run)
        self.popen = MagicMock(side_effect=lambda *_args, **_kwargs: self.on_start())

    def _run(self, _cmd) -> SimpleNamespace:
        self.on_start()
        self.now += self.seconds
        return SimpleNamespace(returncode=self.rc)

    @property
    def commands(self) -> list[list[str]]:
        return [call.args[0] for call in (*self.run.call_args_list, *self.popen.call_args_list)]


@pytest.fixture
def player_processes(monkeypatch) -> PlayerProcesses:
    """Patches names inside the runner module, so other subprocess and clock users stay real."""
    processes = PlayerProcesses()
    fake = MagicMock(spec=subprocess, run=processes.run, Popen=processes.popen, DEVNULL=subprocess.DEVNULL)
    monkeypatch.setattr(runner, "subprocess", fake)
    monkeypatch.setattr(runner, "time", SimpleNamespace(monotonic=lambda: processes.now))
    monkeypatch.setattr(mpv, "_find", lambda **_kwargs: "mpv")
    monkeypatch.setattr(vlc, "_find", lambda: "vlc")
    return processes


@pytest.fixture
def no_mpv_log_access(monkeypatch) -> None:
    def _unexpected():
        raise AssertionError("the mpv log path was looked up while logging is off")

    monkeypatch.setattr(mpv, "log_file", _unexpected)


# whole markers only: a bare "c5b" also occurs in checkout paths and session ids
_LEAK_MARKERS = (
    "EmbedPathC5b",
    "EmbedNamedC5b",
    "EmbedBareC5b",
    "EmbedFragC5b",
    "EMBED_SECRET",
    "final-c5.example",
    "UserC5b",
    "PassC5b",
    "PathC5b",
    "LastC5b",
    "NamedC5b",
    "BareC5b",
    "FragC5b",
    "CookieFileC5b",
    "CookieC5b",
    "AuthC5b",
    "BodyC5b",
    "ReasonC5b",
    "IdC5b",
    "FreeC5b",
)
_LEAK_RE = re.compile("|".join(map(re.escape, _LEAK_MARKERS)), re.IGNORECASE)


@pytest.fixture
def leaked_markers() -> Callable[..., list[str]]:
    """Finds _LEAK_MARKERS, ``extra`` ones and yt-dlp exceptions, also in a suppressed ``__context__``."""

    def _find(*shown: object, extra: tuple[str, ...] = ()) -> list[str]:
        own = re.compile("|".join(map(re.escape, extra)), re.IGNORECASE) if extra else None
        pending, seen, texts, foreign = list(shown), [], [], set()
        while pending:
            current = pending.pop()
            if not isinstance(current, BaseException):
                texts.append(str(current))
                continue
            if any(current is exc for exc in seen):
                continue
            seen.append(current)
            if type(current).__module__.startswith("yt_dlp"):
                foreign.add(type(current).__name__)
            texts += [str(current), repr(current), repr(current.args), repr(vars(current))]
            texts += traceback.format_exception(current)
            pending += [exc for exc in (current.__cause__, current.__context__) if exc is not None]
        text = "\n".join(texts)
        matches = _LEAK_RE.findall(text) + (own.findall(text) if own is not None else [])
        return sorted({match.lower() for match in matches} | foreign)

    return _find


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest.fixture
def make_engine(tmp_path, transport, sink):
    """Engine on the fake transport with in-memory history; antibot wait is 0 unless a test asks otherwise."""
    engines: list[Engine] = []

    def _make(*, transport=transport, history=None, events=sink, clock=None, **config) -> Engine:
        config.setdefault("antibot_delay_sec", 0.0)
        kwargs = {"clock": clock} if clock is not None else {}
        engine = Engine(
            EngineConfig(cache_dir=tmp_path / "cache", **config),
            transport=transport,
            history=history if history is not None else InMemoryHistory(),
            events=events,
            **kwargs,
        )
        engines.append(engine)
        return engine

    yield _make
    for engine in engines:
        engine.close()

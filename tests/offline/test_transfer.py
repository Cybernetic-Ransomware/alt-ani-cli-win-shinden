import gc
import io
import json
import threading
import time
from pathlib import Path

import pytest

from alt_ani_core import transfer as transfer_module
from alt_ani_core.cancel import CancelToken
from alt_ani_core.errors import OperationCancelled
from alt_ani_core.events import DownloadLog
from alt_ani_core.models import StreamProtocol, StreamVariant
from alt_ani_core.rules.resume import KIND_HLS, KIND_HTTP, checkpoint_of, with_checkpoint
from alt_ani_core.state import ResourceValidator
from alt_ani_core.testing import RecordingSink
from alt_ani_core.transfer import (
    CheckpointPolicy,
    ResumeRefused,
    TransferCallbacks,
    TransferFailed,
    fsync_path,
    parse_media_playlist,
    transfer,
)

from .servers import (
    MARKED_HEADERS,
    MARKED_PATH,
    MARKED_TAIL,
    REDIRECT_PATH,
    SECRET,
    Resource,
    ServerState,
    hls,
    marked_variant,
    random_body,
    replace_segment,
    serve,
)

pytestmark = pytest.mark.loopback

NEVER_PERIODIC = CheckpointPolicy(interval_sec=1e9, every_bytes=1 << 40)


class Recorder:
    """Collects callbacks the way the executor persists them: the validator, then checkpoints into it."""

    def __init__(self, stop_at: int | None = None, cancel: CancelToken | None = None) -> None:
        self.validator: ResourceValidator | None = None
        self.events: list[str] = []
        self.cancel = cancel or CancelToken()
        self.stop_at = stop_at

    def on_validator(self, validator: ResourceValidator) -> None:
        self.events.append("validator")
        self.validator = validator

    def on_progress(self, done: int, _total: int | None) -> None:
        if "progress" not in self.events:
            self.events.append("progress")
        if self.stop_at is not None and done >= self.stop_at:
            self.cancel.cancel()

    def on_checkpoint(self, length: int, fragments: int) -> None:
        assert self.validator is not None
        self.events.append("checkpoint")
        self.validator = with_checkpoint(self.validator, length, fragments)

    def callbacks(self) -> TransferCallbacks:
        return TransferCallbacks(validator=self.on_validator, progress=self.on_progress, checkpoint=self.on_checkpoint)


def _progressive(url: str) -> StreamVariant:
    return StreamVariant(url=f"{url}/v.mp4?token={SECRET}", protocol=StreamProtocol.PROGRESSIVE, container="mp4")


def _hls_variant(url: str) -> StreamVariant:
    return StreamVariant(url=f"{url}/v.m3u8", protocol=StreamProtocol.HLS)


def _run(variant, work: Path, recorder: Recorder, resume=None, sink: RecordingSink | None = None, **kwargs):
    sink = sink or RecordingSink()
    try:
        return transfer(
            variant,
            work,
            resume=resume,
            callbacks=recorder.callbacks(),
            policy=kwargs.pop("policy", NEVER_PERIODIC),
            cancel=recorder.cancel,
            socket_timeout=kwargs.pop("socket_timeout", 5),
            events=sink,
            **kwargs,
        )
    except TransferFailed as exc:
        # the category alone hides yt-dlp's own error; its log lines are the diagnosis
        exc.add_note("\n".join(e.redacted_line for e in sink.of(DownloadLog)))
        raise


def _open_files_in(work: Path) -> list[str]:
    return [
        str(o.name)
        for o in gc.get_objects()
        if isinstance(o, io.IOBase) and not o.closed and str(getattr(o, "name", "")).startswith(str(work))
    ]


def _stopped_partial(variant, work: Path, stop_at: int) -> ResourceValidator:
    recorder = Recorder(stop_at=stop_at)
    with pytest.raises(OperationCancelled):
        _run(variant, work, recorder)
    assert recorder.validator is not None
    return recorder.validator


@pytest.fixture
def work(tmp_path):
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.mark.unit
class TestProgressiveTransfer:
    def test_fresh_transfer_records_the_validator_before_any_byte(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(300_000), f'"e-{SECRET}"')})
        recorder = Recorder()
        with serve(state) as url:
            result = _run(_progressive(url), work, recorder)
        assert result.media.read_bytes() == state.resources["/v.mp4"].body
        assert recorder.events[0] == "validator"
        fields = dict(recorder.validator.fields)
        assert recorder.validator.kind == KIND_HTTP and fields["total"] == 300_000 and len(fields["etag"]) == 64
        assert SECRET not in json.dumps(fields)

    def test_stop_records_a_durable_checkpoint_within_the_partial(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(2_000_000), '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
        length, _ = checkpoint_of(validator)
        assert 0 < length <= (work / "media.mp4.part").stat().st_size

    def test_same_entity_resumes_with_if_range_and_matches_the_whole_file(self, work):
        body = random_body(2_000_000)
        state = ServerState(resources={"/v.mp4": Resource(body, '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            state.log.clear()
            result = _run(_progressive(url), work, Recorder(), resume=validator)
        assert result.media.read_bytes() == body
        ranged = [entry for entry in state.log if entry[0] == "GET" and entry[2]]
        assert ranged and all(entry[3] == '"e1"' for entry in ranged)

    @pytest.mark.parametrize("change", ["entity", "ignore_range", "between_head_and_get"])
    def test_changed_or_unrangeable_resource_is_refused_and_the_partial_kept(self, work, change):
        body = random_body(2_000_000)
        state = ServerState(resources={"/v.mp4": Resource(body, '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            length, _ = checkpoint_of(validator)
            if change == "entity":
                state.resources["/v.mp4"] = Resource(random_body(2_000_000), '"e2"')
            elif change == "ignore_range":
                state.ignore_range = True
            else:
                replacement = Resource(random_body(2_000_000), '"e2"')
                probed = threading.Event()

                def swap_after_head(method, _path):
                    # runs before the reply is chosen, so swapping on HEAD would change its answer too
                    if method == "HEAD":
                        probed.set()
                    elif probed.is_set():
                        state.resources["/v.mp4"] = replacement

                state.on_request = swap_after_head
            with pytest.raises(ResumeRefused):
                _run(_progressive(url), work, Recorder(), resume=validator)
        part = work / "media.mp4.part"
        assert part.read_bytes()[:length] == body[:length]
        assert part.stat().st_size >= length

    def test_a_checkpoint_ending_in_ctrl_z_resumes_to_the_whole_file(self, work):
        # every byte is 0x1A, so whichever length the stop lands on, the partial ends in the byte text mode drops
        body = b"" * 2_000_000
        state = ServerState(resources={"/v.mp4": Resource(body, '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            length, _ = checkpoint_of(validator)
            assert (work / "media.mp4.part").stat().st_size >= length
            result = _run(_progressive(url), work, Recorder(), resume=validator)
        assert result.media.read_bytes() == body

    def test_an_output_shorter_than_the_known_total_is_not_a_result(self, work, monkeypatch):
        body = random_body(2_000_000)
        state = ServerState(resources={"/v.mp4": Resource(body, '"e1"')})
        real_fsync = transfer_module.fsync_path

        def truncating_fsync(path):
            real_fsync(path)
            if path.stat().st_size == len(body):
                with path.open("r+b") as fh:
                    fh.truncate(len(body) - 1)

        monkeypatch.setattr(transfer_module, "fsync_path", truncating_fsync)
        policy = CheckpointPolicy(interval_sec=1e9, every_bytes=1)
        with serve(state) as url, pytest.raises(TransferFailed) as exc:
            _run(_progressive(url), work, Recorder(), policy=policy)
        assert exc.value.category == "size_mismatch"

    @pytest.mark.parametrize(("failure", "category"), [(503, "http_error"), ("drop", "network_error")])
    def test_a_failed_probe_is_a_transient_failure_that_keeps_the_partial(self, work, failure, category):
        body = random_body(2_000_000)
        state = ServerState(resources={"/v.mp4": Resource(body, '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            partial = (work / "media.mp4.part").read_bytes()
            state.head_failure = failure
            with pytest.raises(TransferFailed) as exc:
                _run(_progressive(url), work, Recorder(), resume=validator)
            assert exc.value.category == category
            assert (work / "media.mp4.part").read_bytes() == partial
            state.head_failure = None
            result = _run(_progressive(url), work, Recorder(), resume=validator)
        assert result.media.read_bytes() == body

    def test_a_server_without_head_is_refused_as_unverifiable(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(2_000_000), '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            state.head_allowed = False
            with pytest.raises(ResumeRefused) as exc:
                _run(_progressive(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "resource_changed"

    @pytest.mark.parametrize("etag", [None, 'W/"weak"'])
    def test_without_a_strong_etag_nothing_is_resumed(self, work, etag):
        state = ServerState(resources={"/v.mp4": Resource(random_body(2_000_000), etag)})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            assert "etag" not in dict(validator.fields)
            with pytest.raises(ResumeRefused) as exc:
                _run(_progressive(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "no_validator"

    def test_partial_shorter_than_its_checkpoint_is_refused(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(2_000_000), '"e1"')})
        with serve(state) as url:
            validator = _stopped_partial(_progressive(url), work, 200_000)
            (work / "media.mp4.part").write_bytes(b"short")
            with pytest.raises(ResumeRefused) as exc:
                _run(_progressive(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "partial_shorter_than_checkpoint"

    def test_stalled_read_ends_within_the_socket_timeout_after_a_stop(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(2_000_000), '"e1"')}, stall_after=50_000)
        token = CancelToken()
        recorder = Recorder(cancel=token)
        with serve(state) as url:
            threading.Timer(0.5, token.cancel).start()
            started = time.monotonic()
            with pytest.raises(OperationCancelled):
                _run(_progressive(url), work, recorder, socket_timeout=2)
            elapsed = time.monotonic() - started
        assert elapsed < 2 + 0.5 + 3

    def test_periodic_checkpoints_follow_the_policy(self, work):
        state = ServerState(resources={"/v.mp4": Resource(random_body(3_000_000), '"e1"')})
        ticks = iter(range(10_000_000))
        policy = CheckpointPolicy(interval_sec=1e9, every_bytes=1_000_000, clock=lambda: next(ticks))
        recorder = Recorder()
        with serve(state) as url:
            _run(_progressive(url), work, recorder, policy=policy)
        assert 1 <= recorder.events.count("checkpoint") <= 3


@pytest.mark.unit
class TestHlsTransfer:
    def test_fresh_transfer_keeps_a_manifest_of_segment_etags(self, work):
        state = ServerState()
        whole = hls(state)
        recorder = Recorder()
        with serve(state) as url:
            result = _run(_hls_variant(url), work, recorder)
        assert result.media.read_bytes() == whole
        fields = dict(recorder.validator.fields)
        assert recorder.validator.kind == KIND_HLS and fields["segments"] == 6 and len(fields["manifest"]) == 64
        assert SECRET not in (work / "validators.json").read_text()

    def test_a_stop_leaves_no_file_of_the_work_dir_open(self, work):
        state = ServerState()
        hls(state)
        recorder = Recorder(stop_at=3 * 18800)
        with serve(state) as url, pytest.raises(OperationCancelled) as stopped:
            _run(_hls_variant(url), work, recorder)
        # the traceback is still referenced here, as it is while a caller handles the stop
        assert stopped.value.__traceback__ is not None
        assert _open_files_in(work) == []

    @pytest.mark.parametrize("ytdl", ["kept", "missing", "lagging", "ahead"])
    def test_resume_rebuilds_ytdl_state_from_the_checkpoint(self, work, ytdl):
        state = ServerState()
        whole = hls(state)
        with serve(state) as url:
            validator = _stopped_partial(_hls_variant(url), work, 3 * 18800)
            length, fragments = checkpoint_of(validator)
            assert fragments >= 1 and length == fragments * 18800
            ytdl_file = work / "media.mp4.ytdl"
            if ytdl == "missing":
                ytdl_file.unlink()
            elif ytdl == "lagging":
                ytdl_file.write_text(json.dumps({"downloader": {"current_fragment": {"index": 0}}}))
            elif ytdl == "ahead":
                part = work / "media.mp4.part"
                part.write_bytes(part.read_bytes() + b"duplicate-fragment")
                ytdl_file.write_text(json.dumps({"downloader": {"current_fragment": {"index": fragments + 1}}}))
            result = _run(_hls_variant(url), work, Recorder(), resume=validator)
        assert result.media.read_bytes() == whole

    @pytest.mark.parametrize("index", [0, 5])
    def test_replaced_segment_with_the_same_playlist_is_refused(self, work, index):
        state = ServerState()
        whole = hls(state)
        with serve(state) as url:
            validator = _stopped_partial(_hls_variant(url), work, 3 * 18800)
            length, _ = checkpoint_of(validator)
            replace_segment(state, index)
            with pytest.raises(ResumeRefused) as exc:
                _run(_hls_variant(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "segment_changed"
        part = (work / "media.mp4.part").read_bytes()
        # only verified segments were appended: the partial is a prefix of the original, up to the changed segment
        assert length <= len(part) <= index * 18800 or index == 0
        assert part == whole[: len(part)]

    @pytest.mark.parametrize(("failure", "category"), [(503, "http_error"), ("drop", "network_error")])
    def test_a_failed_segment_probe_is_a_transient_failure_not_a_refusal(self, work, failure, category):
        state = ServerState()
        whole = hls(state)
        with serve(state) as url:
            validator = _stopped_partial(_hls_variant(url), work, 3 * 18800)
            partial = (work / "media.mp4.part").read_bytes()
            state.head_failure = failure
            with pytest.raises(TransferFailed) as exc:
                _run(_hls_variant(url), work, Recorder(), resume=validator)
            assert exc.value.category == category
            assert (work / "media.mp4.part").read_bytes() == partial
            state.head_failure = None
            result = _run(_hls_variant(url), work, Recorder(), resume=validator)
        assert result.media.read_bytes() == whole

    def test_without_segment_etags_nothing_is_resumed(self, work):
        state = ServerState()
        hls(state, etags=False)
        with serve(state) as url:
            validator = _stopped_partial(_hls_variant(url), work, 3 * 18800)
            assert dict(validator.fields)["manifest"] == ""
            with pytest.raises(ResumeRefused) as exc:
                _run(_hls_variant(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "no_validator"

    def test_tampered_manifest_is_refused(self, work):
        state = ServerState()
        hls(state)
        with serve(state) as url:
            validator = _stopped_partial(_hls_variant(url), work, 3 * 18800)
            (work / "validators.json").write_text('{"etags": []}')
            with pytest.raises(ResumeRefused) as exc:
                _run(_hls_variant(url), work, Recorder(), resume=validator)
        assert exc.value.reason == "manifest_unavailable"


_MANUAL_LINES = [
    ("debug", "[generic] LastC5b: Downloading webpage"),
    ("info", "[download] Destination: LastC5b"),
    ("warning", "Retrying https://cdn.example/PathC5b?sig=NamedC5b&BareC5b#FragC5b"),
    ("error", "Authorization: Bearer AuthC5b"),
]


def _logger_given_to_ytdlp(work: Path, sink: RecordingSink, cancel: CancelToken, monkeypatch):
    seen = []

    def capture(opts, _guard):
        seen.append(opts["logger"])
        raise ResumeRefused("captured")

    monkeypatch.setattr(transfer_module, "_bound_ydl", capture)
    with pytest.raises(ResumeRefused):
        transfer(_hls_variant("http://127.0.0.1:9"), work, events=sink, cancel=cancel)
    return seen[0]


@pytest.mark.unit
class TestLoggerKeepsYtdlpTextInside:
    @pytest.mark.parametrize(("method", "line"), _MANUAL_LINES)
    def test_no_line_becomes_an_event(self, work, monkeypatch, leaked_markers, method, line):
        sink = RecordingSink()
        assert leaked_markers(line) != []
        getattr(_logger_given_to_ytdlp(work, sink, CancelToken(), monkeypatch), method)(line)
        assert sink.events == []

    @pytest.mark.parametrize(("method", "line"), [entry for entry in _MANUAL_LINES if entry[0] != "info"])
    def test_a_dropped_line_is_still_a_stop_checkpoint(self, work, monkeypatch, method, line):
        token = CancelToken()
        logger = _logger_given_to_ytdlp(work, RecordingSink(), token, monkeypatch)
        token.cancel()
        with pytest.raises(OperationCancelled):
            getattr(logger, method)(line)


@pytest.mark.unit
class TestRealYtdlpLeaksNothing:
    """Runs the installed yt-dlp; only the server is ours."""

    def _server(self, **kwargs) -> ServerState:
        resource = Resource(random_body(300_000), '"e1"')
        return ServerState(resources={MARKED_PATH: resource, REDIRECT_PATH: resource}, **kwargs)

    @pytest.mark.parametrize("redirected", [False, True])
    def test_success(self, work, capfd, leaked_markers, redirected):
        state = self._server(redirects={MARKED_PATH: f"{REDIRECT_PATH}?sig=NamedC5b"} if redirected else {})
        sink, recorder = RecordingSink(), Recorder()
        with serve(state) as url:
            result = _run(marked_variant(url), work, recorder, sink=sink)
        assert result.media.read_bytes() == state.resources[MARKED_PATH].body
        assert recorder.events[:2] == ["validator", "progress"]
        method, target, headers = state.requests[0]
        assert (method, target) == ("GET", MARKED_TAIL)
        assert MARKED_HEADERS.items() <= headers.items()
        assert (REDIRECT_PATH in [path for _, path, *_ in state.log]) is redirected
        assert leaked_markers(*sink.events, *capfd.readouterr(), recorder.validator, result) == []

    @pytest.mark.parametrize("failure", [503, "drop"])
    def test_retry_that_succeeds(self, work, leaked_markers, failure):
        state = self._server(get_failures={2: failure})
        sink, recorder = RecordingSink(), Recorder()
        with serve(state) as url:
            result = _run(marked_variant(url), work, recorder, sink=sink)
        assert state.gets == 3
        assert result.media.read_bytes() == state.resources[MARKED_PATH].body
        assert "progress" in recorder.events
        assert leaked_markers(*sink.events) == []

    def test_hls_fragment_retry(self, work):
        state = ServerState()
        whole = hls(state)
        failed: list[str] = []

        def fail_first_segment(method, path):
            if method == "GET" and path == "/seg0.ts" and not failed:
                failed.append(path)
                state.forbidden_query = f"seg0.ts?tok={SECRET}"
            else:
                state.forbidden_query = None

        state.on_request = fail_first_segment
        sink = RecordingSink()
        with serve(state) as url:
            result = _run(_hls_variant(url), work, Recorder(), sink=sink)
        segments = [path for method, path, *_ in state.log if method == "GET" and path.endswith(".ts")]
        assert segments[:2] == ["/seg0.ts", "/seg0.ts"] and len(segments) == 7
        assert result.media.read_bytes() == whole
        assert SECRET not in repr(sink.events)
        assert sink.of(DownloadLog) == []

    @pytest.mark.parametrize("failing_get", [1, 2], ids=["probe", "media"])
    def test_final_http_error(self, work, capfd, leaked_markers, failing_get):
        state = self._server(get_failures={failing_get: 403})
        sink = RecordingSink()
        with serve(state) as url, pytest.raises(TransferFailed) as info:
            _run(marked_variant(url), work, Recorder(), sink=sink)
        assert (info.value.category, info.value.http_status) == ("http_error", 403)
        assert leaked_markers(info.value, *sink.events, *capfd.readouterr()) == []
        assert info.value.__cause__ is None and info.value.__context__ is None
        assert sink.of(DownloadLog) == [DownloadLog(redacted_line="[error] HTTP 403")]

    @pytest.mark.parametrize("failure", [503, "drop", "stall"])
    def test_stop_during_a_retry_does_not_wait_for_progress(self, work, leaked_markers, failure):
        state = self._server(get_failures=dict.fromkeys(range(2, 20), failure))
        recorder, sink = Recorder(), RecordingSink()
        state.on_request = lambda *_: recorder.cancel.cancel() if state.gets == 2 else None
        with serve(state) as url, pytest.raises(OperationCancelled) as info:
            _run(marked_variant(url), work, recorder, sink=sink, socket_timeout=0.5)
        assert state.gets == 2
        assert "progress" not in recorder.events
        assert leaked_markers(info.value, *sink.events) == []

    def test_stop_while_ytdlp_reports_an_error_keeps_its_exception_inside(self, work, leaked_markers):
        state = self._server(get_failures={1: 403})
        recorder, sink = Recorder(), RecordingSink()
        state.on_request = lambda *_: recorder.cancel.cancel()
        with serve(state) as url, pytest.raises(OperationCancelled) as info:
            _run(marked_variant(url), work, recorder, sink=sink)
        assert leaked_markers(info.value) == []
        assert sink.events == []


@pytest.mark.unit
class TestFsyncPath:
    def test_a_trailing_ctrl_z_is_kept(self, tmp_path):
        path = tmp_path / "media.part"
        path.write_bytes(b"payload")
        fsync_path(path)
        assert path.read_bytes() == b"payload"


@pytest.mark.unit
class TestMediaPlaylist:
    def test_structure_ignores_uri_tokens(self):
        a = parse_media_playlist("#EXTM3U\n#EXTINF:4.0,\nseg0.ts?tok=a\n", "http://h/x/v.m3u8")
        b = parse_media_playlist("#EXTM3U\n#EXTINF:4.0,\nseg0.ts?tok=b\n", "http://h/x/v.m3u8")
        assert a.structure == b.structure and a.segments == ("http://h/x/seg0.ts?tok=a",)

    @pytest.mark.parametrize("line", ['#EXT-X-KEY:METHOD=AES-128,URI="k"', "#EXT-X-BYTERANGE:10@0", '#EXT-X-MAP:URI="i.mp4"'])
    def test_encrypted_or_ranged_playlists_are_not_resumable(self, line):
        playlist = parse_media_playlist(f"#EXTM3U\n{line}\n#EXTINF:4.0,\nseg0.ts\n", "http://h/v.m3u8")
        assert not playlist.resumable

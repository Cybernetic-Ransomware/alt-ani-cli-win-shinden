"""Tests for tools/audit_live.py on small local suites; the real live suite is never run here."""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
from live import support
from live.support import AUDIT_PROPERTY, BACKENDS, catalogue_records, parse_time_record, read_full_pages, series_record

from alt_ani_cli.content import CONTENT
from alt_ani_cli.paths import ENV_FLARESOLVERR_URL
from alt_ani_core.models import EpisodeListing, EpisodeRow, SearchResults, SeriesHit, SeriesRef

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HEADER = "import pytest\npytestmark = pytest.mark.integration\n"
_PASS = "def test_ok(): pass\n"
_SKIP = "@pytest.mark.skip(reason='x')\ndef test_skipped(): pass\n"
_FAIL = "def test_bad(): assert False\n"
_ERROR = "@pytest.fixture\ndef broken(): raise RuntimeError\ndef test_error(broken): pass\n"
_UNMARKED = "def test_plain(): pass\n"
_CANARY = "canary-7f3a"
_FIXTURES = _REPO_ROOT / "tests" / "fixtures" / "shinden"


def _reporting(name: str, *records: object, then: str = "") -> str:
    calls = "".join(f"    request.node.user_properties.append(({AUDIT_PROPERTY!r}, {record!r}))\n" for record in records)
    return f"def {name}(request):\n{calls}    {then or 'pass'}\n"


def _series(total: int | None, reason: str | None = None) -> dict:
    hit = SeriesHit(id="61064", slug=_CANARY, title=_CANARY, url=f"https://shinden.pl/series/61064-{_CANARY}", series_type="TV")
    episode = EpisodeRow(1.0, _CANARY, f"https://shinden.pl/episode/61064-{_CANARY}/view/227851")
    return series_record(
        {
            "search": SearchResults(hits=[hit] * 4, total=total, incomplete_reason=reason),
            "listing": EpisodeListing(SeriesRef(id=hit.id, slug=hit.slug, title=hit.title, url=hit.url), [episode]),
            "players": [_CANARY] * 9,
        }
    )


@pytest.fixture
def audit_process(tmp_path):
    """The script audits the checkout it lives in, so a copy in tmp_path only ever sees the synthetic tests/live."""

    def _run(
        files: dict[str, str], *args: str, url: str | None = "http://127.0.0.1:9", addopts: str | None = None, config: str = ""
    ) -> subprocess.CompletedProcess[str]:
        live = tmp_path / "tests" / "live"
        live.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tools").mkdir(exist_ok=True)
        script = shutil.copy(_REPO_ROOT / "tools" / "audit_live.py", tmp_path / "tools")
        (tmp_path / "pyproject.toml").write_text(
            f"[tool.pytest.ini_options]\nmarkers = ['integration: x']\n{config}\n", encoding="utf-8"
        )
        for name, body in files.items():
            (live / name).write_text(body, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != ENV_FLARESOLVERR_URL and not k.startswith(("PYTEST_", "COV_"))}
        if url is not None:
            env[ENV_FLARESOLVERR_URL] = url
        if addopts is not None:
            env["PYTEST_ADDOPTS"] = addopts
        return subprocess.run(
            [sys.executable, script, *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    return _run


@pytest.fixture
def audit(audit_process):
    def _run(*args, **kwargs) -> tuple[int, str]:
        done = audit_process(*args, **kwargs)
        return done.returncode, done.stdout.strip().splitlines()[-1]

    return _run


def test_support_checks_survive_python_optimisation():
    test = "tests/shinden/test_live_support.py::TestHitById::test_missing_id_fails"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    done = subprocess.run(
        [sys.executable, "-O", "-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider", test],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, done.stdout


class TestAuditLive:
    @pytest.mark.parametrize("url", [None, ""])
    def test_missing_configuration_runs_nothing(self, audit, tmp_path, url):
        marker = tmp_path / "ran"
        code, line = audit({"test_a.py": f"{_HEADER}open({str(marker)!r}, 'w').close()\n{_PASS}"}, url=url)
        assert (code, line) == (10, f"LIVE AUDIT: NOT_EXECUTABLE ({ENV_FLARESOLVERR_URL} is not set)")
        assert not marker.exists()

    @pytest.mark.parametrize(
        ("body", "code", "summary"),
        [
            (_HEADER + _PASS, 0, "PASS passed=1 failed=0 errors=0 skipped=0 deselected=0"),
            (_HEADER + _SKIP, 10, "NOT_EXECUTABLE passed=0 failed=0 errors=0 skipped=1 deselected=0"),
            (_HEADER + _PASS + _SKIP, 11, "PARTIAL passed=1 failed=0 errors=0 skipped=1 deselected=0"),
            (
                _PASS.join(["import pytest\n@pytest.mark.integration\n", _UNMARKED]),
                11,
                "PARTIAL passed=1 failed=0 errors=0 skipped=0 deselected=1",
            ),
            (_UNMARKED, 5, "NOT_EXECUTABLE passed=0 failed=0 errors=0 skipped=0 deselected=1"),
            ("", 5, "NOT_EXECUTABLE passed=0 failed=0 errors=0 skipped=0 deselected=0"),
            (_HEADER + _PASS + _FAIL, 1, "FAIL passed=1 failed=1 errors=0 skipped=0 deselected=0"),
            (_HEADER + _SKIP + _FAIL, 1, "FAIL passed=0 failed=1 errors=0 skipped=1 deselected=0"),
            (_HEADER + _ERROR, 1, "FAIL passed=0 failed=0 errors=1 skipped=0 deselected=0"),
            ("import missing_module_xyz\n", 2, "FAIL passed=0 failed=0 errors=1 skipped=0 deselected=0"),
        ],
        ids=[
            "all_passed",
            "all_skipped",
            "some_skipped",
            "some_deselected",
            "all_deselected",
            "empty",
            "failure",
            "failure_and_skip",
            "setup_error",
            "collection_error",
        ],
    )
    def test_outcome(self, audit, body, code, summary):
        assert audit({"test_a.py": body}) == (code, f"LIVE AUDIT: {summary}")

    def test_module_level_skip_is_partial(self, audit):
        skipped = "import pytest\npytest.skip('x', allow_module_level=True)\n"
        assert audit({"test_a.py": _HEADER + _PASS, "test_b.py": skipped}) == (
            11,
            "LIVE AUDIT: PARTIAL passed=1 failed=0 errors=0 skipped=1 deselected=0",
        )

    @pytest.mark.parametrize(
        ("args", "addopts"),
        [
            (["tests/live/test_a.py"], None),
            (["--collect-only"], None),
            (["--setup-only"], None),
            ([], "--ignore=tests/live/test_b.py"),
            ([], "--lf"),
            ([], "--collect-only"),
        ],
    )
    def test_pytest_settings_are_refused_before_anything_runs(self, audit, tmp_path, args, addopts):
        marker = tmp_path / "ran"
        files = {"test_a.py": f"{_HEADER}open({str(marker)!r}, 'w').close()\n{_PASS}", "test_b.py": _HEADER + _FAIL}
        code, line = audit(files, *args, addopts=addopts)
        assert code == 4
        assert line.startswith("LIVE AUDIT: FAIL (")
        assert ("PYTEST_ADDOPTS" in line) == (addopts is not None)
        assert not marker.exists()

    @pytest.mark.parametrize("config", ["", "addopts = '--ignore=tests/live/test_b.py'"], ids=["plain", "configured_addopts"])
    def test_every_module_runs(self, audit, config):
        files = {"test_a.py": _HEADER + _PASS, "test_b.py": _HEADER + _FAIL}
        assert audit(files, addopts=" ", config=config) == (
            1,
            "LIVE AUDIT: FAIL passed=1 failed=1 errors=0 skipped=0 deselected=0",
        )

    def test_warning_limit_keeps_the_pytest_code(self, audit):
        noisy = f"{_HEADER}import warnings\ndef test_ok(): warnings.warn('x')\n"
        code, line = audit({"test_a.py": noisy}, config="max_warnings = '0'")
        assert (code, line.split()[2]) == (6, "FAIL")

    def test_earlier_success_does_not_count(self, audit):
        assert audit({"test_a.py": _HEADER + _PASS})[0] == 0
        assert audit({"test_a.py": _HEADER + _SKIP})[0] == 10


class TestAuditData:
    def test_pass_shows_every_record_once_before_the_status(self, audit_process, monkeypatch):
        pages = [(_FIXTURES / f"episodes_titles_p{number}.html").read_text(encoding="utf-8") for number in (1, 2)]
        size = max(len(html.encode()) for html in pages)
        monkeypatch.setattr(support, "parse_times_ms", lambda pages, runs: [12.34] * 10)
        times = [parse_time_record(name, pages) for name in BACKENDS]
        noisy = (
            "@pytest.fixture(autouse=True)\n"
            f"def noise(record_property):\n    print({_CANARY!r})\n    record_property('other', {_CANARY!r})\n    yield\n"
            f"    record_property({AUDIT_PROPERTY!r}, {_series(total=1)!r})\n"
        )
        body = (
            _HEADER
            + noisy
            + _reporting("test_series", _series(total=4))
            + _reporting("test_no_counter", _series(total=None, reason="page_limit"))
            + _reporting("test_catalogue", *catalogue_records(read_full_pages(pages)))
            + _reporting("test_times", *times, then=f"print({_CANARY!r})")
        )
        done = audit_process({"test_a.py": body})
        lines = done.stdout.splitlines()
        series_line = "LIVE DATA series series_id=61064 hits=4 total={} pages_fetched=1 complete={} incomplete_reason={} episode_id=227851 sources=9"
        assert lines[-7:] == [
            series_line.format(4, "yes", "none"),
            series_line.format("unknown", "no", "page_limit"),
            "LIVE DATA catalogue_page series_id=12 page=1 rows=100 playable=0 unavailable=100",
            "LIVE DATA catalogue_page series_id=12 page=2 rows=100 playable=0 unavailable=100",
            f"LIVE DATA parse_time backend=selectolax rows=100,100 bytes_max={size} p95_ms=12.3",
            f"LIVE DATA parse_time backend=stdlib rows=100,100 bytes_max={size} p95_ms=12.3",
            "LIVE AUDIT: PASS passed=4 failed=0 errors=0 skipped=0 deselected=0",
        ]
        assert done.returncode == 0
        assert done.stdout.count("LIVE DATA") == 6
        assert _CANARY not in done.stdout + done.stderr

        rerun = audit_process({"test_a.py": _HEADER + _PASS})
        assert (rerun.returncode, "LIVE DATA" in rerun.stdout) == (0, False)

    def test_failure_shows_only_what_passed(self, audit_process):
        failing = _reporting("test_bad", _series(total=1), then="assert False")
        skipping = _reporting("test_skipped", _series(total=2), then="pytest.skip('x')")
        done = audit_process({"test_a.py": _HEADER + _reporting("test_ok", _series(total=0)) + failing + skipping})
        data = [line for line in done.stdout.splitlines() if line.startswith("LIVE DATA")]
        assert len(data) == 1
        assert " total=0 " in data[0]
        assert done.returncode == 1
        assert done.stdout.splitlines()[-1] == "LIVE AUDIT: FAIL passed=1 failed=1 errors=0 skipped=1 deselected=0"

    def test_junit_report_keeps_to_the_default_schema(self, tmp_path):
        """xunit2 allows no properties inside a testcase."""
        suite = tmp_path / "test_a.py"
        suite.write_text(
            f"from live.support import report\ndef test_ok(request): report(request, {_series(total=4)!r})\n", encoding="utf-8"
        )
        env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
        env["PYTHONPATH"] = str(_REPO_ROOT / "tests")
        command = [sys.executable, "-W", "error", "-m", "pytest", "--junitxml=report.xml", suite.name]
        done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert done.returncode == 0, done.stdout
        (case,) = ElementTree.parse(tmp_path / "report.xml").iter("testcase")
        assert [child.tag for child in case] == []


class TestDataLine:
    @pytest.fixture
    def data_line(self):
        spec = importlib.util.spec_from_file_location("audit_live", _REPO_ROOT / "tools" / "audit_live.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.data_line

    @pytest.mark.parametrize("value", [_CANARY, None, [], {}, {"kind": _CANARY}, {"kind": []}, ("series", _CANARY)])
    def test_unknown_record_is_ignored(self, data_line, value):
        assert data_line(value) is None

    def test_extra_fields_are_not_copied(self, data_line):
        record = _series(total=4)
        assert data_line({**record, "title": _CANARY, "online_id": 2045542847}) == data_line(record)

    @pytest.mark.parametrize(
        "field", ["series_id", "hits", "total", "pages_fetched", "complete", "incomplete_reason", "episode_id", "sources"]
    )
    @pytest.mark.parametrize(
        "value",
        [_CANARY, [_CANARY], -1, 1.5, "\u0661", 10**5000],
        ids=["text", "list", "negative", "float", "arabic_digit", "huge"],
    )
    def test_unexpected_series_value_is_neutral(self, data_line, field, value):
        assert f" {field}=unrecognised" in data_line({**_series(total=4), field: value})

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("backend", _CANARY),
            ("backend", []),
            ("rows", _CANARY),
            ("rows", [1, _CANARY]),
            ("rows", []),
            ("bytes_max", True),
            ("p95_ms", float("nan")),
            ("p95_ms", _CANARY),
        ],
    )
    def test_unexpected_time_value_is_neutral(self, data_line, field, value):
        record = {"kind": "parse_time", "backend": "stdlib", "rows": [100, 100], "bytes_max": 1, "p95_ms": 1.0}
        assert f" {field}=unrecognised" in data_line({**record, field: value})

    def test_missing_field_is_not_a_zero(self, data_line):
        assert data_line({"kind": "catalogue_page", "page": 1}).endswith(
            "series_id=unrecognised page=1 rows=unrecognised playable=unrecognised unavailable=unrecognised"
        )

    @pytest.mark.parametrize("reason", sorted(CONTENT["progress"]["search_incomplete_reasons"].keys() - {"unknown"}))
    def test_every_search_reason_is_known(self, data_line, reason):
        assert f" incomplete_reason={reason} " in data_line(_series(total=4, reason=reason))

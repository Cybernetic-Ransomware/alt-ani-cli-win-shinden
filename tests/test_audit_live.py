"""Tests for tools/audit_live.py on small local suites; the real live suite is never run here."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from alt_ani_cli.paths import ENV_FLARESOLVERR_URL

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HEADER = "import pytest\npytestmark = pytest.mark.integration\n"
_PASS = "def test_ok(): pass\n"
_SKIP = "@pytest.mark.skip(reason='x')\ndef test_skipped(): pass\n"
_FAIL = "def test_bad(): assert False\n"
_ERROR = "@pytest.fixture\ndef broken(): raise RuntimeError\ndef test_error(broken): pass\n"
_UNMARKED = "def test_plain(): pass\n"


@pytest.fixture
def audit(tmp_path):
    def _run(files: dict[str, str], *args: str, url: str | None = "http://127.0.0.1:9") -> tuple[int, str]:
        (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = integration: x\n", encoding="utf-8")
        for name, body in files.items():
            (tmp_path / name).write_text(body, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k != ENV_FLARESOLVERR_URL and not k.startswith(("PYTEST_", "COV_"))}
        if url is not None:
            env[ENV_FLARESOLVERR_URL] = url
        done = subprocess.run(
            [sys.executable, str(_REPO_ROOT / "tools" / "audit_live.py"), str(tmp_path), *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        return done.returncode, done.stdout.strip().splitlines()[-1]

    return _run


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

    def test_usage_error_keeps_the_pytest_code(self, audit):
        code, line = audit({"test_a.py": _HEADER + _PASS}, "--no-such-option")
        assert (code, line.split()[2]) == (4, "FAIL")

    def test_collect_only_is_not_a_success(self, audit):
        code, line = audit({"test_a.py": _HEADER + _PASS}, "--collect-only")
        assert (code, line.split()[2]) == (10, "NOT_EXECUTABLE")

    def test_result_file_of_an_earlier_run_is_ignored(self, audit, tmp_path):
        report = tmp_path / "pytest_result.xml"
        assert audit({"test_a.py": _HEADER + _PASS}, f"--junitxml={report}")[0] == 0
        assert report.exists()
        assert audit({"test_a.py": _HEADER + _SKIP})[0] == 10

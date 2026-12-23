"""Tests for tools/audit_live.py on small local suites; the real live suite is never run here."""

import os
import shutil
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
    """The script audits the checkout it lives in, so a copy in tmp_path only ever sees the synthetic tests/live."""

    def _run(
        files: dict[str, str], *args: str, url: str | None = "http://127.0.0.1:9", addopts: str | None = None, config: str = ""
    ) -> tuple[int, str]:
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
        done = subprocess.run(
            [sys.executable, script, *args],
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

"""Strict run of the live suite: a check that did not run is never reported as a success."""

import os
import sys
from collections import Counter
from pathlib import Path

import pytest

from alt_ani_cli.paths import ENV_FLARESOLVERR_URL, flaresolverr_url

# pytest itself uses 0-6
EXIT_NOT_EXECUTABLE = 10
EXIT_PARTIAL = 11
ROOT = Path(__file__).resolve().parent.parent


class Tally:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.counts["skipped"] += 1
        elif report.failed:
            self.counts["failed" if report.when == "call" else "errors"] += 1
        elif report.when == "call":
            self.counts["passed"] += 1

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.skipped:
            self.counts["skipped"] += 1
        elif report.failed:
            self.counts["errors"] += 1

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.counts["deselected"] += len(items)


def verdict(pytest_exit: int, counts: Counter[str]) -> tuple[str, int]:
    if pytest_exit == pytest.ExitCode.NO_TESTS_COLLECTED:
        return "NOT_EXECUTABLE", pytest_exit
    if pytest_exit != pytest.ExitCode.OK:
        return "FAIL", pytest_exit
    if not counts["passed"]:
        return "NOT_EXECUTABLE", EXIT_NOT_EXECUTABLE
    if counts["skipped"] or counts["deselected"]:
        return "PARTIAL", EXIT_PARTIAL
    return "PASS", 0


def main(argv: list[str]) -> int:
    refused = "arguments" if argv else "PYTEST_ADDOPTS" if os.environ.get("PYTEST_ADDOPTS", "").strip() else None
    if refused:
        print(f"LIVE AUDIT: FAIL ({refused} not accepted, the audit always runs all of tests/live; use pytest directly)")
        return int(pytest.ExitCode.USAGE_ERROR)
    if not flaresolverr_url():
        print(f"LIVE AUDIT: NOT_EXECUTABLE ({ENV_FLARESOLVERR_URL} is not set)")
        return EXIT_NOT_EXECUTABLE
    tally = Tally()
    # configured addopts could narrow the collection just like PYTEST_ADDOPTS
    isolated = ["-c", str(ROOT / "pyproject.toml"), "-o", "addopts="]
    pytest_exit = int(pytest.main([*isolated, "-m", "integration", "-v", "-ra", str(ROOT / "tests" / "live")], plugins=[tally]))
    status, exit_code = verdict(pytest_exit, tally.counts)
    names = ("passed", "failed", "errors", "skipped", "deselected")
    print(f"LIVE AUDIT: {status} " + " ".join(f"{name}={tally.counts[name]}" for name in names))
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

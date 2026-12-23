"""Strict run of the live suite: a check that did not run is never reported as a success."""

import sys
from collections import Counter

import pytest

from alt_ani_cli.paths import ENV_FLARESOLVERR_URL, flaresolverr_url

# pytest itself uses 0-5
EXIT_NOT_EXECUTABLE = 10
EXIT_PARTIAL = 11
DEFAULT_TARGET = "tests/live"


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
    if not flaresolverr_url():
        print(f"LIVE AUDIT: NOT_EXECUTABLE ({ENV_FLARESOLVERR_URL} is not set)")
        return EXIT_NOT_EXECUTABLE
    tally = Tally()
    pytest_exit = int(pytest.main(["-m", "integration", "-v", "-ra", "--no-cov", *(argv or [DEFAULT_TARGET])], plugins=[tally]))
    status, exit_code = verdict(pytest_exit, tally.counts)
    names = ("passed", "failed", "errors", "skipped", "deselected")
    print(f"LIVE AUDIT: {status} " + " ".join(f"{name}={tally.counts[name]}" for name in names))
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

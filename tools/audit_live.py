"""Strict run of the live suite: a check that did not run is never reported as a success."""

import math
import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import pytest

from alt_ani_cli.paths import ENV_FLARESOLVERR_URL, flaresolverr_url

# pytest itself uses 0-6
EXIT_NOT_EXECUTABLE = 10
EXIT_PARTIAL = 11
ROOT = Path(__file__).resolve().parent.parent
# same name as AUDIT_PROPERTY in tests/live/support.py
DATA_PROPERTY = "live_audit"
UNRECOGNISED = "unrecognised"


def _count(value: object) -> str:
    return str(value) if type(value) is int and 0 <= value < 10**12 else UNRECOGNISED


def _counts(value: object) -> str:
    texts = [_count(item) for item in value] if isinstance(value, list) else []
    return ",".join(texts) if texts and UNRECOGNISED not in texts else UNRECOGNISED


def _millis(value: object) -> str:
    return f"{value:.1f}" if type(value) is float and 0 <= value < math.inf else UNRECOGNISED


def _public_id(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value) else UNRECOGNISED


def _flag(value: object) -> str:
    return ("yes" if value else "no") if isinstance(value, bool) else UNRECOGNISED


def _one_of(*names: str) -> Callable[[object], str]:
    return lambda value: value if isinstance(value, str) and value in names else UNRECOGNISED


def _optional(show: Callable[[object], str], absent: str) -> Callable[[object], str]:
    return lambda value: absent if value is None else show(value)


_REASON = _one_of(
    "invalid_rows",
    "count_mismatch",
    "page_limit",
    "http_error",
    "access_blocked",
    "parse_error",
    "empty_page",
    "repeated_page",
)
# the report prints these fields and nothing else a test may have recorded
FIELDS: dict[str, dict[str, Callable[[object], str]]] = {
    "series": {
        "series_id": _public_id,
        "hits": _count,
        "total": _optional(_count, "unknown"),
        "pages_fetched": _count,
        "complete": _flag,
        "incomplete_reason": _optional(_REASON, "none"),
        "episode_id": _optional(_public_id, "unknown"),
        "sources": _count,
    },
    "catalogue_page": {
        "series_id": _public_id,
        "page": _count,
        "rows": _count,
        "playable": _count,
        "unavailable": _count,
    },
    "parse_time": {
        "backend": _one_of("selectolax", "stdlib"),
        "rows": _counts,
        "bytes_max": _count,
        "p95_ms": _millis,
    },
}


def data_line(record: object) -> str | None:
    kind = record.get("kind") if isinstance(record, dict) else None
    if not isinstance(kind, str) or kind not in FIELDS:
        return None
    return f"LIVE DATA {kind} " + " ".join(f"{name}={show(record.get(name))}" for name, show in FIELDS[kind].items())


class Tally:
    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self.data: list[str] = []

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.skipped:
            self.counts["skipped"] += 1
        elif report.failed:
            self.counts["failed" if report.when == "call" else "errors"] += 1
        elif report.when == "call":
            self.counts["passed"] += 1
            lines = (data_line(value) for name, value in report.user_properties if name == DATA_PROPERTY)
            self.data.extend(line for line in lines if line is not None)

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
    for line in tally.data:
        print(line)
    status, exit_code = verdict(pytest_exit, tally.counts)
    names = ("passed", "failed", "errors", "skipped", "deselected")
    print(f"LIVE AUDIT: {status} " + " ".join(f"{name}={tally.counts[name]}" for name in names))
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

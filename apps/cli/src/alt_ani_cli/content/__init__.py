from importlib import resources

import yaml

from alt_ani_core.errors import ShindenError, ShindenXhrError
from alt_ani_core.messages import MESSAGES
from alt_ani_core.models import EpisodeListing, SearchResults
from alt_ani_core.redaction import redact_text
from alt_ani_core.rules.xhr import xhr_report


def load_content(file_name: str):
    """Load structured content from a YAML companion file shipped inside this package."""
    with resources.files(__package__).joinpath(file_name).open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


CONTENT = load_content(file_name="ui_content_pl-pl.yaml")
# technical messages live in the engine; only the desktop-player texts are CLI-owned
EXCEPTIONS = {**MESSAGES, **load_content(file_name="exceptions_content_en-us.yaml")}
EXCEPTIONS_PL = load_content(file_name="exceptions_content_pl-pl.yaml")

# errors the CLI shows in Polish; every other one keeps its technical text
_LOCALIZED_SECTIONS = frozenset({"download"})
_LOCALIZED_CODES = frozenset({"series.age_gate", "player.invalid_stream_url"})


def error_text(exc: ShindenError) -> str:
    code = exc.code
    if code is not None and "." in code:
        section, key = code.split(".", 1)
        if section in _LOCALIZED_SECTIONS or code in _LOCALIZED_CODES:
            template = EXCEPTIONS_PL.get(section, {}).get(key)
            if template is not None:
                return redact_text(template.format(**exc.params))
    return redact_text(exc)


def search_incomplete_reason(results: SearchResults) -> str:
    reasons = CONTENT["progress"]["search_incomplete_reasons"]
    return reasons.get(results.incomplete_reason, reasons["unknown"])


def search_incomplete_text(results: SearchResults) -> str:
    shown, reason = len(results.hits), search_incomplete_reason(results)
    if results.total is None or results.total <= shown:
        return CONTENT["progress"]["search_incomplete_no_total"].format(shown=shown, reason=reason)
    return CONTENT["progress"]["search_incomplete"].format(shown=shown, total=results.total, reason=reason)


def access_blocked_text(number: float, exc: ShindenXhrError) -> str:
    report = xhr_report(exc)
    causes = []
    if report.http_status is not None and report.http_status >= 400:
        causes.append(f"HTTP {report.http_status}")
    if report.api_code is not None:
        causes.append(f"kod: {report.api_code}")
    message = CONTENT["progress"]["access_blocked"].format(number=number, reason=", ".join(causes))
    if report.retry_after:
        message = f"{message} {EXCEPTIONS_PL['api']['retry_after_hint'].format(seconds=report.retry_after)}"
    return message


def episodes_incomplete_text(listing: EpisodeListing) -> str:
    progress = CONTENT["progress"]
    reason = progress["episodes_incomplete_reasons"].get(listing.incomplete_reason, listing.incomplete_reason)
    return progress["episodes_incomplete"].format(reason=reason, fetched=listing.pages_fetched, total=listing.pages_total)

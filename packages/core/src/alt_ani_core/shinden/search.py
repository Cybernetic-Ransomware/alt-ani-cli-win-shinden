import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from alt_ani_core import diagnostics
from alt_ani_core.cancel import NEVER, CancelToken
from alt_ani_core.config import SHINDEN_BASE
from alt_ani_core.dom import Document, Node
from alt_ani_core.dom import parse as parse_html
from alt_ani_core.errors import AccessBlockedError, ParseError
from alt_ani_core.models import SearchResults, SeriesHit
from alt_ani_core.shinden.utils import ParseTally, _check_challenge, drift
from alt_ani_core.transport.api import HttpSession, HttpStatusError, TransportError

# /titles/ is the route for titles without online episodes; /series/ 404s for them.
_HIT_HREF_RE = re.compile(r"^(?:https?://shinden\.pl)?/(series|titles)/(\d+)-([^/?#\s]+)")
_PAGE = "search"
# Shinden serves 48 hits per page; two pages keep the CLI's per-hit metadata prefetch under 100 requests.
MAX_SEARCH_PAGES = 2
_PAGE_DELAY_SEC = 0.5


@dataclass(frozen=True)
class _SearchPage:
    hits: list[SeriesHit]
    rows: int
    repeated: int
    total: int | None
    # raw href of the "show more" link, unchecked; empty when the link has none, None when there is no link
    next_href: str | None


def search_series(client: HttpSession, query: str, *, cancel: CancelToken = NEVER) -> SearchResults:
    """Follows the site's "show more" link; a result cut short is marked incomplete, never passed off as whole."""
    resp = client.get(f"{SHINDEN_BASE}/series", params={"search": query})
    resp.raise_for_status()

    tally = ParseTally(_PAGE)
    seen: set[str] = set()
    first = _parse_page(resp.text, tally, seen, first=True)
    hits = list(first.hits)
    total = first.total
    next_href = first.next_href
    pages_fetched = 1
    stopped: str | None = None
    while next_href is not None:
        next_url = _next_url(next_href)
        if next_url is None:
            stopped = "parse_error"
            break
        if pages_fetched >= MAX_SEARCH_PAGES:
            stopped = "page_limit"
            break
        cancel.wait(_PAGE_DELAY_SEC)
        try:
            page_resp = client.get(next_url)
            page_resp.raise_for_status()
            page = _parse_page(page_resp.text, tally, seen, first=False)
        except (TransportError, ParseError) as exc:
            stopped = _stop_reason(exc)
            break
        pages_fetched += 1
        hits.extend(page.hits)
        total = page.total if total is None else total
        if not page.rows:
            stopped = "empty_page"
            break
        if page.repeated and not page.hits:
            stopped = "repeated_page"
            break
        next_href = page.next_href

    # Most important first: a lost row can sit anywhere, so it shifts positions and outranks any reason for stopping.
    reasons = ["invalid_rows"] if tally.invalid else []
    if stopped is not None:
        reasons.append(stopped)
    elif total is not None and len(hits) != total:
        diagnostics.shinden_count_mismatch(_PAGE, "total", expected=total, actual=len(hits))
        if len(hits) < total:
            reasons.append("count_mismatch")
    for reason in reasons:
        diagnostics.shinden_search_incomplete(pages_fetched, len(hits), total, reason)
    tally.finish()
    return SearchResults(hits=hits, total=total, pages_fetched=pages_fetched, incomplete_reason=reasons[0] if reasons else None)


def _stop_reason(exc: TransportError | ParseError) -> str:
    if isinstance(exc, AccessBlockedError) or (isinstance(exc, HttpStatusError) and exc.status == 403):
        return "access_blocked"
    return "parse_error" if isinstance(exc, ParseError) else "http_error"


def _total_count(tree: Document) -> int | None:
    """Result count across all pages, not just the rows rendered on this one."""
    node = tree.css_first("span.sh-tagi-liczba b")
    if node is None:
        return None
    digits = re.sub(r"\D", "", node.text(strip=True))
    return int(digits) if digits else None


def _next_href(tree: Document) -> str | None:
    link = tree.css_first("a[data-sh-wiecej]")
    return None if link is None else link.attributes.get("href") or ""


def _next_url(href: str) -> str | None:
    """None for anything but a search page on shinden.pl, so such a link is never requested."""
    try:
        url = urljoin(f"{SHINDEN_BASE}/", href)
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.scheme, parts.netloc, parts.path) != ("https", urlsplit(SHINDEN_BASE).netloc, "/series"):
        return None
    return url


def _text(row: Node, selector: str) -> str:
    node = row.css_first(selector)
    return " ".join(node.text().split()) if node else ""


def _hit_match(row: Node) -> re.Match[str] | None:
    link = row.css_first("a[href]")
    return _HIT_HREF_RE.match(link.attributes.get("href") or "") if link else None


def _parse_page(html: str, tally: ParseTally, seen: set[str], *, first: bool) -> _SearchPage:
    """A page past the first may legitimately be empty while the counter stays positive (out-of-range page)."""
    tree = parse_html(html)
    _check_challenge(tree, _PAGE)
    total = _total_count(tree)
    empty_marker = tree.css_first("div.sh-szukaj-brak") is not None
    empty = _SearchPage(hits=[], rows=0, repeated=0, total=total, next_href=None)

    results_list = tree.css_first("ol.sh-tagi-wyniki")
    if results_list is None:
        if empty_marker and (not total or not first):
            return empty
        raise drift(_PAGE, "results list ol.sh-tagi-wyniki not found")

    rows = results_list.css("li.sh-tagi-wynik")
    if not rows:
        if total == 0 or (empty_marker and (total is None or not first)):
            return empty
        detail = f"counter reports {total} results" if total else "result counter missing or unrecognised"
        raise drift(_PAGE, f"{detail} but the list has no rows")

    hits: list[SeriesHit] = []
    repeated = 0
    top_level = {hash(item) for item in results_list.iter()}
    for row in results_list.css("li"):
        m = _hit_match(row)
        if "sh-tagi-wynik" not in (row.attributes.get("class") or "").split():
            # a series first linked from an unknown list item is a lost hit, even if a later duplicate is readable
            if hash(row) in top_level and m is not None and m.group(2) not in seen:
                tally.reject("unrecognised_row")
            continue
        if m is None:
            tally.reject("bad_href")
            continue
        kind, series_id, slug = m.groups()
        if series_id in seen:
            tally.exclude("duplicate")
            repeated += 1
            continue
        seen.add(series_id)
        tally.accept()
        hits.append(
            SeriesHit(
                id=series_id,
                slug=slug,
                title=_text(row, ".sh-tagi-nazwa") or slug.replace("-", " ").title(),
                url=f"{SHINDEN_BASE}/{kind}/{series_id}-{slug}",
                series_type=_text(row, ".sh-tagi-typ"),
            )
        )

    if total is not None and len(rows) > total:
        diagnostics.shinden_count_mismatch(_PAGE, "total", expected=total, actual=len(rows))
    return _SearchPage(hits=hits, rows=len(rows), repeated=repeated, total=total, next_href=_next_href(tree))

import math
import re
from collections import defaultdict
from dataclasses import dataclass

from alt_ani_core import diagnostics
from alt_ani_core.cancel import NEVER, CancelToken
from alt_ani_core.config import SHINDEN_BASE
from alt_ani_core.dom import Document, Node
from alt_ani_core.dom import parse as parse_html
from alt_ani_core.errors import ParseError
from alt_ani_core.messages import MESSAGES as EXCEPTIONS
from alt_ani_core.models import EpisodeListing, EpisodeRow, SeriesRef
from alt_ani_core.shinden.utils import ParseTally, _check_age_gate, _check_challenge, drift
from alt_ani_core.transport.api import HttpResponse, HttpSession, TransportError

# shinden h1.title contains a type label link (<a>Anime</a>) whose text
# is concatenated without a space into the title by selectolax .text().
# Strip any known type prefix that runs directly into the real title.
_TYPE_PREFIX_RE = re.compile(
    r"^(Anime|Manga|Manhua|Manhwa|Light\s+Novel|Visual\s+Novel|Novel|Music|ONA|OVA|Movie|Special)\s*",
    re.IGNORECASE,
)

_SERIES_URL_RE = re.compile(r"shinden\.pl/(series|titles)/(\d+)-([^/?#\s]+)")
_EPISODE_HREF_RE = re.compile(r"^(?:https?://shinden\.pl)?/episode/[^?#\s]+")
_EPISODE_ID_RE = re.compile(r"https?://shinden\.pl/episode/(\d+)-[^/?#\s]+/view/(\d+)(?=[?#]|\Z)")
_PAGE_PARAM_RE = re.compile(r"[?&]strona=(\d+)")

EPISODES_PER_PAGE = 100
# 30 pages = 3000 episodes; anything longer is reported as incomplete instead of crawled further.
MAX_EPISODE_PAGES = 30
# One repeated row is a boundary shift (an episode published between requests); more means a repeated page.
MAX_PAGE_OVERLAP = 1
# Raw rows may fall short of the first page's counter by one episode removed between requests.
MAX_TOTAL_SHORTFALL = 1
_PAGE_DELAY_SEC = 0.5
_PAGE = "episodes"


@dataclass(frozen=True)
class _EpisodePage:
    title: str
    rows: list[EpisodeRow]
    row_keys: list[str]
    total: int | None
    last_page: int


def parse_series_url(url: str) -> SeriesRef:
    m = _SERIES_URL_RE.search(url)
    if not m:
        raise ParseError(EXCEPTIONS["series"]["parse_error"].format(url=repr(url)))
    kind, series_id = m.group(1), m.group(2)
    slug = m.group(3).split("/")[0]
    return SeriesRef(
        id=series_id,
        slug=slug,
        title=slug.replace("-", " ").title(),
        url=f"{SHINDEN_BASE}/{kind}/{series_id}-{slug}",
    )


def _get_page(client: HttpSession, series_url: str, page: int) -> HttpResponse:
    return client.get(f"{series_url}/episodes", params={"strona": page, "na_stronie": EPISODES_PER_PAGE})


def list_episodes(client: HttpSession, ref: SeriesRef, *, cancel: CancelToken = NEVER) -> EpisodeListing:
    """Keep usable rows for manual selection. Rejected rows can leave gaps anywhere in the listing."""
    resp = _get_page(client, ref.url, 1)
    if resp.status_code == 404 and "/series/" in ref.url:
        # A history entry may point at /series/ for a title that has since lost its online episodes.
        alt_url = ref.url.replace("/series/", "/titles/", 1)
        resp = _get_page(client, alt_url, 1)
        if resp.status_code != 404:
            ref = SeriesRef(id=ref.id, slug=ref.slug, title=ref.title, url=alt_url)
    resp.raise_for_status()

    tally = ParseTally(_PAGE)
    first = _parse_page(resp.text, tally)
    pages_total = first.last_page
    if first.total:
        by_counter = math.ceil(first.total / EPISODES_PER_PAGE)
        if by_counter != pages_total:
            diagnostics.shinden_count_mismatch(_PAGE, "pages", expected=by_counter, actual=pages_total)
            pages_total = max(pages_total, by_counter)

    rows = list(first.rows)
    seen_keys = set(first.row_keys)
    pages_fetched = 1
    reason: str | None = None
    for page_no in range(2, min(pages_total, MAX_EPISODE_PAGES) + 1):
        cancel.wait(_PAGE_DELAY_SEC)
        try:
            page_resp = _get_page(client, ref.url, page_no)
            page_resp.raise_for_status()
        except TransportError:
            reason = "http_error"
            break
        page = _parse_page(page_resp.text, tally)
        rows.extend(page.rows)
        pages_fetched += 1
        if not page.row_keys:
            if first.total is None or first.total - len(seen_keys) > MAX_TOTAL_SHORTFALL:
                reason = "empty_page"
            break
        repeated = sum(1 for key in page.row_keys if key in seen_keys)
        seen_keys.update(page.row_keys)
        if repeated > MAX_PAGE_OVERLAP:
            reason = "repeated_page"
            break
        if repeated:
            diagnostics.shinden_count_mismatch(_PAGE, "page_overlap", expected=0, actual=repeated)
    if reason is None and pages_total > MAX_EPISODE_PAGES:
        reason = "page_limit"

    if reason is None and first.total is not None and len(seen_keys) != first.total:
        diagnostics.shinden_count_mismatch(_PAGE, "total", expected=first.total, actual=len(seen_keys))
        if first.total - len(seen_keys) > MAX_TOTAL_SHORTFALL:
            reason = "count_mismatch"
    episodes = _dedupe(rows, tally)
    # Raw row keys include rejected entries. A matching counter alone cannot make resume safe.
    if reason is None and episodes and tally.invalid:
        reason = "invalid_rows"
    if reason is not None:
        diagnostics.shinden_episodes_incomplete(ref.id, pages_fetched, pages_total, reason)

    tally.finish()
    return EpisodeListing(
        ref=SeriesRef(id=ref.id, slug=ref.slug, title=first.title or ref.title, url=ref.url),
        episodes=episodes,
        pages_fetched=pages_fetched,
        pages_total=pages_total,
        incomplete_reason=reason,
    )


def _episode_identity(url: str) -> tuple[str, str] | str:
    m = _EPISODE_ID_RE.match(url)
    return (m.group(1), m.group(2)) if m else url


def _dedupe(rows: list[EpisodeRow], tally: ParseTally) -> list[EpisodeRow]:
    """Nothing on the page tells which of the episodes sharing a number is right, so all of them are dropped."""
    identities: defaultdict[float, set[tuple[str, str] | str]] = defaultdict(set)
    for row in rows:
        identities[row.number].add(_episode_identity(row.url))
    seen_urls: set[str] = set()
    seen_numbers: set[float] = set()
    unique: list[EpisodeRow] = []
    for row in rows:
        if len(identities[row.number]) > 1:
            tally.reject("conflicting_number")
            continue
        if row.url in seen_urls or row.number in seen_numbers:
            tally.exclude("duplicate")
            continue
        seen_urls.add(row.url)
        seen_numbers.add(row.number)
        tally.accept()
        unique.append(row)
    return sorted(unique, key=lambda ep: ep.number)


def _parse_title(tree: Document) -> str:
    title = ""
    h1 = tree.css_first("h1.title") or tree.css_first("h1")
    if h1:
        title = h1.text(strip=True)
        title = _TYPE_PREFIX_RE.sub("", title).strip()
    if not title:
        title_tag = tree.css_first("title")
        if title_tag:
            raw = title_tag.text(strip=True)
            title = re.split(r" [-–|] ", raw)[0].strip()
    return title


def _parse_number(text: str) -> float | None:
    try:
        number = float(text.strip().replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _row_key(row: Node) -> str:
    """Identity of a raw row, including unavailable ones, for spotting pages that repeat earlier pages."""
    link = row.css_first("a.ep-row__link")
    href = link.attributes.get("href") if link else None
    if href:
        return href
    parts = (row.css_first(sel) for sel in (".ep-row__no", ".ep-row__title"))
    return "|".join(" ".join(node.text().split()) if node else "" for node in parts)


def _parse_page(html: str, tally: ParseTally) -> _EpisodePage:
    tree = parse_html(html)
    _check_challenge(tree, _PAGE)
    _check_age_gate(html)

    section = tree.css_first("section#odcinki")
    if section is None:
        raise drift(_PAGE, "episode list section#odcinki not found")
    count_node = section.css_first(".ep-list__count")
    count_text = re.sub(r"\s", "", count_node.text()) if count_node else ""
    total = int(count_text) if count_text.isdecimal() else None

    rows = section.css("ol.ep-rows > li.ep-row")
    # The zero counter is the only empty-list marker on this page.
    if not rows and total != 0:
        detail = f"counter reports {total} episodes" if total else "episode counter missing or unrecognised"
        raise drift(_PAGE, f"{detail} but the list has no rows")

    episodes: list[EpisodeRow] = []
    row_keys: list[str] = []
    for row in rows:
        row_keys.append(_row_key(row))
        link = row.css_first("a.ep-row__link")
        href = (link.attributes.get("href") or "") if link else ""
        if not href:
            if row.css_first("span.ep-row__link") is not None:
                tally.exclude("unavailable")
            else:
                tally.reject("no_link")
            continue
        if not _EPISODE_HREF_RE.match(href):
            tally.reject("bad_href")
            continue
        no_node = row.css_first(".ep-row__no")
        number = _parse_number(no_node.text()) if no_node else None
        if number is None:
            tally.reject("bad_number")
            continue
        title_node = row.css_first(".ep-row__title")
        ep_title = (title_node.text(strip=True) if title_node else "") or f"Odcinek {number:g}"
        url = href if href.startswith("http") else SHINDEN_BASE + href
        episodes.append(EpisodeRow(number=number, title=ep_title, url=url))

    page_numbers = [
        int(p) for a in section.css("nav.ep-pages a[href]") for p in _PAGE_PARAM_RE.findall(a.attributes.get("href") or "")
    ]
    return _EpisodePage(
        title=_parse_title(tree),
        rows=episodes,
        row_keys=row_keys,
        total=total,
        last_page=max(page_numbers, default=1),
    )

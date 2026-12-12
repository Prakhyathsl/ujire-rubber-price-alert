"""Website scraper and price parser for Ujire daily rubber prices."""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Sequence

import requests
from bs4 import BeautifulSoup, Tag

from config import DEFAULT_REQUEST_TIMEOUT, DEFAULT_USER_AGENT, RUBBER_GRADES, TARGET_URL

logger = logging.getLogger(__name__)


class ScraperError(Exception):
    """Base error raised when fetching or parsing rubber prices fails."""


class NetworkFetchError(ScraperError):
    """Raised when the target webpage cannot be fetched safely."""


class IncompleteDataError(ScraperError):
    """Raised when the website structure changed or grades are missing/invalid."""


@dataclass(frozen=True)
class DailyPriceRecord:
    """Validated daily rubber price snapshot for a single publication date."""

    date: str  # Canonical ISO format: YYYY-MM-DD
    raw_date: str
    prices: dict[str, float]

    def to_dict(self) -> dict[str, object]:
        """Serialize to JSON-compatible dictionary."""
        return {
            "date": self.date,
            "raw_date": self.raw_date,
            "prices": {grade: self.prices[grade] for grade in RUBBER_GRADES},
        }


@dataclass(frozen=True)
class GradeComparison:
    """Comparison of a single rubber grade against the previous available price."""

    grade: str
    current_price: float
    previous_price: float | None
    difference: float | None
    direction: str  # "up", "down", "unchanged", or "new"


@dataclass(frozen=True)
class ScrapeResult:
    """Latest and previous daily rubber price records extracted from the website."""

    latest: DailyPriceRecord
    previous: DailyPriceRecord | None
    comparisons: tuple[GradeComparison, ...]


_DATE_HEADING_RE = re.compile(r"^\s*date\s*[:\-–—]?\s*(.+?)\s*$", re.IGNORECASE)
_ORDINAL_RE = re.compile(r"(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
_TRAILING_TAG_RE = re.compile(r"\((?:revised|updated|holiday)[^)]*\)", re.IGNORECASE)

_GRADE_PATTERNS: dict[str, re.Pattern[str]] = {
    "1X": re.compile(
        r"(?i)(?:^|[\s,;])1\s*X\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
    "4": re.compile(
        r"(?i)(?:^|[\s,;])4\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
    "5": re.compile(
        r"(?i)(?:^|[\s,;])5\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
    "Lot": re.compile(
        r"(?i)(?:^|[\s,;])Lot\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
    "S-I": re.compile(
        r"(?i)(?:^|[\s,;])S\s*[-]?\s*I(?!I)\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
    "S-II": re.compile(
        r"(?i)(?:^|[\s,;])S\s*[-]?\s*II\s*[-–—:]\s*(?:₹|Rs\.?)?\s*(\d+(?:\.\d{1,2})?)"
    ),
}

_DATE_FORMATS: tuple[str, ...] = (
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%Y-%m-%d",
    "%Y.%m.%d",
    "%Y/%m/%d",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%d %b, %Y",
    "%d %B, %Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


def _normalize_whitespace(text: str) -> str:
    """Replace non-breaking/Unicode spaces and collapse repeated spaces."""
    cleaned = text.replace("\xa0", " ").replace("\u200b", "")
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def parse_publication_date(raw_text: str) -> date | None:
    """Parse flexible date strings into a Python date object."""
    cleaned = _normalize_whitespace(raw_text)
    cleaned = _TRAILING_TAG_RE.sub("", cleaned).strip()
    cleaned = _ORDINAL_RE.sub(r"\1", cleaned)
    # Normalize abbreviated month periods like "Dec. 12, 2026" -> "Dec 12, 2026"
    cleaned = re.sub(r"\b([A-Za-z]{3,9})\.(?=\s|\d)", r"\1", cleaned)
    # Collapse spaces around numeric date separators like "12 . 12 . 2026" or "12 / 12 / 2026"
    cleaned = re.sub(r"(?<=\d)\s*([./-])\s*(?=\d)", r"\1", cleaned)
    cleaned = cleaned.strip(" .,-:;")

    if not cleaned:
        return None

    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _extract_prices_from_line(line: str, target: dict[str, float]) -> None:
    """Extract any valid grade prices from a single line of text."""
    normalized = _normalize_whitespace(line)
    if not normalized:
        return

    for grade, pattern in _GRADE_PATTERNS.items():
        if grade in target:
            continue
        match = pattern.search(normalized)
        if not match:
            continue
        try:
            price = float(match.group(1))
        except ValueError:
            continue
        if math.isfinite(price) and price > 0:
            target[grade] = round(price, 2)


def validate_prices(prices: dict[str, float], date_label: str) -> dict[str, float]:
    """Validate that all six required rubber grades have positive finite prices."""
    missing = [grade for grade in RUBBER_GRADES if grade not in prices]
    if missing:
        raise IncompleteDataError(
            f"Incomplete price data for {date_label}: missing grades {', '.join(missing)}"
        )

    validated: dict[str, float] = {}
    for grade in RUBBER_GRADES:
        value = prices[grade]
        if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise IncompleteDataError(
                f"Invalid price for grade {grade} on {date_label}: {value!r}"
            )
        validated[grade] = round(float(value), 2)
    return validated


def _iter_content_blocks(soup: BeautifulSoup) -> Sequence[Tag]:
    """Locate the main article container and return ordered content blocks."""
    container = soup.find("article") or soup.find("main") or soup
    return container.find_all(["h2", "h3", "h4", "p", "table"])


def parse_rubber_prices_html(html: str) -> ScrapeResult:
    """Parse latest and previous rubber price records from website HTML."""
    if not html or not html.strip():
        raise IncompleteDataError("Received empty HTML document from target website.")

    soup = BeautifulSoup(html, "html.parser")
    blocks = _iter_content_blocks(soup)

    sections: list[tuple[date, str, dict[str, float]]] = []
    current_date: date | None = None
    current_raw_date: str = ""
    current_prices: dict[str, float] = {}

    def _flush_current() -> None:
        nonlocal current_date, current_raw_date, current_prices
        if current_date is not None:
            sections.append((current_date, current_raw_date, dict(current_prices)))
        current_date = None
        current_raw_date = ""
        current_prices = {}

    for block in blocks:
        if block.name == "table":
            _flush_current()
            continue

        text = block.get_text("\n", strip=True)
        if not text:
            continue

        lines = [_normalize_whitespace(line) for line in text.splitlines()]
        lines = [line for line in lines if line]
        if not lines:
            continue

        if block.name in {"h2", "h3", "h4"}:
            heading_text = " ".join(lines)
            date_match = _DATE_HEADING_RE.match(heading_text)
            if date_match:
                parsed_date = parse_publication_date(date_match.group(1))
                if parsed_date is not None:
                    _flush_current()
                    current_date = parsed_date
                    current_raw_date = _normalize_whitespace(date_match.group(1))
                    current_prices = {}
                    continue
            # A non-date heading closes any open price block (e.g., archive section heading).
            _flush_current()
            continue

        # Paragraph block: may contain an inline Date: line and/or grade lines.
        for line in lines:
            date_match = _DATE_HEADING_RE.match(line)
            if date_match:
                parsed_date = parse_publication_date(date_match.group(1))
                if parsed_date is not None:
                    _flush_current()
                    current_date = parsed_date
                    current_raw_date = _normalize_whitespace(date_match.group(1))
                    current_prices = {}
                    continue
            if current_date is not None:
                _extract_prices_from_line(line, current_prices)

    _flush_current()

    if not sections:
        raise IncompleteDataError(
            "No publication date sections were found on the target webpage."
        )

    # Deduplicate by ISO date, keeping the top-most (most recent published) block,
    # then sort descending by date.
    by_date: dict[date, tuple[date, str, dict[str, float]]] = {}
    for parsed_date, raw_date, prices in sections:
        if parsed_date not in by_date:
            by_date[parsed_date] = (parsed_date, raw_date, prices)

    ordered_dates = sorted(by_date.keys(), reverse=True)
    latest_date, latest_raw, latest_prices_raw = by_date[ordered_dates[0]]
    latest_validated = validate_prices(latest_prices_raw, latest_date.isoformat())
    latest_record = DailyPriceRecord(
        date=latest_date.isoformat(),
        raw_date=latest_raw,
        prices=latest_validated,
    )

    previous_record: DailyPriceRecord | None = None
    for prev_date in ordered_dates[1:]:
        _, prev_raw, prev_prices_raw = by_date[prev_date]
        try:
            prev_validated = validate_prices(prev_prices_raw, prev_date.isoformat())
        except IncompleteDataError as exc:
            logger.warning("Skipping incomplete historical entry %s: %s", prev_date, exc)
            continue
        previous_record = DailyPriceRecord(
            date=prev_date.isoformat(),
            raw_date=prev_raw,
            prices=prev_validated,
        )
        break

    comparisons = compare_prices(latest_record, previous_record)
    return ScrapeResult(
        latest=latest_record,
        previous=previous_record,
        comparisons=comparisons,
    )


def compare_prices(
    latest: DailyPriceRecord,
    previous: DailyPriceRecord | None,
) -> tuple[GradeComparison, ...]:
    """Calculate per-grade price differences and movement indicators."""
    results: list[GradeComparison] = []
    for grade in RUBBER_GRADES:
        current = latest.prices[grade]
        if previous is None or grade not in previous.prices:
            results.append(
                GradeComparison(
                    grade=grade,
                    current_price=current,
                    previous_price=None,
                    difference=None,
                    direction="new",
                )
            )
            continue

        prev = previous.prices[grade]
        diff = round(current - prev, 2)
        if diff > 0:
            direction = "up"
        elif diff < 0:
            direction = "down"
        else:
            direction = "unchanged"

        results.append(
            GradeComparison(
                grade=grade,
                current_price=current,
                previous_price=prev,
                difference=diff,
                direction=direction,
            )
        )
    return tuple(results)


def fetch_html(
    url: str = TARGET_URL,
    *,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    user_agent: str = DEFAULT_USER_AGENT,
    session: requests.Session | None = None,
) -> str:
    """Fetch website HTML safely with polite headers and explicit timeout."""
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    client = session or requests
    try:
        response = client.get(url, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise NetworkFetchError(f"Network error fetching {url}: {exc}") from exc

    if response.status_code != 200:
        raise NetworkFetchError(
            f"Unexpected HTTP {response.status_code} from {url}"
        )

    if not response.text or not response.text.strip():
        raise IncompleteDataError(f"Empty response body received from {url}")

    return response.text


def scrape_latest_prices(
    url: str = TARGET_URL,
    *,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    user_agent: str = DEFAULT_USER_AGENT,
    session: requests.Session | None = None,
) -> ScrapeResult:
    """Fetch and parse latest and previous rubber prices from the target website."""
    html = fetch_html(
        url,
        timeout=timeout,
        user_agent=user_agent,
        session=session,
    )
    return parse_rubber_prices_html(html)

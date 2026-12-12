"""Tests for website scraping, date parsing, grade validation, and price comparison."""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import RUBBER_GRADES
from scraper import (
    IncompleteDataError,
    NetworkFetchError,
    parse_publication_date,
    parse_rubber_prices_html,
    scrape_latest_prices,
)

SAMPLE_REAL_LAYOUT_HTML = """
<html>
  <body>
    <article>
      <h1 class="post-title lg">Today’s Rubber price at Rubber Society- Ujire</h1>
      <h2 class="wp-block-heading">Date: 12.12.2026</h2>
      <p class="wp-block-paragraph"><strong><mark>1X-283.00</mark></strong></p>
      <p class="wp-block-paragraph"><strong><mark>4 -273.00</mark></strong></p>
      <p class="wp-block-paragraph"><strong><mark>5 -268.00</mark></strong></p>
      <p class="wp-block-paragraph"><strong><mark>Lot-255.00</mark></strong></p>
      <p class="wp-block-paragraph"><strong><mark>S-I -173.00</mark></strong></p>
      <p class="wp-block-paragraph"><strong><mark>S-II -163.00</mark></strong></p>

      <h2 class="wp-block-heading"><strong>Date:11.12.2026</strong></h2>
      <p class="wp-block-paragraph">
        <strong>1X-284.00<br/>4 -274.00<br/>5 -269.00<br/>Lot-256.00<br/>S-I -174.00<br/>S-II -164.00</strong>
      </p>
    </article>
  </body>
</html>
"""


def test_parse_publication_date_variants() -> None:
    assert parse_publication_date("12.12.2026") == date(2026, 12, 12)
    assert parse_publication_date(" 12 / 12 / 2026 ") == date(2026, 12, 12)
    assert parse_publication_date("12-12-2026") == date(2026, 12, 12)
    assert parse_publication_date("12.12.26") == date(2026, 12, 12)
    assert parse_publication_date("2026-12-12") == date(2026, 12, 12)
    assert parse_publication_date("12th Dec 2026") == date(2026, 12, 12)
    assert parse_publication_date("Dec. 12, 2026") == date(2026, 12, 12)
    assert parse_publication_date("03.01.2025 (Revised)") == date(2025, 1, 3)
    assert parse_publication_date("not-a-date") is None


def test_parse_real_layout_all_six_grades_and_comparison() -> None:
    result = parse_rubber_prices_html(SAMPLE_REAL_LAYOUT_HTML)

    assert result.latest.date == "2026-12-12"
    assert result.previous is not None
    assert result.previous.date == "2026-12-11"

    assert tuple(result.latest.prices.keys()) == RUBBER_GRADES
    assert result.latest.prices == {
        "1X": 283.0,
        "4": 273.0,
        "5": 268.0,
        "Lot": 255.0,
        "S-I": 173.0,
        "S-II": 163.0,
    }
    assert result.previous.prices == {
        "1X": 284.0,
        "4": 274.0,
        "5": 269.0,
        "Lot": 256.0,
        "S-I": 174.0,
        "S-II": 164.0,
    }
    for comp in result.comparisons:
        assert comp.difference == -1.0
        assert comp.direction == "down"


def test_parse_inconsistent_whitespace_mixed_directions() -> None:
    html = """
    <article>
      <h2>Date :\u00a0 13 / 12 / 2026 </h2>
      <p>
        1X : ₹285.50<br/>
        4  -  273.00<br/>
        5 - Rs. 267.00<br/>
        Lot : 256.00<br/>
        S-I  -  173.00<br/>
        S - II - 165.00
      </p>
      <h3>Date - 12.12.2026</h3>
      <p>1X-283.00 4 -273.00 5 -268.00 Lot-255.00 S-I -173.00 S-II -163.00</p>
    </article>
    """
    result = parse_rubber_prices_html(html)
    assert result.latest.date == "2026-12-13"
    by_grade = {c.grade: c for c in result.comparisons}

    assert by_grade["1X"].difference == 2.5
    assert by_grade["1X"].direction == "up"
    assert by_grade["4"].difference == 0.0
    assert by_grade["4"].direction == "unchanged"
    assert by_grade["5"].difference == -1.0
    assert by_grade["5"].direction == "down"
    assert by_grade["Lot"].difference == 1.0
    assert by_grade["Lot"].direction == "up"
    assert by_grade["S-I"].difference == 0.0
    assert by_grade["S-I"].direction == "unchanged"
    assert by_grade["S-II"].difference == 2.0
    assert by_grade["S-II"].direction == "up"


def test_incomplete_latest_grades_raises_error() -> None:
    html = """
    <article>
      <h2>Date: 13.12.2026</h2>
      <p>1X-285.00<br/>4 -275.00<br/>5 -270.00</p>
      <h2>Date: 12.12.2026</h2>
      <p>1X-283.00<br/>4 -273.00<br/>5 -268.00<br/>Lot-255.00<br/>S-I -173.00<br/>S-II -163.00</p>
    </article>
    """
    with pytest.raises(IncompleteDataError, match="missing grades Lot, S-I, S-II"):
        parse_rubber_prices_html(html)


def test_invalid_zero_price_raises_error() -> None:
    html = """
    <article>
      <h2>Date: 13.12.2026</h2>
      <p>1X-0.00<br/>4 -275.00<br/>5 -270.00<br/>Lot-255.00<br/>S-I -173.00<br/>S-II -163.00</p>
    </article>
    """
    with pytest.raises(IncompleteDataError):
        parse_rubber_prices_html(html)


def test_empty_or_changed_html_raises_error() -> None:
    with pytest.raises(IncompleteDataError):
        parse_rubber_prices_html("")
    with pytest.raises(IncompleteDataError):
        parse_rubber_prices_html("<html><body><article><p>Maintenance</p></article></body></html>")


def test_network_failures_handled_safely() -> None:
    mock_session = MagicMock()
    mock_response = MagicMock(status_code=503, text="Service Unavailable")
    mock_session.get.return_value = mock_response

    with pytest.raises(NetworkFetchError, match="HTTP 503"):
        scrape_latest_prices(session=mock_session)

    mock_session.get.side_effect = requests.Timeout("timed out")
    with pytest.raises(NetworkFetchError, match="Network error"):
        scrape_latest_prices(session=mock_session)

"""Tests for PingWA notification formatting, headers, and error handling."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import PINGWA_MAX_TEXT_LENGTH, TARGET_URL
from notifier import (
    NotificationAuthError,
    NotificationError,
    QuotaExceededError,
    fetch_provider_quota,
    format_price_message,
    make_price_idempotency_key,
    send_notification,
)
from scraper import DailyPriceRecord, ScrapeResult, compare_prices


def test_format_price_message_with_coloured_indicators_and_within_limit() -> None:
    latest = DailyPriceRecord(
        date="2026-12-13",
        raw_date="13.12.2026",
        prices={
            "1X": 285.0,
            "4": 272.0,
            "5": 270.0,
            "Lot": 255.0,
            "S-I": 172.0,
            "S-II": 164.0,
        },
    )
    previous = DailyPriceRecord(
        date="2026-12-12",
        raw_date="12.12.2026",
        prices={
            "1X": 283.0,
            "4": 273.0,
            "5": 268.0,
            "Lot": 255.0,
            "S-I": 173.0,
            "S-II": 163.0,
        },
    )
    scrape_res = ScrapeResult(
        latest=latest,
        previous=previous,
        comparisons=compare_prices(latest, previous),
    )

    msg = format_price_message(scrape_res)
    expected = (
        "*Date: 13.12.2026*\n\n"
        "🟢 *1X-285.00 (+2.00)*\n\n"
        "🔴 *4 -272.00 (-1.00)*\n\n"
        "🟢 *5 -270.00 (+2.00)*\n\n"
        "⚪ *Lot-255.00*\n\n"
        "🔴 *S-I -172.00 (-1.00)*\n\n"
        "🟢 *S-II -164.00 (+1.00)*"
    )

    assert msg == expected
    assert "Prev" not in msg
    assert "Summary" not in msg
    assert TARGET_URL not in msg
    assert 1 <= len(msg) <= PINGWA_MAX_TEXT_LENGTH


def test_format_price_message_without_previous_prices() -> None:
    latest = DailyPriceRecord(
        date="2026-12-13",
        raw_date="13.12.2026",
        prices={
            "1X": 285.0,
            "4": 272.0,
            "5": 270.0,
            "Lot": 255.0,
            "S-I": 172.0,
            "S-II": 164.0,
        },
    )
    scrape_res = ScrapeResult(
        latest=latest,
        previous=None,
        comparisons=compare_prices(latest, None),
    )

    msg = format_price_message(scrape_res)
    expected = (
        "*Date: 13.12.2026*\n\n"
        "*1X-285.00*\n\n"
        "*4 -272.00*\n\n"
        "*5 -270.00*\n\n"
        "*Lot-255.00*\n\n"
        "*S-I -172.00*\n\n"
        "*S-II -164.00*"
    )
    assert msg == expected
    for indicator in ("🟢", "🔴", "⚪"):
        assert indicator not in msg


def test_deterministic_idempotency_key() -> None:
    assert make_price_idempotency_key("2026-12-12") == make_price_idempotency_key("2026-12-12")
    assert make_price_idempotency_key("2026-12-12") != make_price_idempotency_key("2026-12-13")


def test_send_notification_success() -> None:
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=202)
    mock_resp.json.return_value = {
        "id": "msg_123",
        "billing_class": "window_free",
        "status": "queued",
    }
    mock_session.post.return_value = mock_resp

    receipt = send_notification(
        "Ujire Rubber Price Update test",
        api_key="pw_secret_key",
        idempotency_key="ujire-rubber-price-2026-12-12",
        session=mock_session,
    )

    assert receipt.message_id == "msg_123"
    assert receipt.status == "queued"
    assert receipt.idempotency_key == "ujire-rubber-price-2026-12-12"

    _, kwargs = mock_session.post.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer pw_secret_key"
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["headers"]["Idempotency-Key"] == "ujire-rubber-price-2026-12-12"
    assert kwargs["json"] == {"text": "Ujire Rubber Price Update test"}


@pytest.mark.parametrize(
    ("status_code", "error_code", "exc_cls"),
    [
        (401, "unauthorized", NotificationAuthError),
        (403, "notifications_stopped", NotificationAuthError),
        (402, "quota_exceeded", QuotaExceededError),
        (429, "daily_cap_reached", QuotaExceededError),
        (429, "account_paused", QuotaExceededError),
        (429, "duplicate_message", QuotaExceededError),
        (500, "internal_error", NotificationError),
    ],
)
def test_send_notification_error_responses(
    status_code: int, error_code: str, exc_cls: type[Exception]
) -> None:
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=status_code, reason="Error")
    mock_resp.json.return_value = {"error": error_code, "message": "failed"}
    mock_session.post.return_value = mock_resp

    with pytest.raises(exc_cls):
        send_notification(
            "hello",
            api_key="pw_secret_key",
            idempotency_key="k1",
            session=mock_session,
        )


def test_send_notification_rejects_oversized_text() -> None:
    with pytest.raises(ValueError, match="exceeds PingWA limit"):
        send_notification(
            "x" * (PINGWA_MAX_TEXT_LENGTH + 1),
            api_key="pw_secret_key",
            idempotency_key="k1",
        )


def test_send_notification_network_exception() -> None:
    mock_session = MagicMock()
    mock_session.post.side_effect = requests.ConnectionError("connection reset")

    with pytest.raises(NotificationError, match="Network error"):
        send_notification(
            "hello",
            api_key="pw_secret_key",
            idempotency_key="k1",
            session=mock_session,
        )


def test_fetch_provider_quota() -> None:
    mock_session = MagicMock()
    mock_resp = MagicMock(status_code=200)
    mock_resp.json.return_value = {
        "active": True,
        "paused_until": None,
        "usage": {
            "paid_used": 4,
            "paid_quota": 25,
            "daily_cap": 20,
            "sent_today": 1,
        },
        "entitlements": {"monthly_quota": 30},
    }
    mock_session.get.return_value = mock_resp

    quota = fetch_provider_quota("pw_secret_key", session=mock_session)
    assert quota.active is True
    assert quota.paid_used == 4
    assert quota.paid_quota == 25
    assert quota.daily_cap == 20
    assert quota.sent_today == 1

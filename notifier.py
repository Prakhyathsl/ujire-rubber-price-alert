"""PingWA WhatsApp notification client and message formatter."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from config import (
    DEFAULT_REQUEST_TIMEOUT,
    PINGWA_MAX_TEXT_LENGTH,
    PINGWA_ME_URL,
    PINGWA_NOTIFY_URL,
    RUBBER_GRADES,
    TARGET_URL,
)
from scraper import GradeComparison, ScrapeResult, compare_prices

logger = logging.getLogger(__name__)


class NotificationError(Exception):
    """Base error raised when sending a PingWA notification fails."""


class NotificationAuthError(NotificationError):
    """Raised when PingWA rejects the API key or permissions."""


class QuotaExceededError(NotificationError):
    """Raised when PingWA reports monthly quota, daily cap, or pause limits."""


@dataclass(frozen=True)
class ProviderQuota:
    """Account quota and usage metadata returned by PingWA GET /v1/me."""

    active: bool
    paused_until: str | None
    paid_used: int
    paid_quota: int | None
    daily_cap: int | None
    sent_today: int


@dataclass(frozen=True)
class NotificationReceipt:
    """Result returned after PingWA accepts a notification."""

    message_id: str | None
    status: str
    billing_class: str | None
    idempotency_key: str
    suppressed: bool = False


def make_price_idempotency_key(publication_date: str) -> str:
    """Build a deterministic PingWA Idempotency-Key for a publication date."""
    clean_date = publication_date.strip()
    return f"ujire-rubber-price-{clean_date}"


_GRADE_PREFIXES: dict[str, str] = {
    "1X": "1X-",
    "4": "4 -",
    "5": "5 -",
    "Lot": "Lot-",
    "S-I": "S-I -",
    "S-II": "S-II -",
}


def _format_display_date(iso_date: str) -> str:
    """Convert YYYY-MM-DD into DD.MM.YYYY format."""
    try:
        parsed = datetime.strptime(iso_date, "%Y-%m-%d")
        return parsed.strftime("%d.%m.%Y")
    except ValueError:
        return iso_date


def _format_grade_line(
    grade: str,
    current_price: float,
    comp: GradeComparison | None,
) -> str:
    """Format a grade line with colour indicator and signed delta when prior data exists."""
    prefix = _GRADE_PREFIXES[grade]
    if comp is None or comp.previous_price is None or comp.difference is None:
        return f"*{prefix}{current_price:.2f}*"

    if comp.difference > 0:
        return f"🟢 *{prefix}{current_price:.2f} ({comp.difference:+.2f})*"
    if comp.difference < 0:
        return f"🔴 *{prefix}{current_price:.2f} ({comp.difference:+.2f})*"
    return f"⚪ *{prefix}{current_price:.2f}*"


def format_price_message(
    result: ScrapeResult,
    *,
    source_url: str = TARGET_URL,
    max_length: int = PINGWA_MAX_TEXT_LENGTH,
) -> str:
    """Format the daily Ujire rubber price WhatsApp message with change indicators."""
    _ = source_url  # Retained for caller compatibility; links are omitted by design.
    display_date = _format_display_date(result.latest.date)
    comparisons = result.comparisons or compare_prices(result.latest, result.previous)
    by_grade = {comp.grade: comp for comp in comparisons}

    sections = [f"*Date: {display_date}*"]
    for grade in RUBBER_GRADES:
        price = result.latest.prices[grade]
        sections.append(_format_grade_line(grade, price, by_grade.get(grade)))

    message = "\n\n".join(sections)
    if len(message) > max_length:
        raise ValueError(
            f"Formatted message length ({len(message)}) exceeds limit ({max_length})."
        )
    return message


def format_test_message(used_this_month: int, monthly_limit: int) -> str:
    """Format a concise manual test WhatsApp message."""
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        "*Ujire Rubber Price Update - Test Notification*\n"
        f"Time: {now_utc}\n"
        f"Monthly quota used before this test: {used_this_month}/{monthly_limit}\n"
        "PingWA integration is active and configured properly.\n"
        f"Source: {TARGET_URL}"
    )


def _extract_error_details(response: requests.Response) -> tuple[str, str]:
    """Safely extract PingWA JSON error code and human-readable message."""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err_code = str(payload.get("error") or f"http_{response.status_code}")
            err_msg = str(payload.get("message") or response.reason or "Unknown error")
            return err_code, err_msg
    except ValueError:
        pass
    return f"http_{response.status_code}", (response.text or "").strip()[:200]


def fetch_provider_quota(
    api_key: str,
    *,
    me_url: str = PINGWA_ME_URL,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    session: requests.Session | None = None,
) -> ProviderQuota:
    """Fetch current account quota and usage from PingWA GET /v1/me."""
    if not api_key:
        raise NotificationAuthError("PINGWA_API_KEY is missing.")

    client = session or requests
    try:
        response = client.get(
            me_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise NotificationError(f"Failed to check PingWA account quota: {exc}") from exc

    if response.status_code in (401, 403):
        code, msg = _extract_error_details(response)
        raise NotificationAuthError(f"PingWA authentication/scope error ({code}): {msg}")

    if response.status_code != 200:
        code, msg = _extract_error_details(response)
        raise NotificationError(f"PingWA /v1/me failed ({code}): {msg}")

    try:
        data = response.json()
    except ValueError as exc:
        raise NotificationError("Invalid JSON response from PingWA /v1/me.") from exc

    usage = data.get("usage") or {}
    entitlements = data.get("entitlements") or {}
    paid_quota = usage.get("paid_quota")
    if paid_quota is None:
        paid_quota = entitlements.get("monthly_quota")

    return ProviderQuota(
        active=bool(data.get("active", True)),
        paused_until=data.get("paused_until"),
        paid_used=int(usage.get("paid_used") or 0),
        paid_quota=int(paid_quota) if paid_quota is not None else None,
        daily_cap=int(usage["daily_cap"]) if usage.get("daily_cap") is not None else None,
        sent_today=int(usage.get("sent_today") or 0),
    )


def send_notification(
    text: str,
    *,
    api_key: str,
    idempotency_key: str,
    notify_url: str = PINGWA_NOTIFY_URL,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
    session: requests.Session | None = None,
) -> NotificationReceipt:
    """Send a WhatsApp notification via PingWA POST /v1/notify."""
    if not api_key:
        raise NotificationAuthError("PINGWA_API_KEY is missing.")

    clean_text = text.strip()
    if not clean_text:
        raise ValueError("Notification text must not be empty.")
    if len(clean_text) > PINGWA_MAX_TEXT_LENGTH:
        raise ValueError(
            f"Notification text length ({len(clean_text)}) exceeds PingWA limit "
            f"of {PINGWA_MAX_TEXT_LENGTH} characters."
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Idempotency-Key": idempotency_key,
    }
    payload = {"text": clean_text}

    client = session or requests
    try:
        response = client.post(
            notify_url,
            headers=headers,
            json=payload,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise NotificationError(f"Network error calling PingWA /v1/notify: {exc}") from exc

    if response.status_code in (200, 201, 202):
        try:
            body = response.json()
        except ValueError:
            body = {}
        return NotificationReceipt(
            message_id=body.get("id") or body.get("message_id"),
            status=str(body.get("status") or "accepted"),
            billing_class=body.get("billing_class"),
            idempotency_key=idempotency_key,
            suppressed=bool(body.get("suppressed", False)),
        )

    code, msg = _extract_error_details(response)
    if response.status_code in (401, 403):
        raise NotificationAuthError(f"PingWA rejected request ({code}): {msg}")
    if response.status_code == 402 or code in {
        "quota_exceeded",
        "daily_cap_reached",
        "account_paused",
    }:
        raise QuotaExceededError(f"PingWA quota/limit reached ({code}): {msg}")
    if response.status_code == 429:
        raise QuotaExceededError(f"PingWA rate/duplicate limit ({code}): {msg}")
    raise NotificationError(
        f"PingWA /v1/notify error HTTP {response.status_code} ({code}): {msg}"
    )

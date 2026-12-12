"""Main orchestration CLI for the Ujire Rubber Price WhatsApp Notification System."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import RUBBER_GRADES, Settings
from notifier import (
    NotificationAuthError,
    NotificationError,
    ProviderQuota,
    QuotaExceededError,
    fetch_provider_quota,
    format_price_message,
    format_test_message,
    make_price_idempotency_key,
    send_notification,
)
from scraper import (
    DailyPriceRecord,
    ScrapeResult,
    ScraperError,
    compare_prices,
    scrape_latest_prices,
)

logger = logging.getLogger(__name__)


class StateError(Exception):
    """Raised when persistent state or history files are unreadable or corrupt."""


@dataclass(frozen=True)
class MonitorResult:
    """Outcome summary returned by monitor execution modes."""

    status: str
    exit_code: int
    notified: bool
    publication_date: str | None = None
    message_id: str | None = None
    detail: str = ""


def utc_now_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    dt = now or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_month_key(now: datetime | None = None) -> str:
    """Return UTC YYYY-MM key matching PingWA monthly quota reset."""
    dt = now or datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


def default_state() -> dict[str, Any]:
    """Return an empty initial state dictionary."""
    return {
        "last_notified_date": None,
        "last_notified_at": None,
        "last_message_id": None,
        "last_test_notified_at": None,
        "monthly_counts": {},
    }


def load_state(path: Path) -> dict[str, Any]:
    """Load state.json safely, raising StateError on malformed JSON."""
    if not path.exists():
        return default_state()
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else default_state()
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"Failed to read state file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise StateError(f"State file {path} must contain a JSON object.")

    merged = default_state()
    merged.update(data)
    if not isinstance(merged.get("monthly_counts"), dict):
        raise StateError(f"State file {path} has invalid 'monthly_counts' field.")
    return merged


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with UTF-8 encoding and trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Persist state dictionary to state.json."""
    _atomic_write_json(path, state)


def load_history(path: Path) -> dict[str, Any]:
    """Load history.json safely."""
    if not path.exists():
        return {"records": []}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {"records": []}
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"Failed to read history file {path}: {exc}") from exc

    if not isinstance(data, dict) or not isinstance(data.get("records"), list):
        raise StateError(f"History file {path} must contain a 'records' list.")
    return data


def save_history(path: Path, history: dict[str, Any]) -> None:
    """Persist history dictionary to history.json."""
    _atomic_write_json(path, history)


def upsert_history_records(
    history: dict[str, Any],
    records: list[DailyPriceRecord],
) -> dict[str, Any]:
    """Insert or update price records in history, sorted newest-first."""
    by_date: dict[str, dict[str, Any]] = {}
    for item in history.get("records", []):
        if isinstance(item, dict) and isinstance(item.get("date"), str):
            by_date[item["date"]] = item

    for record in records:
        by_date[record.date] = record.to_dict()

    sorted_records = [by_date[d] for d in sorted(by_date.keys(), reverse=True)]
    return {"records": sorted_records}


def _find_previous_in_history(
    history: dict[str, Any],
    latest_date: str,
) -> DailyPriceRecord | None:
    """Find the most recent valid historical record strictly older than latest_date."""
    candidates = [
        item
        for item in history.get("records", [])
        if isinstance(item, dict)
        and isinstance(item.get("date"), str)
        and item["date"] < latest_date
        and isinstance(item.get("prices"), dict)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda r: r["date"], reverse=True)
    best = candidates[0]
    prices = best["prices"]
    if not all(grade in prices for grade in RUBBER_GRADES):
        return None
    return DailyPriceRecord(
        date=best["date"],
        raw_date=str(best.get("raw_date") or best["date"]),
        prices={grade: float(prices[grade]) for grade in RUBBER_GRADES},
    )


def _with_history_fallback(
    scrape_result: ScrapeResult,
    history: dict[str, Any],
) -> ScrapeResult:
    """Populate previous record from history.json if website only had one entry."""
    if scrape_result.previous is not None:
        return scrape_result
    fallback_prev = _find_previous_in_history(history, scrape_result.latest.date)
    if fallback_prev is None:
        return scrape_result
    return ScrapeResult(
        latest=scrape_result.latest,
        previous=fallback_prev,
        comparisons=compare_prices(scrape_result.latest, fallback_prev),
    )


def _check_quota_before_send(
    settings: Settings,
    state: dict[str, Any],
    month_key: str,
    *,
    check_provider: bool = True,
) -> tuple[bool, int, int, str]:
    """Verify local monthly cap and provider quota before calling /v1/notify.

    Returns (allowed, local_used, effective_limit, reason).
    """
    local_used = int(state.get("monthly_counts", {}).get(month_key, 0))
    effective_limit = settings.monthly_limit

    if local_used >= effective_limit:
        return (
            False,
            local_used,
            effective_limit,
            f"Local monthly limit reached ({local_used}/{effective_limit} for {month_key}).",
        )

    if not check_provider:
        return True, local_used, effective_limit, ""

    quota: ProviderQuota | None = None
    try:
        quota = fetch_provider_quota(
            settings.pingwa_api_key,
            me_url=settings.pingwa_me_url,
            timeout=settings.request_timeout,
        )
    except NotificationAuthError:
        raise
    except NotificationError as exc:
        logger.warning("Could not pre-check PingWA /v1/me quota: %s", exc)
        return True, local_used, effective_limit, ""

    if not quota.active:
        return False, local_used, effective_limit, "PingWA account is inactive."

    if quota.paused_until:
        return (
            False,
            local_used,
            effective_limit,
            f"PingWA account is paused until {quota.paused_until}.",
        )

    if quota.paid_quota is not None:
        effective_limit = min(settings.monthly_limit, quota.paid_quota)
        if quota.paid_used >= quota.paid_quota:
            return (
                False,
                local_used,
                effective_limit,
                f"PingWA monthly quota exhausted ({quota.paid_used}/{quota.paid_quota}).",
            )
        if local_used >= effective_limit:
            return (
                False,
                local_used,
                effective_limit,
                f"Effective monthly limit reached ({local_used}/{effective_limit}).",
            )

    if quota.daily_cap is not None and quota.sent_today >= quota.daily_cap:
        return (
            False,
            local_used,
            effective_limit,
            f"PingWA daily cap reached ({quota.sent_today}/{quota.daily_cap}).",
        )

    return True, local_used, effective_limit, ""


def run_dry_run(settings: Settings, *, now: datetime | None = None) -> MonitorResult:
    """Scrape prices and display comparison + formatted message without sending."""
    state = load_state(settings.state_file)
    history = load_history(settings.history_file)
    result = _with_history_fallback(
        scrape_latest_prices(
            settings.target_url,
            timeout=settings.request_timeout,
            user_agent=settings.user_agent,
        ),
        history,
    )

    message = format_price_message(result, source_url=settings.target_url)
    month_key = get_month_key(now)
    local_used = int(state.get("monthly_counts", {}).get(month_key, 0))
    last_notified = state.get("last_notified_date")
    would_skip_duplicate = (
        isinstance(last_notified, str) and result.latest.date <= last_notified
    )

    print("=== Ujire Rubber Price Monitor (DRY RUN) ===")
    print(f"Latest Date   : {result.latest.date} (raw: {result.latest.raw_date})")
    print(
        f"Previous Date : {result.previous.date if result.previous else 'None'}"
    )
    print(f"Last Notified : {last_notified or 'None'}")
    print(f"Monthly Usage : {local_used}/{settings.monthly_limit} ({month_key})")
    print(
        f"Action        : {'SKIP (already notified)' if would_skip_duplicate else 'WOULD SEND'}"
    )
    print("\nExtracted Grades:")
    for comp in result.comparisons:
        prev_str = f"₹{comp.previous_price:.2f}" if comp.previous_price is not None else "N/A"
        diff_str = f"{comp.difference:+.2f}" if comp.difference is not None else "N/A"
        print(
            f"  {comp.grade:<4} : ₹{comp.current_price:.2f} "
            f"(prev {prev_str}, diff {diff_str}, {comp.direction})"
        )
    print(f"\nFormatted WhatsApp Message ({len(message)}/1024 chars):\n")
    print(message)

    return MonitorResult(
        status="dry_run",
        exit_code=0,
        notified=False,
        publication_date=result.latest.date,
        detail="Dry run completed without sending notification.",
    )


def run_test_notify(
    settings: Settings,
    *,
    now: datetime | None = None,
    check_provider_quota: bool = True,
) -> MonitorResult:
    """Send exactly one manual test WhatsApp message and count against monthly quota."""
    if not settings.pingwa_api_key:
        logger.error("PINGWA_API_KEY is required for --test-notify.")
        return MonitorResult(
            status="auth_error",
            exit_code=1,
            notified=False,
            detail="PINGWA_API_KEY environment variable is not set.",
        )

    state = load_state(settings.state_file)
    month_key = get_month_key(now)

    try:
        allowed, local_used, effective_limit, reason = _check_quota_before_send(
            settings,
            state,
            month_key,
            check_provider=check_provider_quota,
        )
    except NotificationAuthError as exc:
        logger.error("PingWA authentication failed: %s", exc)
        return MonitorResult(
            status="auth_error",
            exit_code=1,
            notified=False,
            detail=str(exc),
        )

    if not allowed:
        logger.warning("Cannot send test notification: %s", reason)
        return MonitorResult(
            status="quota_exceeded",
            exit_code=0,
            notified=False,
            detail=reason,
        )

    text = format_test_message(local_used, effective_limit)
    idempotency_key = f"ujire-rubber-test-{uuid.uuid4()}"

    try:
        receipt = send_notification(
            text,
            api_key=settings.pingwa_api_key,
            idempotency_key=idempotency_key,
            notify_url=settings.pingwa_notify_url,
            timeout=settings.request_timeout,
        )
    except QuotaExceededError as exc:
        logger.warning("PingWA quota/limit reached during test notification: %s", exc)
        return MonitorResult(
            status="quota_exceeded",
            exit_code=0,
            notified=False,
            detail=str(exc),
        )
    except NotificationError as exc:
        logger.error("Failed to send test notification: %s", exc)
        return MonitorResult(
            status="notification_error",
            exit_code=1,
            notified=False,
            detail=str(exc),
        )

    state.setdefault("monthly_counts", {})[month_key] = local_used + 1
    state["last_test_notified_at"] = utc_now_iso(now)
    state["last_message_id"] = receipt.message_id
    save_state(settings.state_file, state)

    logger.info(
        "Test notification accepted by PingWA (id=%s, monthly_count=%d/%d).",
        receipt.message_id,
        local_used + 1,
        effective_limit,
    )
    return MonitorResult(
        status="test_notified",
        exit_code=0,
        notified=True,
        message_id=receipt.message_id,
        detail="Test notification sent and quota state updated.",
    )


def run_monitor(
    settings: Settings,
    *,
    now: datetime | None = None,
    check_provider_quota: bool = True,
) -> MonitorResult:
    """Run one complete check-scrape-compare-notify cycle."""
    try:
        state = load_state(settings.state_file)
        history = load_history(settings.history_file)
    except StateError as exc:
        logger.error("Persistent state error: %s", exc)
        return MonitorResult(
            status="state_error",
            exit_code=1,
            notified=False,
            detail=str(exc),
        )

    try:
        scrape_result = scrape_latest_prices(
            settings.target_url,
            timeout=settings.request_timeout,
            user_agent=settings.user_agent,
        )
    except ScraperError as exc:
        logger.error("Scraping failed safely without sending notification: %s", exc)
        return MonitorResult(
            status="scrape_error",
            exit_code=1,
            notified=False,
            detail=str(exc),
        )

    scrape_result = _with_history_fallback(scrape_result, history)
    latest_date = scrape_result.latest.date
    last_notified_date = state.get("last_notified_date")

    if isinstance(last_notified_date, str) and latest_date <= last_notified_date:
        logger.info(
            "Publication date %s already notified (last_notified_date=%s). Skipping.",
            latest_date,
            last_notified_date,
        )
        return MonitorResult(
            status="duplicate_skipped",
            exit_code=0,
            notified=False,
            publication_date=latest_date,
            detail=f"Already notified for {latest_date}.",
        )

    if not settings.pingwa_api_key:
        logger.error("PINGWA_API_KEY environment variable is not set.")
        return MonitorResult(
            status="auth_error",
            exit_code=1,
            notified=False,
            publication_date=latest_date,
            detail="PINGWA_API_KEY is missing.",
        )

    month_key = get_month_key(now)
    try:
        allowed, local_used, effective_limit, reason = _check_quota_before_send(
            settings,
            state,
            month_key,
            check_provider=check_provider_quota,
        )
    except NotificationAuthError as exc:
        logger.error("PingWA authentication error: %s", exc)
        return MonitorResult(
            status="auth_error",
            exit_code=1,
            notified=False,
            publication_date=latest_date,
            detail=str(exc),
        )

    if not allowed:
        logger.warning("Notification blocked by quota/limit for %s: %s", latest_date, reason)
        return MonitorResult(
            status="quota_exceeded",
            exit_code=0,
            notified=False,
            publication_date=latest_date,
            detail=reason,
        )

    message = format_price_message(scrape_result, source_url=settings.target_url)
    idempotency_key = make_price_idempotency_key(latest_date)

    try:
        receipt = send_notification(
            message,
            api_key=settings.pingwa_api_key,
            idempotency_key=idempotency_key,
            notify_url=settings.pingwa_notify_url,
            timeout=settings.request_timeout,
        )
    except QuotaExceededError as exc:
        logger.warning(
            "PingWA quota/rate limit hit for %s; state not modified: %s",
            latest_date,
            exc,
        )
        return MonitorResult(
            status="quota_exceeded",
            exit_code=0,
            notified=False,
            publication_date=latest_date,
            detail=str(exc),
        )
    except NotificationAuthError as exc:
        logger.error("PingWA authentication failed: %s", exc)
        return MonitorResult(
            status="auth_error",
            exit_code=1,
            notified=False,
            publication_date=latest_date,
            detail=str(exc),
        )
    except NotificationError as exc:
        logger.error("PingWA notification failed for %s: %s", latest_date, exc)
        return MonitorResult(
            status="notification_error",
            exit_code=1,
            notified=False,
            publication_date=latest_date,
            detail=str(exc),
        )

    # Persist state and history ONLY after successful API acceptance.
    records_to_save = [scrape_result.latest]
    if scrape_result.previous is not None:
        records_to_save.append(scrape_result.previous)

    updated_history = upsert_history_records(history, records_to_save)
    save_history(settings.history_file, updated_history)

    state["last_notified_date"] = latest_date
    state["last_notified_at"] = utc_now_iso(now)
    state["last_message_id"] = receipt.message_id
    state.setdefault("monthly_counts", {})[month_key] = local_used + 1
    save_state(settings.state_file, state)

    logger.info(
        "Notification sent for %s (id=%s, status=%s, monthly_count=%d/%d).",
        latest_date,
        receipt.message_id,
        receipt.status,
        local_used + 1,
        effective_limit,
    )
    return MonitorResult(
        status="notified",
        exit_code=0,
        notified=True,
        publication_date=latest_date,
        message_id=receipt.message_id,
        detail=f"Notification accepted for {latest_date}.",
    )


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Automated Ujire Rubber Price WhatsApp Monitor"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Scrape and print prices + WhatsApp preview without sending or saving state.",
    )
    mode_group.add_argument(
        "--test-notify",
        action="store_true",
        help="Send a single manual test WhatsApp message (counts toward monthly quota).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=args.verbose)

    settings = Settings.from_env()
    try:
        if args.dry_run:
            result = run_dry_run(settings)
        elif args.test_notify:
            result = run_test_notify(settings)
        else:
            result = run_monitor(settings)
    except (ScraperError, StateError) as exc:
        logger.error("Execution halted: %s", exc)
        return 1

    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())

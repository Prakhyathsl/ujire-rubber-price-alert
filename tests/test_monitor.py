"""Integration tests for monitor orchestration, duplicate prevention, limits, and state."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Settings
from monitor import (
    load_history,
    load_state,
    run_dry_run,
    run_monitor,
    run_test_notify,
    save_state,
)
from notifier import NotificationReceipt, ProviderQuota, QuotaExceededError
from scraper import DailyPriceRecord, NetworkFetchError, ScrapeResult, compare_prices


def _make_scrape_result(
    latest_date: str = "2026-12-12",
    prev_date: str = "2026-12-11",
    *,
    unchanged: bool = False,
) -> ScrapeResult:
    prev_prices = {
        "1X": 284.0,
        "4": 274.0,
        "5": 269.0,
        "Lot": 256.0,
        "S-I": 174.0,
        "S-II": 164.0,
    }
    latest_prices = (
        dict(prev_prices)
        if unchanged
        else {
            "1X": 283.0,
            "4": 273.0,
            "5": 268.0,
            "Lot": 255.0,
            "S-I": 173.0,
            "S-II": 163.0,
        }
    )
    latest = DailyPriceRecord(date=latest_date, raw_date=latest_date, prices=latest_prices)
    previous = DailyPriceRecord(date=prev_date, raw_date=prev_date, prices=prev_prices)
    return ScrapeResult(
        latest=latest,
        previous=previous,
        comparisons=compare_prices(latest, previous),
    )


def _settings(tmp_path: Path, *, limit: int = 30, api_key: str = "pw_test_key") -> Settings:
    return Settings(
        pingwa_api_key=api_key,
        monthly_limit=limit,
        state_file=tmp_path / "state.json",
        history_file=tmp_path / "history.json",
    )


def test_successful_notification_and_duplicate_prevention(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    now = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    scrape_res = _make_scrape_result()
    receipt = NotificationReceipt(
        message_id="msg_001",
        status="queued",
        billing_class="window_free",
        idempotency_key="ujire-rubber-price-2026-12-12",
    )
    quota = ProviderQuota(
        active=True,
        paused_until=None,
        paid_used=0,
        paid_quota=30,
        daily_cap=20,
        sent_today=0,
    )

    with (
        patch("monitor.scrape_latest_prices", return_value=scrape_res),
        patch("monitor.fetch_provider_quota", return_value=quota),
        patch("monitor.send_notification", return_value=receipt) as mock_send,
    ):
        first = run_monitor(cfg, now=now)
        assert first.status == "notified"
        assert first.notified is True
        assert first.exit_code == 0
        assert mock_send.call_count == 1
        assert (
            mock_send.call_args.kwargs["idempotency_key"]
            == "ujire-rubber-price-2026-12-12"
        )

        # Second run on the same date must skip without sending.
        second = run_monitor(cfg, now=now)
        assert second.status == "duplicate_skipped"
        assert second.notified is False
        assert second.exit_code == 0
        assert mock_send.call_count == 1

    state = load_state(cfg.state_file)
    assert state["last_notified_date"] == "2026-12-12"
    assert state["last_message_id"] == "msg_001"
    assert state["monthly_counts"]["2026-12"] == 1

    history = load_history(cfg.history_file)
    assert [r["date"] for r in history["records"]] == ["2026-12-12", "2026-12-11"]


def test_unchanged_prices_on_new_date_still_notifies_once(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    save_state(
        cfg.state_file,
        {
            "last_notified_date": "2026-12-11",
            "last_notified_at": "2026-12-11T09:00:00Z",
            "last_message_id": "msg_prev",
            "last_test_notified_at": None,
            "monthly_counts": {"2026-12": 1},
        },
    )
    now = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
    unchanged_res = _make_scrape_result("2026-12-12", "2026-12-11", unchanged=True)
    receipt = NotificationReceipt(
        message_id="msg_002",
        status="queued",
        billing_class="window_free",
        idempotency_key="ujire-rubber-price-2026-12-12",
    )

    with (
        patch("monitor.scrape_latest_prices", return_value=unchanged_res),
        patch("monitor.send_notification", return_value=receipt) as mock_send,
    ):
        res = run_monitor(cfg, now=now, check_provider_quota=False)
        assert res.status == "notified"
        assert res.notified is True
        assert mock_send.call_count == 1
        sent_msg = mock_send.call_args.args[0]
        assert sent_msg.startswith("*Date: 12.12.2026*")
        assert "⚪ *1X-284.00*" in sent_msg

    assert load_state(cfg.state_file)["last_notified_date"] == "2026-12-12"
    assert load_state(cfg.state_file)["monthly_counts"]["2026-12"] == 2


def test_pingwa_failure_does_not_update_state(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    now = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    scrape_res = _make_scrape_result()

    with (
        patch("monitor.scrape_latest_prices", return_value=scrape_res),
        patch(
            "monitor.send_notification",
            side_effect=QuotaExceededError("402 quota_exceeded"),
        ),
    ):
        res = run_monitor(cfg, now=now, check_provider_quota=False)
        assert res.status == "quota_exceeded"
        assert res.notified is False
        assert res.exit_code == 0

    assert not cfg.state_file.exists()
    assert not cfg.history_file.exists()


def test_scrape_failure_never_sends_notification(tmp_path: Path) -> None:
    cfg = _settings(tmp_path)
    with (
        patch("monitor.scrape_latest_prices", side_effect=NetworkFetchError("HTTP 502")),
        patch("monitor.send_notification") as mock_send,
    ):
        res = run_monitor(cfg)
        assert res.status == "scrape_error"
        assert res.notified is False
        assert res.exit_code == 1
        mock_send.assert_not_called()


def test_monthly_limit_and_lower_provider_quota_enforced(tmp_path: Path) -> None:
    now = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)

    # 1. Local monthly limit reached (30/30)
    cfg = _settings(tmp_path, limit=30)
    save_state(
        cfg.state_file,
        {
            "last_notified_date": "2026-12-11",
            "last_notified_at": None,
            "last_message_id": None,
            "last_test_notified_at": None,
            "monthly_counts": {"2026-12": 30},
        },
    )
    with (
        patch("monitor.scrape_latest_prices", return_value=_make_scrape_result()),
        patch("monitor.send_notification") as mock_send,
    ):
        res = run_monitor(cfg, now=now)
        assert res.status == "quota_exceeded"
        assert res.notified is False
        mock_send.assert_not_called()

    # 2. Lower provider quota (e.g. paid_quota=10, local=10) blocks send even if local limit is 30
    save_state(
        cfg.state_file,
        {
            "last_notified_date": "2026-12-11",
            "last_notified_at": None,
            "last_message_id": None,
            "last_test_notified_at": None,
            "monthly_counts": {"2026-12": 10},
        },
    )
    lower_quota = ProviderQuota(
        active=True,
        paused_until=None,
        paid_used=10,
        paid_quota=10,
        daily_cap=20,
        sent_today=1,
    )
    with (
        patch("monitor.scrape_latest_prices", return_value=_make_scrape_result()),
        patch("monitor.fetch_provider_quota", return_value=lower_quota),
        patch("monitor.send_notification") as mock_send,
    ):
        res = run_monitor(cfg, now=now)
        assert res.status == "quota_exceeded"
        assert res.notified is False
        mock_send.assert_not_called()


def test_dry_run_makes_no_api_calls_and_writes_no_state(tmp_path: Path, capsys) -> None:
    cfg = _settings(tmp_path, api_key="")
    with (
        patch("monitor.scrape_latest_prices", return_value=_make_scrape_result()),
        patch("monitor.send_notification") as mock_send,
    ):
        res = run_dry_run(cfg)
        assert res.status == "dry_run"
        assert res.exit_code == 0
        assert res.notified is False
        mock_send.assert_not_called()

    captured = capsys.readouterr().out
    assert "DRY RUN" in captured
    assert "*Date: 12.12.2026*" in captured
    assert "🔴 *1X-283.00 (-1.00)*" in captured
    assert "🔴 *S-II -163.00 (-1.00)*" in captured
    assert not cfg.state_file.exists()
    assert not cfg.history_file.exists()


def test_test_notify_counts_against_monthly_quota(tmp_path: Path) -> None:
    cfg = _settings(tmp_path, limit=2)
    now = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)
    receipt = NotificationReceipt(
        message_id="msg_test_1",
        status="queued",
        billing_class="window_free",
        idempotency_key="ujire-rubber-test-abc",
    )

    with patch("monitor.send_notification", return_value=receipt) as mock_send:
        r1 = run_test_notify(cfg, now=now, check_provider_quota=False)
        assert r1.status == "test_notified"
        assert r1.notified is True
        assert mock_send.call_count == 1

        r2 = run_test_notify(cfg, now=now, check_provider_quota=False)
        assert r2.status == "test_notified"
        assert mock_send.call_count == 2

        # Third test message in same month must be blocked by monthly limit=2.
        r3 = run_test_notify(cfg, now=now, check_provider_quota=False)
        assert r3.status == "quota_exceeded"
        assert r3.notified is False
        assert mock_send.call_count == 2

    state = load_state(cfg.state_file)
    assert state["monthly_counts"]["2026-12"] == 2
    assert state["last_notified_date"] is None


def test_monthly_limit_env_clamped_to_30(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MONTHLY_NOTIFICATION_LIMIT", "99")
    cfg = Settings.from_env(
        state_file=tmp_path / "state.json",
        history_file=tmp_path / "history.json",
    )
    assert cfg.monthly_limit == 30

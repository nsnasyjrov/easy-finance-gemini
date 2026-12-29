"""Regression tests for autonomous sync recovery and unified classification."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from pathlib import Path

from easy_finance.desktop.app import _scheduled_outcome
from easy_finance.desktop.bank_auth_notifications import (
    AuthNotificationPolicy,
    update_bank_auth_episode,
)
from easy_finance.desktop.sync_classification import (
    SyncOutcomeCategory,
    classify_sync_result,
)
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.sync_scheduler import (
    DEGRADED_RETRY_INTERVAL_SECONDS,
    RETRY_BACKOFF_SECONDS,
    AutonomousSyncScheduler,
    SyncMode,
)
from easy_finance.desktop.sync_summary import sync_notice, telegram_sync_notice


def _failed_capture(
    *,
    stop_reason: str = "browser_error",
    error_code: str | None = "browser_playwright_error",
    error_stage: str = "open_sync_login",
    browser_session_state: str = "closed",
    persistence_state: str = "saved",
    operations_response_state: str = "not_received",
    authorization_state: str = "not_checked",
) -> dict[str, object]:
    return {
        "status": "failed",
        "stop_reason": stop_reason,
        "last_error_code": error_code,
        "last_error_stage": error_stage,
        "accounts_response_received": False,
        "operations_response_received": operations_response_state == "received",
        "sync_lifecycle": {
            "authorization_state": authorization_state,
            "operations_navigation_state": "not_started",
            "operations_response_state": operations_response_state,
            "persistence_state": persistence_state,
            "browser_session_state": browser_session_state,
        },
    }


def _success_capture() -> dict[str, object]:
    return {
        "status": "success",
        "stop_reason": None,
        "accounts_response_received": True,
        "operations_response_received": True,
        "operations": 10,
        "operations_received_this_sync": 10,
        "identity_conflicts": 0,
        "sync_lifecycle": {
            "authorization_state": "authenticated",
            "operations_navigation_state": "reached",
            "operations_response_state": "received",
            "persistence_state": "saved",
            "browser_session_state": "closed",
        },
    }


def test_1_transient_firefox_error_retries_then_recovers() -> None:
    now = [1000.0]
    outcomes: list[bool | str] = [
        _scheduled_outcome(_failed_capture(error_code="browser_playwright_error")),
        _scheduled_outcome(_success_capture()),
    ]
    calls = 0

    def action() -> bool | str:
        nonlocal calls
        result = outcomes[calls]
        calls += 1
        return result

    scheduler = AutonomousSyncScheduler(
        sync_action=action,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
    scheduler.run_due(now=now[0])

    assert calls == 1
    assert scheduler.state == "waiting"
    assert scheduler.consecutive_failures == 1
    assert scheduler.next_scheduled_sync_at.timestamp() == now[0] + RETRY_BACKOFF_SECONDS[0]

    now[0] += RETRY_BACKOFF_SECONDS[0]
    scheduler.run_due(now=now[0])

    assert calls == 2
    assert scheduler.state == "idle"
    assert scheduler.consecutive_failures == 0
    assert scheduler.last_failure_reason is None


def test_2_navigation_and_data_timeouts_are_transient_retryable() -> None:
    nav_timeout = _failed_capture(
        stop_reason="browser_error",
        error_code="browser_timeout",
        error_stage="open_sync_login",
    )
    ops_timeout = _failed_capture(
        stop_reason="operations_response_timeout",
        error_code="operations_response_timeout",
        error_stage="operations_response_wait",
        authorization_state="authenticated",
    )
    for sample in (nav_timeout, ops_timeout):
        classified = classify_sync_result(sample)
        assert classified.category is SyncOutcomeCategory.TRANSIENT_TECHNICAL
        assert classified.retryable is True
        assert classified.user_action_required is False
        assert classified.failure_record_saved is True
        assert classified.financial_data_saved is False
        assert str(_scheduled_outcome(sample)).startswith("RETRY_TRANSIENT:")


def test_3_uncertain_auth_does_not_require_relogin_or_reminder() -> None:
    for code in (
        "authorization_timeout",
        "authorization_not_confirmed",
        "quick_login_form_not_detected",
        "t_id_form_not_ready",
    ):
        sample = _failed_capture(stop_reason=code, error_code=code)
        classified = classify_sync_result(sample)
        assert classified.category is SyncOutcomeCategory.AUTH_UNCERTAIN
        assert classified.user_action_required is False
        assert classified.retryable is True
        assert str(_scheduled_outcome(sample)) == f"RETRY_TRANSIENT:{code}"

        state: dict[str, object] = {}
        update_bank_auth_episode(state, sample, failed=True)
        assert state.get("bank_auth_episode") is None


def test_4_confirmed_session_expiry_stops_and_creates_episode() -> None:
    sample = _failed_capture(stop_reason="session_expired", error_code="session_expired")
    classified = classify_sync_result(sample)
    assert classified.category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED
    assert classified.user_action_required is True
    assert classified.retryable is False
    assert _scheduled_outcome(sample) == "AUTH_REQUIRED"

    state: dict[str, object] = {}
    update_bank_auth_episode(state, sample, failed=True)
    assert isinstance(state.get("bank_auth_episode"), str)


def test_5_invalid_credentials_stops_without_retries() -> None:
    sample = _failed_capture(stop_reason="invalid_credentials", error_code="invalid_credentials")
    assert classify_sync_result(sample).category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED
    assert _scheduled_outcome(sample) == "AUTH_REQUIRED"

    calls = 0

    def action() -> bool | str:
        nonlocal calls
        calls += 1
        return "AUTH_REQUIRED"

    scheduler = AutonomousSyncScheduler(
        sync_action=action,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
    )
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(0, UTC)
    scheduler.run_due(now=10.0)
    scheduler.run_due(now=10_000.0)
    assert scheduler.state == "AUTH_REQUIRED"
    assert calls == 1


def test_6_additional_verification_stops_auto_login_without_relogin_reminder() -> None:
    sample = _failed_capture(
        stop_reason="additional_verification_required",
        error_code="additional_verification_required",
    )
    classified = classify_sync_result(sample)
    assert classified.category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED
    assert classified.user_action_required is True
    assert _scheduled_outcome(sample) == "AUTH_REQUIRED"

    state: dict[str, object] = {}
    update_bank_auth_episode(state, sample, failed=True)
    assert state.get("bank_auth_episode") is None
    policy = AuthNotificationPolicy()
    assert policy.due(None, now=1.0, telegram_available=True) == (False, False)


def test_7_browser_close_failed_blocks_new_context_until_confirmed() -> None:
    sample = _failed_capture(
        stop_reason="browser_error",
        error_code="browser_playwright_error",
        browser_session_state="close_failed",
    )
    classified = classify_sync_result(sample)
    assert classified.browser_close_failed is True
    assert classified.scheduler_ready is False
    assert _scheduled_outcome(sample) == "BROWSER_CLOSE_FAILED"

    calls = 0

    def action() -> bool | str:
        nonlocal calls
        calls += 1
        return "BROWSER_CLOSE_FAILED"

    scheduler = AutonomousSyncScheduler(
        sync_action=action,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
    )
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(0, UTC)
    scheduler.run_due(now=10.0)
    assert scheduler.state == "blocked"
    assert scheduler.browser_close_blocked is True
    assert not scheduler.clear_blocked()
    assert not scheduler.request_sync(clear_blocked=True)
    assert scheduler.confirm_browser_closed()
    assert scheduler.state == "idle"
    assert calls == 1


def test_8_sqlite_commit_failure_is_critical_and_unconfirmed() -> None:
    sample = _failed_capture(
        stop_reason=None or "operations_not_captured",
        error_code="sqlite_commit_failed",
        persistence_state="failed",
        operations_response_state="received",
    )
    classified = classify_sync_result(sample)
    assert classified.category is SyncOutcomeCategory.CRITICAL
    assert classified.financial_data_saved is False
    assert classified.failure_record_saved is False
    assert classified.retryable is False
    assert _scheduled_outcome(sample) == "BLOCKED:sqlite_commit_failed"


def test_9_telegram_and_sync_notice_preserve_diagnostic_reason() -> None:
    sample = _failed_capture(error_code="browser_playwright_error")
    notice = sync_notice(sample)
    assert "Playwright" in notice
    assert "сохранена запись о сбое" in notice
    assert "не установлена" not in notice

    tg = telegram_sync_notice("failed", sample)
    assert "Playwright" in tg


def test_10_backoff_progression_and_degraded_mode() -> None:
    now = [1000.0]
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: "RETRY_TRANSIENT:browser_timeout",
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    expected_delays = [
        RETRY_BACKOFF_SECONDS[0],
        RETRY_BACKOFF_SECONDS[1],
        RETRY_BACKOFF_SECONDS[2],
        DEGRADED_RETRY_INTERVAL_SECONDS,
    ]
    for idx, expected_delay in enumerate(expected_delays, start=1):
        scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
        scheduler.run_due(now=now[0])
        assert scheduler.consecutive_failures == idx
        assert scheduler.next_scheduled_sync_at.timestamp() == now[0] + expected_delay
        assert scheduler.state == ("degraded" if idx > len(RETRY_BACKOFF_SECONDS) else "waiting")
        now[0] += expected_delay


def test_11_local_access_revoked_during_retry_wait_prevents_run() -> None:
    now = [1000.0]
    allowed = [True]
    calls = 0

    def action() -> bool | str:
        nonlocal calls
        calls += 1
        return "RETRY_TRANSIENT:browser_timeout"

    scheduler = AutonomousSyncScheduler(
        sync_action=action,
        access_allowed=lambda: allowed[0],
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
    scheduler.run_due(now=now[0])
    assert calls == 1

    allowed[0] = False
    now[0] += RETRY_BACKOFF_SECONDS[0]
    scheduler.run_due(now=now[0])
    assert calls == 1
    assert scheduler.state == "waiting_access"


def test_12_pause_and_single_flight_prevent_parallel_runs() -> None:
    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def action() -> bool | str:
        nonlocal calls
        calls += 1
        entered.set()
        release.wait(timeout=2)
        return True

    scheduler = AutonomousSyncScheduler(
        sync_action=action,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
    )
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(0, UTC)
    worker = threading.Thread(target=scheduler.run_due, kwargs={"now": 10.0})
    worker.start()
    assert entered.wait(timeout=2)
    assert not scheduler.request_sync()
    scheduler.run_due(now=100.0)
    release.set()
    worker.join(timeout=2)
    assert calls == 1

    scheduler.set_paused(True)
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(0, UTC)
    scheduler.run_due(now=500.0)
    assert scheduler.state == "paused"
    assert calls == 1


def test_13_mcp_decline_preserves_specific_reason(tmp_path: Path) -> None:
    for idx, expected in enumerate(
        ("auth_required", "coordinator_busy", "state_unavailable", "invalid_state")
    ):
        coordinator = LocalSyncCoordinator(
            tmp_path / f"state-{idx}.json",
            cooldown_seconds=1,
        )
        request = coordinator.request_from_mcp(locally_enabled=True)
        assert request["accepted"] is True
        coordinator.decline_mcp_request(reason=expected)
        events = coordinator.activity_events(limit=10)
        assert events[0]["reason"] == expected

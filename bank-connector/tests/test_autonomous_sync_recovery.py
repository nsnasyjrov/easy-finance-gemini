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
    assert not scheduler.confirm_browser_closed(verifier=lambda: True)
    assert scheduler.browser_close_blocked is True
    assert scheduler.confirm_browser_closed(verifier=lambda: False)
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
        (
            "auth_required",
            "context_close_failed",
            "coordinator_busy",
            "state_unavailable",
            "invalid_state",
        )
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


def test_14_integration_unconfirmed_credential_entry_blocks_reentry(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from easy_finance.auth.policy import AuthorizationPolicy
    from easy_finance.desktop.app import DesktopApplication
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True

    unconfirmed_after_entry = _failed_capture(
        stop_reason="authorization_not_confirmed",
        error_code="authorization_not_confirmed",
        error_stage="credential_authentication",
    )
    unconfirmed_after_entry["authorization_diagnostics"] = [
        {"event": "provider_selected", "provider": "t_id_credential_manager"},
        {
            "event": "provider_result",
            "provider": "t_id_credential_manager",
            "outcome": "not_confirmed",
        },
    ]
    classified = classify_sync_result(unconfirmed_after_entry, failed=True)
    assert classified.category is SyncOutcomeCategory.AUTH_UNCERTAIN
    assert classified.credential_entry_unconfirmed is True

    coordinator.finish_manual_refresh(unconfirmed_after_entry, failed=True)
    state = coordinator.status(last_sync_at=None)
    assert state["credential_reentry_blocked"] is True

    # Next scheduled sync must use EXISTING_SESSION_ONLY, never re-entering credentials.
    seen_policies: list[AuthorizationPolicy] = []
    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.settings = SimpleNamespace(access_control_enabled=lambda: False)
    app._sync_result = None

    def fake_run_manual_sync(
        *,
        authorization_policy: AuthorizationPolicy,
        authorization_source: object,
        expected_grant_id: str = "",
    ) -> None:
        seen_policies.append(authorization_policy)
        app._sync_result = _success_capture()
        coordinator.finish_manual_refresh(app._sync_result, failed=False)

    app._run_manual_sync = fake_run_manual_sync  # type: ignore[method-assign]
    outcome = app._scheduled_sync()
    assert outcome is True
    assert seen_policies == [AuthorizationPolicy.EXISTING_SESSION_ONLY]
    assert coordinator.status(last_sync_at=None)["credential_reentry_blocked"] is False


def test_15_integration_close_failed_blocks_all_channels_and_survives_restart(
    tmp_path: Path,
) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    state_path = tmp_path / "state.json"
    coordinator = LocalSyncCoordinator(state_path, cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True

    close_failed_result = _failed_capture(
        stop_reason="browser_error",
        error_code="browser_playwright_error",
        browser_session_state="close_failed",
    )
    coordinator.finish_manual_refresh(close_failed_result, failed=True)

    # All channels are blocked while barrier is active.
    assert coordinator.begin_manual_refresh() is False
    assert coordinator.begin_scheduled_refresh() is False
    mcp_res = coordinator.request_from_mcp(locally_enabled=True)
    assert mcp_res["accepted"] is False
    assert mcp_res["state"] == "context_close_failed"

    # Simulated Desktop restart: fresh coordinator + scheduler on the same state file.
    restarted_coordinator = LocalSyncCoordinator(state_path, cooldown_seconds=1)
    persisted = restarted_coordinator.status(last_sync_at=None)
    assert persisted["browser_close_blocked"] is True

    restarted_scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
    )
    restarted_scheduler.restore_barrier_state(
        browser_close_blocked=bool(persisted["browser_close_blocked"]),
        scheduler_state=str(persisted["scheduler_state"]),
        scheduler_reason=(
            str(persisted["scheduler_reason"])
            if persisted.get("scheduler_reason") is not None
            else None
        ),
    )
    assert restarted_scheduler.state == "blocked"
    assert restarted_scheduler.browser_close_blocked is True
    assert restarted_coordinator.begin_manual_refresh() is False
    assert restarted_coordinator.begin_scheduled_refresh() is False
    assert restarted_coordinator.request_from_mcp(locally_enabled=True)["accepted"] is False

    # Barrier refuses to clear while profile is still active.
    assert restarted_coordinator.verify_and_clear_browser_close_barrier(
        profile_active=lambda: True
    ) is False
    assert restarted_coordinator.status(last_sync_at=None)["browser_close_blocked"] is True

    # Barrier clears only once profile shutdown is verified.
    assert restarted_coordinator.verify_and_clear_browser_close_barrier(
        profile_active=lambda: False
    ) is True
    assert restarted_coordinator.status(last_sync_at=None)["browser_close_blocked"] is False
    assert restarted_coordinator.begin_scheduled_refresh() is True


def test_16_integration_skipped_run_preserves_failure_counter_and_degraded(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from easy_finance.desktop.app import DesktopApplication

    now = [1000.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.settings = SimpleNamespace(access_control_enabled=lambda: False)
    app._sync_result = None

    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: "RETRY_TRANSIENT:browser_timeout",
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    # Drive scheduler into degraded (4 consecutive failures).
    for _ in range(4):
        scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
        scheduler.run_due(now=now[0])
        now[0] = scheduler.next_scheduled_sync_at.timestamp()

    assert scheduler.state == "degraded"
    assert scheduler.consecutive_failures == 4

    # Queue a pending MCP request so _scheduled_sync skips instead of running.
    req = coordinator.request_from_mcp(locally_enabled=True)
    assert req["accepted"] is True
    scheduler.sync_action = app._scheduled_sync
    scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
    scheduler.run_due(now=now[0])

    assert scheduler.state == "degraded"
    assert scheduler.consecutive_failures == 4
    assert scheduler.last_failure_reason == "browser_timeout"


def test_17_integration_manual_confirmed_success_closes_recovery_episode() -> None:
    now = [1000.0]
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: "RETRY_TRANSIENT:browser_playwright_error",
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    for _ in range(4):
        scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
        scheduler.run_due(now=now[0])
        now[0] = scheduler.next_scheduled_sync_at.timestamp()

    assert scheduler.state == "degraded"
    assert scheduler.consecutive_failures == 4

    # Confirmed manual sync (Desktop Tray / Telegram / MCP) closes the episode.
    scheduler.record_confirmed_success()
    snap = scheduler.snapshot()
    assert snap.state == "idle"
    assert snap.consecutive_failures == 0
    assert snap.last_reason is None


def test_18_integration_telegram_displays_degraded_failures_reason_and_next_retry(
) -> None:
    from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider
    from easy_finance.desktop.telegram.handlers import TelegramCommandService
    from easy_finance.desktop.telegram.pairing import PairingManager

    now = [1_700_000_000.0]
    provider = CachedOperationalStatusProvider()
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: "RETRY_TRANSIENT:browser_playwright_error",
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        clock=lambda: now[0],
    )
    for _ in range(4):
        scheduler.next_scheduled_sync_at = datetime.fromtimestamp(now[0], UTC)
        scheduler.run_due(now=now[0])
        now[0] = scheduler.next_scheduled_sync_at.timestamp()

    provider.update_scheduler(scheduler.snapshot())
    service = TelegramCommandService(
        pairing=PairingManager(),
        status_provider=provider,
    )

    sync_reply = service._sync_view()
    assert "Деградация (редкие повторы)" in sync_reply.text
    assert "Последовательных ошибок: 4" in sync_reply.text
    assert "Playwright" in sync_reply.text
    assert "не запланирован" not in sync_reply.text
    assert "заблокирован" not in sync_reply.text

    status_text = service.format_status(provider.snapshot())
    assert "Деградация (редкие повторы)" in status_text
    assert "Последовательных ошибок: 4" in status_text
    assert "Playwright" in status_text
    assert "Следующий повтор:" in status_text


def test_19_r2_desktop_lifecycle_clears_barrier_coherently(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from easy_finance.desktop.app import DesktopApplication
    from easy_finance.desktop.settings import DesktopSettings
    from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True
    coordinator.finish_manual_refresh(
        _failed_capture(
            stop_reason="browser_error",
            error_code="browser_playwright_error",
            browser_session_state="close_failed",
        ),
        failed=True,
    )

    profile_busy = [True]
    monkeypatch.setattr(
        "easy_finance.desktop.sync_coordinator.is_app_firefox_profile_active",
        lambda: profile_busy[0],
    )

    notices: list[str] = []
    launched = [0]
    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.settings = DesktopSettings(tmp_path / "desktop-settings.json")
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app._closed = True
    app._last_scheduler_event = None
    app._last_request_id = None
    app._sync_completed = threading.Event()
    app._sync_result = None
    app.root = SimpleNamespace(after=lambda *_args: None)
    app.scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        on_state=app._scheduler_state_changed,
    )
    app.scheduler.mark_browser_close_failed()
    app._notify = lambda message, **_kw: notices.append(message)  # type: ignore[method-assign]
    app._launch_sync_thread = lambda **_kw: launched.__setitem__(0, launched[0] + 1)  # type: ignore[method-assign]

    # While Firefox profile is still active, real Desktop entry points keep barrier active.
    app._manual_refresh()
    assert launched[0] == 0
    assert any("не подтверждено закрытие" in m for m in notices)
    assert app._request_telegram_sync() is False
    assert app.scheduler.browser_close_blocked is True
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is True

    # Once Firefox profile shutdown is confirmed, Desktop lifecycle clears both barriers together.
    profile_busy[0] = False
    app._closed = False
    app._poll_mcp_request()
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is False
    assert app.scheduler.browser_close_blocked is False
    assert app.scheduler.state == "idle"
    assert app.telegram_status_provider.snapshot().scheduler_state == "idle"

    # Subsequent manual refresh succeeds through Desktop Tray.
    app._manual_refresh()
    assert launched[0] == 1


def test_20_r2_cli_browser_session_respects_shared_barrier(tmp_path: Path) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_cli_browser_session() is True
    coordinator.finish_manual_refresh(
        _failed_capture(
            stop_reason="browser_error",
            error_code="browser_playwright_error",
            browser_session_state="close_failed",
        ),
        failed=True,
    )

    assert coordinator.begin_cli_browser_session() is False
    assert coordinator.status(last_sync_at=None)["in_progress"] is False

    assert coordinator.verify_and_clear_browser_close_barrier(
        profile_active=lambda: False
    ) is True
    assert coordinator.begin_cli_browser_session() is True


def test_21_r2_profile_active_check_is_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import psutil

    from easy_finance.auth.browser import is_app_firefox_profile_active

    profile = tmp_path / "tbank-firefox-profile"
    profile.mkdir()

    # 1. Process enumeration failure must fail closed (True).
    monkeypatch.setattr(
        psutil, "process_iter", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert is_app_firefox_profile_active(profile) is True

    # 2. AccessDenied on Firefox cmdline must fail closed (True).
    class _DeniedFirefox:
        def name(self) -> str:
            return "firefox.exe"

        def cmdline(self) -> list[str]:
            raise psutil.AccessDenied(pid=999)

    monkeypatch.setattr(psutil, "process_iter", lambda *_a, **_kw: [_DeniedFirefox()])
    assert is_app_firefox_profile_active(profile) is True

    # 3. Empty cmdline on Firefox must fail closed (True).
    class _EmptyCmdFirefox:
        def name(self) -> str:
            return "firefox.exe"

        def cmdline(self) -> list[str]:
            return []

    monkeypatch.setattr(psutil, "process_iter", lambda *_a, **_kw: [_EmptyCmdFirefox()])
    assert is_app_firefox_profile_active(profile) is True

    # 4. Unrelated Firefox with a different profile + clean profile -> False.
    class _OtherFirefox:
        def name(self) -> str:
            return "firefox.exe"

        def cmdline(self) -> list[str]:
            return ["firefox.exe", "-profile", str(tmp_path / "other-profile")]

    monkeypatch.setattr(psutil, "process_iter", lambda *_a, **_kw: [_OtherFirefox()])
    assert is_app_firefox_profile_active(profile) is False

    # 5. Firefox holding our profile -> True.
    class _OwnFirefox:
        def name(self) -> str:
            return "firefox.exe"

        def cmdline(self) -> list[str]:
            return ["firefox.exe", "-profile", str(profile)]

    monkeypatch.setattr(psutil, "process_iter", lambda *_a, **_kw: [_OwnFirefox()])
    assert is_app_firefox_profile_active(profile) is True


def test_22_r2_credential_reentry_blocked_on_technical_error_and_abandoned_run(
    tmp_path: Path,
) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)

    # (a) Technical error after credential entry started blocks reentry.
    coord_a = LocalSyncCoordinator(tmp_path / "state-a.json", cooldown_seconds=1)
    assert coord_a.begin_scheduled_refresh() is True
    coord_a.mark_credential_entry_started()
    tech_error = _failed_capture(
        stop_reason="browser_error",
        error_code="browser_playwright_error",
        error_stage="automated_auth_and_navigation",
    )
    tech_error["authorization_diagnostics"] = [
        {"event": "provider_selected", "provider": "t_id_credential_manager"},
    ]
    assert classify_sync_result(tech_error, failed=True).credential_entry_unconfirmed is True
    coord_a.finish_manual_refresh(tech_error, failed=True)
    state_a = coord_a.status(last_sync_at=None)
    assert state_a["credential_reentry_blocked"] is True
    assert state_a["credential_entry_in_progress"] is False

    # (b) Abandoned run after credential entry started (owner process exited) blocks reentry.
    coord_b = LocalSyncCoordinator(tmp_path / "state-b.json", cooldown_seconds=1)
    assert coord_b.begin_scheduled_refresh() is True
    coord_b.mark_credential_entry_started()
    # Simulate dead owner PID in state file.
    import json

    raw = json.loads((tmp_path / "state-b.json").read_text(encoding="utf-8"))
    raw["owner_pid"] = 999_999_999
    (tmp_path / "state-b.json").write_text(json.dumps(raw), encoding="utf-8")

    state_b = coord_b.status(last_sync_at=None)
    assert state_b["sync_state"] == "abandoned_after_process_exit"
    assert state_b["credential_reentry_blocked"] is True
    assert state_b["credential_entry_in_progress"] is False


def test_23_r2_existing_session_only_stays_headless_without_credential_reentry(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from easy_finance.auth.policy import (
        AuthorizationPolicy,
        AuthorizationSource,
        uses_background_browser,
    )
    from easy_finance.services.automated_sync import (
        AuthorizationState,
        run_automated_sync_flow,
    )
    from easy_finance.services.tbank_capture import TBankCapture

    assert uses_background_browser(
        AuthorizationPolicy.EXISTING_SESSION_ONLY, AuthorizationSource.SCHEDULED
    ) is True
    assert uses_background_browser(
        AuthorizationPolicy.EXISTING_SESSION_ONLY, AuthorizationSource.MCP
    ) is True
    assert uses_background_browser(
        AuthorizationPolicy.EXISTING_SESSION_ONLY, AuthorizationSource.TRAY
    ) is False
    assert uses_background_browser(
        AuthorizationPolicy.EXISTING_SESSION_ONLY, AuthorizationSource.CLI
    ) is False

    # Verify EXISTING_SESSION_ONLY never invokes T-ID credential entry.
    cred_calls = [0]

    class _SpyProvider:
        failure_code = None

        def __init__(self, **_kw: object) -> None:
            pass

        def authenticate(self, _page: object) -> object:
            cred_calls[0] += 1
            raise AssertionError("Credential provider must not be called in EXISTING_SESSION_ONLY")

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        _SpyProvider,
    )
    monkeypatch.setattr(
        "easy_finance.services.automated_sync.authorization_state",
        lambda _page, prior_profile=False: AuthorizationState.PIN_REQUIRED,
    )
    page = SimpleNamespace(
        url="https://id.tbank.ru/auth/step",
        locator=lambda _sel: SimpleNamespace(count=lambda: 4),
    )
    capture = TBankCapture()
    run_automated_sync_flow(
        page,
        capture,
        prior_profile=True,
        prompt=lambda _m: "",
        on_stage=lambda _m: None,
        authorization_policy=AuthorizationPolicy.EXISTING_SESSION_ONLY,
        authorization_source=AuthorizationSource.SCHEDULED,
    )
    assert cred_calls[0] == 0
    assert capture._stop_message == "pin_required"


def test_24_r3_credential_entry_aborted_when_guard_persist_fails(monkeypatch) -> None:
    from types import SimpleNamespace

    from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
    from easy_finance.services.automated_sync import (
        AuthorizationState,
        run_automated_sync_flow,
    )
    from easy_finance.services.tbank_capture import TBankCapture

    cred_calls = [0]

    class _SpyProvider:
        failure_code = None

        def __init__(self, **_kw: object) -> None:
            pass

        def authenticate(self, _page: object) -> object:
            cred_calls[0] += 1
            raise AssertionError("Credential provider must not run when guard persistence fails")

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        _SpyProvider,
    )
    monkeypatch.setattr(
        "easy_finance.services.automated_sync.authorization_state",
        lambda _page, prior_profile=False: AuthorizationState.PIN_REQUIRED,
    )
    page = SimpleNamespace(
        url="https://id.tbank.ru/auth/step",
        locator=lambda _sel: SimpleNamespace(count=lambda: 4),
    )
    capture = TBankCapture()

    def failing_guard() -> None:
        raise OSError("disk full")

    run_automated_sync_flow(
        page,
        capture,
        prior_profile=True,
        prompt=lambda _m: "",
        on_stage=lambda _m: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.SCHEDULED,
        on_credential_entry_start=failing_guard,
    )
    assert cred_calls[0] == 0
    assert capture.stopped is True
    assert capture._stop_message == "authentication_provider_error"


def test_25_r3_memory_barrier_requires_real_firefox_check_even_without_persisted_flag(
    tmp_path: Path,
) -> None:
    from easy_finance.desktop.app import DesktopApplication
    from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider

    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is False

    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app._last_scheduler_event = None
    app.scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=1800,
        on_state=app._scheduler_state_changed,
    )
    # Simulate in-memory barrier set after close_failed while persisted flag failed to save.
    app.scheduler.mark_browser_close_failed()
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is False

    checks = [0]
    still_active = [True]

    def probe() -> bool:
        checks[0] += 1
        return still_active[0]

    # Must perform actual check and keep barrier active when Firefox is still running.
    assert app._try_clear_browser_close_barrier(profile_active=probe) is False
    assert checks[0] == 1
    assert app.scheduler.browser_close_blocked is True
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is True

    # Clears only once probe confirms Firefox is idle.
    still_active[0] = False
    assert app._try_clear_browser_close_barrier(profile_active=probe) is True
    assert checks[0] == 2
    assert app.scheduler.browser_close_blocked is False
    assert coordinator.status(last_sync_at=None)["browser_close_blocked"] is False


def test_26_r3_policy_reads_fresh_reentry_guard_after_atomic_reservation(
    tmp_path: Path,
) -> None:
    import json
    from types import SimpleNamespace

    from easy_finance.auth.policy import AuthorizationPolicy
    from easy_finance.desktop.app import DesktopApplication
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    state_path = tmp_path / "state.json"
    coordinator = LocalSyncCoordinator(state_path, cooldown_seconds=1)
    coordinator.set_scheduler("waiting", None)
    assert coordinator.status(last_sync_at=None)["credential_reentry_blocked"] is False

    original_begin = coordinator.begin_scheduled_refresh

    def begin_with_concurrent_guard_update(
        *, expected_access_id: str | None = None
    ) -> bool:
        # Simulate another completion flipping credential_reentry_blocked=True between
        # initial status() read and atomic begin_scheduled_refresh().
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        raw["credential_reentry_blocked"] = True
        state_path.write_text(json.dumps(raw), encoding="utf-8")
        return original_begin(expected_access_id=expected_access_id)

    coordinator.begin_scheduled_refresh = (  # type: ignore[method-assign]
        begin_with_concurrent_guard_update
    )

    seen_policies: list[AuthorizationPolicy] = []
    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.settings = SimpleNamespace(access_control_enabled=lambda: False)
    app._sync_result = None

    def fake_run_manual_sync(
        *,
        authorization_policy: AuthorizationPolicy,
        authorization_source: object,
        expected_grant_id: str = "",
    ) -> None:
        seen_policies.append(authorization_policy)
        app._sync_result = _success_capture()
        coordinator.finish_manual_refresh(app._sync_result, failed=False)

    app._run_manual_sync = fake_run_manual_sync  # type: ignore[method-assign]
    assert app._scheduled_sync() is True
    assert seen_policies == [AuthorizationPolicy.EXISTING_SESSION_ONLY]


def _confirmed_auth_data_failure(
    *,
    stop_reason: str,
    error_code: str,
    error_stage: str,
) -> dict[str, object]:
    result = _failed_capture(
        stop_reason=stop_reason,
        error_code=error_code,
        error_stage=error_stage,
        authorization_state="authenticated",
    )
    result["status"] = "partial"
    result["accounts_response_received"] = True
    result["authorization_diagnostics"] = [
        {"event": "provider_selected", "provider": "t_id_credential_manager"},
        {
            "event": "provider_result",
            "provider": "t_id_credential_manager",
            "outcome": "authenticated",
        },
        {"event": "authorization_confirmed", "state": "active_session", "outcome": "authenticated"},
    ]
    result["stage_events"] = [
        {"name": "AUTHORIZED_UI_DETECTED", "result": "success", "reason": None},
        {"name": "BROWSER_CONTEXT_CLOSED", "result": "success", "reason": None},
    ]
    return result


def test_27_r4_confirmed_auth_then_invalid_response_allows_quick_access_retry(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from easy_finance.auth.policy import AuthorizationPolicy
    from easy_finance.desktop.app import DesktopApplication
    from easy_finance.desktop.settings import DesktopSettings
    from easy_finance.desktop.sync_classification import credential_entry_confirmed

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True
    run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
    assert run_id

    coordinator.mark_credential_entry_started(run_id=run_id)
    # Wrong run_id must be ignored.
    assert coordinator.mark_credential_entry_confirmed(run_id="wrong-run-id") is False
    assert coordinator.status(last_sync_at=None)["credential_entry_in_progress"] is True
    # Matching active run_id persists confirmation.
    assert coordinator.mark_credential_entry_confirmed(run_id=run_id) is True
    assert coordinator.status(last_sync_at=None)["credential_entry_in_progress"] is False
    assert coordinator.status(last_sync_at=None)["credential_entry_confirmed_run_id"] == run_id

    invalid_res = _confirmed_auth_data_failure(
        stop_reason="invalid_response",
        error_code="invalid_response",
        error_stage="accounts_navigation",
    )
    assert credential_entry_confirmed(invalid_res) is True
    classified = classify_sync_result(invalid_res, failed=True)
    assert classified.category is SyncOutcomeCategory.TRANSIENT_TECHNICAL
    assert classified.credential_entry_unconfirmed is False
    assert _scheduled_outcome(invalid_res) == "RETRY_TRANSIENT:invalid_response"

    coordinator.finish_manual_refresh(invalid_res, failed=True)
    assert coordinator.status(last_sync_at=None)["credential_reentry_blocked"] is False

    # Activity journal preserves invalid_response reason.
    coordinator.activity_record(
        "scheduled_skipped", "scheduled", "skipped", reason="invalid_response"
    )
    assert coordinator.activity_events(limit=5)[0]["reason"] == "invalid_response"

    # Next 5-minute automatic retry uses BANK_SUPPORTED_QUICK_ACCESS, not EXISTING_SESSION_ONLY.
    seen_policies: list[AuthorizationPolicy] = []
    app = DesktopApplication.__new__(DesktopApplication)
    app.coordinator = coordinator
    app.settings = SimpleNamespace(access_control_enabled=lambda: False)
    app._sync_result = None

    def fake_run_manual_sync(
        *,
        authorization_policy: AuthorizationPolicy,
        authorization_source: object,
        expected_grant_id: str = "",
    ) -> None:
        seen_policies.append(authorization_policy)
        app._sync_result = _success_capture()
        coordinator.finish_manual_refresh(app._sync_result, failed=False)

    app._run_manual_sync = fake_run_manual_sync  # type: ignore[method-assign]
    assert app._scheduled_sync() is True
    assert seen_policies == [AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS]


def test_28_r4_confirmed_auth_then_operations_timeout_allows_retry(tmp_path: Path) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True
    run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
    coordinator.mark_credential_entry_started(run_id=run_id)
    assert coordinator.mark_credential_entry_confirmed(run_id=run_id) is True

    timeout_res = _confirmed_auth_data_failure(
        stop_reason="operations_response_timeout",
        error_code="operations_response_timeout",
        error_stage="operations_response_wait",
    )
    classified = classify_sync_result(timeout_res, failed=True)
    assert classified.category is SyncOutcomeCategory.TRANSIENT_TECHNICAL
    assert classified.credential_entry_unconfirmed is False
    assert _scheduled_outcome(timeout_res) == "RETRY_TRANSIENT:operations_response_timeout"

    coordinator.finish_manual_refresh(timeout_res, failed=True)
    assert coordinator.status(last_sync_at=None)["credential_reentry_blocked"] is False


def test_29_r4_crash_before_auth_confirmation_keeps_reentry_blocked(tmp_path: Path) -> None:
    import json

    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    state_path = tmp_path / "state.json"
    coordinator = LocalSyncCoordinator(state_path, cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True
    run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
    coordinator.mark_credential_entry_started(run_id=run_id)

    raw = json.loads(state_path.read_text(encoding="utf-8"))
    raw["owner_pid"] = 999_999_999
    state_path.write_text(json.dumps(raw), encoding="utf-8")

    state = coordinator.status(last_sync_at=None)
    assert state["sync_state"] == "abandoned_after_process_exit"
    assert state["credential_reentry_blocked"] is True
    assert state["credential_entry_in_progress"] is False
    assert state["credential_entry_run_id"] is None


def test_30_r4_confirmed_auth_followed_by_explicit_bank_reauth_blocks_reentry(
    tmp_path: Path,
) -> None:
    from easy_finance.desktop.settings import DesktopSettings
    from easy_finance.desktop.sync_classification import credential_entry_confirmed

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    for stop_reason in ("session_expired", "auth_required", "additional_verification_required"):
        coordinator = LocalSyncCoordinator(
            tmp_path / f"state-{stop_reason}.json", cooldown_seconds=1
        )
        assert coordinator.begin_scheduled_refresh() is True
        run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
        coordinator.mark_credential_entry_started(run_id=run_id)
        assert coordinator.mark_credential_entry_confirmed(run_id=run_id) is True

        reauth_res = _confirmed_auth_data_failure(
            stop_reason=stop_reason,
            error_code=stop_reason,
            error_stage="operations_navigation",
        )
        assert credential_entry_confirmed(reauth_res) is False
        assert _scheduled_outcome(reauth_res) == "AUTH_REQUIRED"

        coordinator.finish_manual_refresh(reauth_res, failed=True)
        state = coordinator.status(last_sync_at=None)
        assert state["manual_authorization_required"] is True
        assert state["credential_reentry_blocked"] is True


def test_31_r4_confirmation_marker_persist_failure_keeps_conservative_guard(
    tmp_path: Path, monkeypatch
) -> None:
    from easy_finance.desktop.settings import DesktopSettings

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    assert coordinator.begin_scheduled_refresh() is True
    run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
    coordinator.mark_credential_entry_started(run_id=run_id)

    # Simulate write failure while attempting to persist the confirmation marker.
    real_write = coordinator._write_unlocked
    monkeypatch.setattr(
        coordinator,
        "_write_unlocked",
        lambda _s: (_ for _ in ()).throw(OSError("disk unavailable")),
    )
    try:
        coordinator.mark_credential_entry_confirmed(run_id=run_id)
    except OSError:
        pass
    monkeypatch.setattr(coordinator, "_write_unlocked", real_write)

    # Guard remains conservative on disk (in_progress still True, no confirmed_run_id).
    mid_state = coordinator.status(last_sync_at=None)
    assert mid_state["credential_entry_in_progress"] is True
    assert mid_state["credential_entry_confirmed_run_id"] is None

    # Subsequent data failure must keep credential_reentry_blocked = True conservatively.
    invalid_res = _confirmed_auth_data_failure(
        stop_reason="invalid_response",
        error_code="invalid_response",
        error_stage="accounts_navigation",
    )
    coordinator.finish_manual_refresh(invalid_res, failed=True)
    assert coordinator.status(last_sync_at=None)["credential_reentry_blocked"] is True


def test_32_r4_mark_credential_entry_started_fails_closed_on_missing_or_mismatched_run(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    import pytest

    from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
    from easy_finance.desktop.settings import DesktopSettings
    from easy_finance.desktop.sync_coordinator import CoordinatorStateUnavailable
    from easy_finance.services.automated_sync import (
        AuthorizationState,
        run_automated_sync_flow,
    )
    from easy_finance.services.tbank_capture import TBankCapture

    DesktopSettings(tmp_path / "desktop-settings.json").set_access_control_enabled(False)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)

    cred_calls = [0]

    class _SpyProvider:
        failure_code = None

        def __init__(self, **_kw: object) -> None:
            pass

        def authenticate(self, _page: object) -> object:
            cred_calls[0] += 1
            raise AssertionError("Credential provider must not run without persisted guard")

    monkeypatch.setattr(
        "easy_finance.services.automated_sync.CredentialManagerTIdProvider",
        _SpyProvider,
    )
    monkeypatch.setattr(
        "easy_finance.services.automated_sync.authorization_state",
        lambda _page, prior_profile=False: AuthorizationState.PIN_REQUIRED,
    )
    page = SimpleNamespace(
        url="https://id.tbank.ru/auth/step",
        locator=lambda _sel: SimpleNamespace(count=lambda: 4),
    )

    # 1. No active sync run -> mark_credential_entry_started fails closed and blocks entry.
    with pytest.raises(CoordinatorStateUnavailable):
        coordinator.mark_credential_entry_started()
    capture_no_run = TBankCapture()
    run_automated_sync_flow(
        page,
        capture_no_run,
        prior_profile=True,
        prompt=lambda _m: "",
        on_stage=lambda _m: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.SCHEDULED,
        on_credential_entry_start=coordinator.mark_credential_entry_started,
    )
    assert cred_calls[0] == 0
    assert capture_no_run.stopped is True
    assert capture_no_run._stop_message == "authentication_provider_error"
    assert coordinator.status(last_sync_at=None)["credential_entry_in_progress"] is False

    # 2. Active run with mismatched run_id -> fails closed and blocks entry.
    assert coordinator.begin_scheduled_refresh() is True
    active_run_id = str(coordinator.status(last_sync_at=None)["current_run_id"])
    with pytest.raises(CoordinatorStateUnavailable):
        coordinator.mark_credential_entry_started(run_id="mismatched-run-id")
    assert coordinator.status(last_sync_at=None)["credential_entry_in_progress"] is False

    capture_mismatch = TBankCapture()
    run_automated_sync_flow(
        page,
        capture_mismatch,
        prior_profile=True,
        prompt=lambda _m: "",
        on_stage=lambda _m: None,
        authorization_policy=AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS,
        authorization_source=AuthorizationSource.SCHEDULED,
        on_credential_entry_start=lambda: coordinator.mark_credential_entry_started(
            run_id="mismatched-run-id"
        ),
    )
    assert cred_calls[0] == 0
    assert capture_mismatch.stopped is True
    assert capture_mismatch._stop_message == "authentication_provider_error"
    assert coordinator.status(last_sync_at=None)["credential_entry_in_progress"] is False

    # 3. Matching active run_id -> persists guard and returns True.
    assert coordinator.mark_credential_entry_started(run_id=active_run_id) is True
    state = coordinator.status(last_sync_at=None)
    assert state["credential_entry_in_progress"] is True
    assert state["credential_entry_run_id"] == active_run_id


def test_33_desktop_init_succeeds_with_persisted_auth_required_degraded_and_barrier(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from easy_finance.desktop.app import DesktopApplication

    for persisted_state, persisted_reason, browser_blocked in (
        ("AUTH_REQUIRED", "auth_required", False),
        ("degraded", "invalid_response", False),
        ("blocked", "context_close_failed", True),
    ):
        data_dir = tmp_path / f"case-{persisted_state}"
        data_dir.mkdir()
        db_path = data_dir / "finance.sqlite3"
        coord = LocalSyncCoordinator(data_dir / "desktop-sync-state.json", cooldown_seconds=1)
        if browser_blocked:
            assert coord.begin_cli_browser_session() is True
            coord.finish_manual_refresh(
                _failed_capture(browser_session_state="close_failed"), failed=True
            )
        else:
            coord.set_scheduler(
                persisted_state, 1_800_000_000.0, persisted_reason, consecutive_failures=2
            )

        monkeypatch.setattr("easy_finance.desktop.app.database_path", lambda p=db_path: p)
        monkeypatch.setattr(
            "easy_finance.desktop.sync_coordinator.is_app_firefox_profile_active",
            lambda: True,
        )
        fake_root = SimpleNamespace(withdraw=lambda: None)
        app = DesktopApplication(fake_root)  # type: ignore[arg-type]
        try:
            snap = app.scheduler.snapshot()
            assert snap.state == ("blocked" if browser_blocked else persisted_state)
            assert snap.last_reason == (
                "context_close_failed" if browser_blocked else persisted_reason
            )
        finally:
            app.scheduler.close()

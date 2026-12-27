from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from easy_finance.auth.pin import LocalTestCredentialReader, fill_synthetic_pin_field
from easy_finance.auth.provider import AuthenticationOutcome
from easy_finance.auth.synthetic_provider import SyntheticCredentialAuthenticationProvider
from easy_finance.desktop.access_manager import AccessManager, AccessState
from easy_finance.desktop.auth_lifecycle import handle_authentication_outcome
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import CoordinatorBusy, LocalSyncCoordinator
from easy_finance.desktop.sync_metrics import SyncResourceMonitor
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode


def test_access_is_locked_until_local_grant_and_expires_after_24_hours(tmp_path) -> None:
    now = [datetime(2026, 12, 3, 10, tzinfo=UTC).timestamp()]
    alive = {1234}
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now[0])
    access = AccessManager(
        coordinator,
        owner_pid=1234,
        clock=lambda: now[0],
        monotonic_clock=lambda: now[0],
        process_exists=lambda pid: pid in alive,
        process_created_at=lambda pid: float(pid),
        initialize=True,
    )

    assert access.status().state is AccessState.LOCKED
    assert access.status().pass_access_on is False
    expires = access.grant()
    assert expires == datetime.fromtimestamp(now[0] + 86400, UTC)
    assert access.status().pass_access_on is True

    now[0] += 10 * 60  # model an independent ten-minute bank-session timeout
    assert access.status().pass_access_on is True
    assert access.status().remaining_seconds == 86400 - 600

    now[0] += 86401 - 600
    assert access.status().state is AccessState.EXPIRED
    assert access.status().pass_access_on is False


def test_access_revokes_on_restart_exit_manual_revoke_and_auth_required(tmp_path) -> None:
    now = datetime(2026, 12, 3, 10, tzinfo=UTC).timestamp()
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now)
    first = AccessManager(
        coordinator, owner_pid=100, clock=lambda: now, process_exists=lambda _pid: True,
        process_created_at=lambda pid: float(pid),
        initialize=True,
    )
    first.grant()
    assert first.status().pass_access_on

    restarted = AccessManager(
        coordinator, owner_pid=101, clock=lambda: now, process_exists=lambda pid: pid == 101,
        process_created_at=lambda pid: float(pid),
        initialize=True,
    )
    assert restarted.status().state is AccessState.LOCKED
    restarted.grant()
    restarted.mark_auth_required()
    assert restarted.status().state is AccessState.AUTH_REQUIRED
    assert not restarted.status().pass_access_on
    restarted.revoke()
    assert restarted.status().state is AccessState.REVOKED

    restarted.grant()
    alive = False
    dead_owner = AccessManager(
        coordinator, owner_pid=None, clock=lambda: now, process_exists=lambda _pid: alive,
    )
    assert dead_owner.status().pass_access_on is False


def test_access_uses_monotonic_deadline_when_system_clock_moves_backward(tmp_path) -> None:
    wall = [1_000.0]
    monotonic = [50.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: wall[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: wall[0], monotonic_clock=lambda: monotonic[0],
        process_exists=lambda _pid: True, process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=3600)
    wall[0] += 2 * 3600  # moving the wall clock forward must not shorten the lease
    assert access.status().pass_access_on
    wall[0] = 100.0  # moving the wall clock back must not extend the active grant
    monotonic[0] += 3601
    assert access.status().state is AccessState.EXPIRED
    assert access.status().pass_access_on is False


def test_access_supports_explicit_indefinite_grant_but_restarts_locked(tmp_path) -> None:
    now = [1_000.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: now[0], monotonic_clock=lambda: 50.0,
        process_exists=lambda _pid: True, process_created_at=lambda _pid: 10.0,
        initialize=True,
    )
    access.grant(indefinite=True)
    now[0] += 10 * 365 * 86400
    assert access.status().pass_access_on
    assert access.status().indefinite
    restarted = AccessManager(
        coordinator, owner_pid=101, clock=lambda: now[0], monotonic_clock=lambda: 60.0,
        process_exists=lambda _pid: True, process_created_at=lambda pid: float(pid),
        initialize=True,
    )
    assert restarted.status().state is AccessState.LOCKED


def test_access_reports_coordinator_busy_fail_closed_without_losing_reason() -> None:
    class BusyCoordinator:
        def get_access(self):
            raise CoordinatorBusy("not for the user-facing result")

        def record_access_event(self, *_args, **_kwargs):
            pass

    access = AccessManager(BusyCoordinator())  # type: ignore[arg-type]
    status = access.status()
    assert status.state is AccessState.LOCKED
    assert not status.pass_access_on
    assert status.reason_code == "coordinator_busy"


def test_access_fails_closed_for_unknown_persisted_state(tmp_path) -> None:
    now = [1_000.0]
    path = tmp_path / "state.json"
    coordinator = LocalSyncCoordinator(path, clock=lambda: now[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: now[0], monotonic_clock=lambda: 50.0,
        process_exists=lambda _pid: True, process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=3600)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["access_state"] = "MYSTERY"
    path.write_text(json.dumps(data), encoding="utf-8")

    status = access.status()

    assert status.state is AccessState.LOCKED
    assert not status.pass_access_on
    assert status.reason_code == "invalid_state"


def test_access_reports_unreadable_state_without_relogging_each_tick(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{damaged", encoding="utf-8")
    coordinator = LocalSyncCoordinator(path)
    access = AccessManager(coordinator)

    statuses = [access.status(), access.status(), access.status()]

    assert all(status.state is AccessState.LOCKED for status in statuses)
    assert all(status.reason_code == "state_unavailable" for status in statuses)
    errors = [event for event in coordinator.activity_events(limit=None)
              if event["event_type"] == "access_error"]
    assert len(errors) == 1
    assert errors[0]["reason"] == "state_unavailable"


def test_access_expiry_is_recorded_once_and_stale_auth_result_cannot_revoke_renewal(
    tmp_path,
) -> None:
    wall = [1_000.0]
    monotonic = [100.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: wall[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: wall[0],
        monotonic_clock=lambda: monotonic[0], process_exists=lambda _pid: True,
        process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=3600)
    old_grant_id = access.status().grant_id
    assert old_grant_id

    access.grant(duration_seconds=3600)
    renewed_id = access.status().grant_id
    assert renewed_id and renewed_id != old_grant_id
    assert access.mark_auth_required(expected_grant_id=old_grant_id) is False
    assert access.status().pass_access_on

    monotonic[0] += 3601
    assert access.status().state is AccessState.EXPIRED
    access.status()
    events = coordinator.activity_events(limit=None)
    expiry_events = [event for event in events if event["event_type"] == "access_expired"]
    assert len(expiry_events) == 1
    assert expiry_events[0]["access_id"] == renewed_id


def test_concurrent_renewal_wins_over_stale_auth_completion(tmp_path) -> None:
    now = [1_000.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: now[0], monotonic_clock=lambda: 50.0,
        process_exists=lambda _pid: True, process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=3600)
    original_id = access.status().grant_id
    assert original_id is not None
    barrier = threading.Barrier(3)

    def renew() -> None:
        barrier.wait()
        access.grant(duration_seconds=3600)

    def finish_old_sync() -> bool:
        barrier.wait()
        return access.mark_auth_required(expected_grant_id=original_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        renewal = pool.submit(renew)
        old_completion = pool.submit(finish_old_sync)
        barrier.wait()
        renewal.result(timeout=3)
        old_completion.result(timeout=3)

    status = access.status()
    assert status.pass_access_on
    assert status.grant_id != original_id


def test_concurrent_user_revoke_is_not_undone_by_old_auth_completion(tmp_path) -> None:
    now = [1_000.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: now[0], monotonic_clock=lambda: 50.0,
        process_exists=lambda _pid: True, process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=3600)
    original_id = access.status().grant_id
    assert original_id is not None
    barrier = threading.Barrier(3)

    def revoke() -> None:
        barrier.wait()
        access.revoke(AccessState.REVOKED)

    def finish_old_sync() -> bool:
        barrier.wait()
        return access.mark_auth_required(expected_grant_id=original_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        user_action = pool.submit(revoke)
        old_completion = pool.submit(finish_old_sync)
        barrier.wait()
        user_action.result(timeout=3)
        old_completion.result(timeout=3)

    status = access.status()
    assert status.state is AccessState.REVOKED
    assert not status.pass_access_on


def test_access_duration_preferences_migrate_and_persist_without_granting(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.path.write_text(
        '{"sync_interval_seconds":1380,"ttl_seconds":300,'
        '"allow_mcp_refresh_requests":true}',
        encoding="utf-8",
    )
    assert settings.access_duration() == "24_hours"
    assert settings.custom_access_hours() == 24
    assert settings.access_expiry_notifications_enabled()
    settings.set_access_duration("custom", custom_hours=36)
    settings.set_access_expiry_notifications_enabled(False)
    reloaded = DesktopSettings(settings.path)
    assert reloaded.access_duration() == "custom"
    assert reloaded.custom_access_hours() == 36
    assert not reloaded.access_expiry_notifications_enabled()
    assert reloaded.sync_interval_seconds() == 1380
    assert reloaded.ttl_seconds() == 300
    assert reloaded.allow_mcp_refresh_requests()
    assert not (tmp_path / "state.json").exists()


def test_changing_preferred_duration_does_not_extend_an_active_grant(tmp_path) -> None:
    wall = [10_000.0]
    monotonic = [100.0]
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: wall[0])
    access = AccessManager(
        coordinator, owner_pid=100, clock=lambda: wall[0],
        monotonic_clock=lambda: monotonic[0], process_exists=lambda _pid: True,
        process_created_at=lambda _pid: 10.0,
    )
    access.grant(duration_seconds=24 * 3600)
    before = access.status()
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_access_duration("1_hour")
    after = access.status()
    assert after.expires_at == before.expires_at
    assert after.remaining_seconds == before.remaining_seconds


def test_scheduler_modes_gate_access_and_do_not_catch_up_after_sleep() -> None:
    now = [1000.0]
    access = [False]
    calls: list[float] = []
    states: list[str] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: calls.append(now[0]) or True,
        access_allowed=lambda: access[0],
        on_state=lambda value: states.append(value.state),
        mode=SyncMode.HYBRID,
        interval_seconds=900,
        clock=lambda: now[0],
    )

    assert scheduler.next_scheduled_sync_at == datetime.fromtimestamp(1900, UTC)
    scheduler.run_due(now=1899)
    assert calls == []
    scheduler.run_due(now=1900)
    assert calls == []
    assert scheduler.state == "waiting_access"

    access[0] = True
    now[0] = 1901
    scheduler.run_due(now=1901)
    assert calls == [1901]
    assert scheduler.next_scheduled_sync_at == datetime.fromtimestamp(2801, UTC)

    now[0] = 10000
    scheduler.run_due(now=10000)
    assert calls == [1901, 10000]
    assert scheduler.next_scheduled_sync_at == datetime.fromtimestamp(10900, UTC)


def test_scheduler_coalesces_manual_requests_and_stops_on_auth_failure() -> None:
    now = [2000.0]
    calls: list[int] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: calls.append(1) or False,
        access_allowed=lambda: True,
        mode=SyncMode.HYBRID,
        interval_seconds=900,
        clock=lambda: now[0],
    )

    assert scheduler.request_sync()
    assert not scheduler.request_sync()
    scheduler.run_due(now=now[0])
    assert calls == [1]
    assert scheduler.state == "blocked"
    assert not scheduler.request_sync()


@pytest.mark.parametrize("mode", [SyncMode.MANUAL, SyncMode.SCHEDULED])
def test_mcp_on_demand_requests_are_rejected_for_incompatible_modes(mode) -> None:
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True,
        access_allowed=lambda: True,
        mode=mode,
        interval_seconds=900,
    )
    assert not scheduler.request_sync()


def test_settings_persist_default_mode_interval_and_runtime_options(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    assert settings.sync_mode() is SyncMode.SCHEDULED
    assert settings.sync_interval_seconds() == 1380
    settings.set_sync(SyncMode.HYBRID, 1200)
    settings.set_automatic_sync_paused(True)
    settings.set_notifications_enabled(False)
    reloaded = DesktopSettings(settings.path)
    assert reloaded.sync_mode() is SyncMode.HYBRID
    assert reloaded.sync_interval_seconds() == 1200
    assert reloaded.automatic_sync_paused()
    assert not reloaded.notifications_enabled()


def test_scheduler_single_flight_and_failure_blocks_automatic_retries() -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def action() -> bool:
        calls.append(1)
        started.set()
        release.wait(1)
        return False

    scheduler = AutonomousSyncScheduler(
        sync_action=action, access_allowed=lambda: True, mode=SyncMode.HYBRID,
        interval_seconds=900,
    )
    assert scheduler.request_sync()
    worker = threading.Thread(target=scheduler.run_due)
    worker.start()
    assert started.wait(1)
    assert not scheduler.request_sync()
    release.set()
    worker.join(1)
    assert scheduler.state == "blocked"
    assert not scheduler.request_sync()
    scheduler.run_due(now=100_000)
    assert calls == [1]


def test_retry_later_waits_for_next_interval_and_requires_local_access() -> None:
    now = [1000.0]
    access_allowed = [True]
    calls: list[float] = []

    def sync_action() -> bool | str:
        calls.append(now[0])
        return "RETRY_LATER" if len(calls) == 1 else True

    scheduler = AutonomousSyncScheduler(
        sync_action=sync_action,
        access_allowed=lambda: access_allowed[0],
        interval_seconds=900,
        clock=lambda: now[0],
    )

    now[0] = 1900
    scheduler.run_due()
    assert scheduler.state == "waiting"
    assert calls == [1900]
    assert scheduler.next_scheduled_sync_at.timestamp() == 2800

    now[0] = 2799
    scheduler.run_due()
    assert calls == [1900]

    access_allowed[0] = False
    now[0] = 2800
    scheduler.run_due()
    assert calls == [1900]
    assert scheduler.state == "waiting_access"

    access_allowed[0] = True
    now[0] = 2801
    scheduler.run_due()
    assert calls == [1900, 2801]


def test_scheduler_enters_auth_required_and_stays_stopped_until_cleared() -> None:
    calls: list[int] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: calls.append(1) or "AUTH_REQUIRED",
        access_allowed=lambda: True,
        mode=SyncMode.SCHEDULED,
        interval_seconds=900,
        clock=lambda: 1000,
    )
    scheduler.run_due(now=1900)
    assert scheduler.state == "AUTH_REQUIRED"
    scheduler.run_due(now=5000)
    assert calls == [1]
    scheduler.clear_auth_required()
    assert scheduler.state == "idle"


def test_scheduler_preserves_auth_required_state_set_during_sync_action() -> None:
    scheduler: AutonomousSyncScheduler

    def sync_action() -> bool:
        scheduler.require_auth()
        return False

    scheduler = AutonomousSyncScheduler(
        sync_action=sync_action,
        access_allowed=lambda: True,
        mode=SyncMode.SCHEDULED,
        interval_seconds=900,
        clock=lambda: 1000,
    )

    scheduler.run_due(now=1900)

    assert scheduler.state == "AUTH_REQUIRED"


def test_scheduled_refresh_does_not_consume_user_request_cooldown(tmp_path) -> None:
    now = datetime(2026, 12, 3, 10, tzinfo=UTC).timestamp()
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", clock=lambda: now)
    assert coordinator.begin_manual_refresh()
    coordinator.finish_manual_refresh({"status": "success"})
    assert not coordinator.begin_manual_refresh()
    access = AccessManager(coordinator)
    access.grant()
    assert coordinator.begin_scheduled_refresh(
        expected_access_id=access.status().grant_id or "",
    )


def test_credential_purposes_use_separate_credential_manager_targets() -> None:
    class Backend:
        values: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self.values.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self.values[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            self.values.pop((service, username), None)

    backend = Backend()
    store = CredentialStore(backend=backend)
    store.set("tunnel-key")
    store.set_for(CredentialPurpose.LOCAL_TEST, "synthetic-pin")
    assert store.get() == "tunnel-key"
    assert store.get_for(CredentialPurpose.LOCAL_TEST) == "synthetic-pin"
    assert store.has(CredentialPurpose.LOCAL_TEST)
    store.delete_for(CredentialPurpose.LOCAL_TEST)
    assert store.get_for(CredentialPurpose.LOCAL_TEST) is None


def test_credential_manager_input_is_limited_to_synthetic_page() -> None:
    class Backend:
        value: str | None = "synthetic-only"

        def get_password(self, _service: str, _username: str) -> str | None:
            return self.value

        def set_password(self, _service: str, _username: str, password: str) -> None:
            self.value = password

        def delete_password(self, _service: str, _username: str) -> None:
            self.value = None

    class Page:
        url = "https://synthetic.invalid/pin"
        value = ""

        def fill(self, value: str) -> None:
            self.value = value

    store = CredentialStore(backend=Backend())
    page = Page()
    fill_synthetic_pin_field(LocalTestCredentialReader(store), page)
    assert page.value == "synthetic-only"
    page.url = "https://id.tbank.ru/auth/step"
    with pytest.raises(ValueError):
        fill_synthetic_pin_field(LocalTestCredentialReader(store), page)


def test_synthetic_provider_reauthenticates_after_independent_session_expiry() -> None:
    class Backend:
        def get_password(self, _service: str, _username: str) -> str | None:
            return "synthetic-only"

        def set_password(self, _service: str, _username: str, _password: str) -> None:
            raise AssertionError("not used")

        def delete_password(self, _service: str, _username: str) -> None:
            raise AssertionError("not used")

    class Locator:
        def __init__(self, page, selector: str) -> None:
            self.page = page
            self.selector = selector

        def count(self) -> int:
            return int(self.page.authenticated and "data-authenticated" in self.selector)

        def fill(self, value: str) -> None:
            self.page.input_value = value

        def click(self) -> None:
            self.page.authenticated = self.page.input_value == "synthetic-only"
            if self.page.authenticated:
                self.page.url = "https://synthetic.invalid/session"

    class SyntheticPage:
        url = "https://synthetic.invalid/login"
        authenticated = False
        input_value = ""

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

    provider = SyntheticCredentialAuthenticationProvider(CredentialStore(backend=Backend()))
    page = SyntheticPage()
    assert not provider.is_authenticated(page)
    assert provider.authenticate(page) is AuthenticationOutcome.AUTHENTICATED
    assert provider.is_authenticated(page)
    page.url = "https://synthetic.invalid:8443/login"
    assert not provider.is_authenticated(page)

    # Simulate the bank ending its browser session after ten minutes; the
    # provider reacquires only its synthetic credential and resumes the test flow.
    page.authenticated = False
    page.url = "https://synthetic.invalid/login"
    assert not provider.is_authenticated(page)
    assert provider.authenticate(page) is AuthenticationOutcome.AUTHENTICATED
    assert provider.is_authenticated(page)


def test_invalid_synthetic_credentials_revoke_access_stop_scheduler_and_allow_local_retry(
    tmp_path,
) -> None:
    class Backend:
        value = "wrong-secret"

        def get_password(self, _service: str, _username: str) -> str | None:
            return self.value

        def set_password(self, _service: str, _username: str, password: str) -> None:
            self.value = password

        def delete_password(self, _service: str, _username: str) -> None:
            self.value = None

    class Locator:
        def __init__(self, page, selector: str) -> None:
            self.page = page
            self.selector = selector

        def count(self) -> int:
            if "data-auth-error" in self.selector:
                return int(self.page.rejected)
            if "data-authenticated" in self.selector:
                return int(self.page.authenticated)
            return 0

        def fill(self, value: str) -> None:
            self.page.input_value = value

        def click(self) -> None:
            self.page.authenticated = self.page.input_value == self.page.accepted_secret
            self.page.rejected = not self.page.authenticated

    class SyntheticPage:
        url = "https://synthetic.invalid/login"
        accepted_secret = "correct-secret"
        input_value = ""
        authenticated = False
        rejected = False

        def locator(self, selector: str) -> Locator:
            return Locator(self, selector)

    now = [1000.0]
    coordinator = LocalSyncCoordinator(tmp_path / "lifecycle.json", clock=lambda: now[0])
    access = AccessManager(
        coordinator,
        owner_pid=123,
        clock=lambda: now[0],
        process_exists=lambda pid: pid == 123,
        process_created_at=lambda pid: float(pid),
        initialize=True,
    )
    access.grant()
    sync_calls: list[int] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: sync_calls.append(1) or True,
        access_allowed=lambda: access.status().pass_access_on,
        mode=SyncMode.HYBRID,
        interval_seconds=900,
        clock=lambda: now[0],
    )
    backend = Backend()
    credentials = CredentialStore(backend=backend)
    provider = SyntheticCredentialAuthenticationProvider(credentials)
    page = SyntheticPage()
    assert provider.authenticate(page) is AuthenticationOutcome.INVALID_CREDENTIALS

    messages: list[str] = []
    assert not handle_authentication_outcome(
        AuthenticationOutcome.INVALID_CREDENTIALS,
        access=access,
        scheduler=scheduler,
        notify=messages.append,
    )
    assert access.status().state is AccessState.AUTH_REQUIRED
    assert scheduler.state == "AUTH_REQUIRED"
    assert not scheduler.request_sync()
    assert "отклонены" in messages[0]
    now[0] = 100_000
    scheduler.run_due(now=now[0])
    assert sync_calls == []

    credentials.set_for(CredentialPurpose.LOCAL_TEST, "correct-secret")
    page.rejected = False
    assert provider.authenticate(page) is AuthenticationOutcome.AUTHENTICATED
    access.grant()  # explicit local re-confirmation after correcting the credential
    assert handle_authentication_outcome(
        AuthenticationOutcome.AUTHENTICATED,
        access=access,
        scheduler=scheduler,
        notify=messages.append,
    )
    scheduler.run_due(now=now[0])
    assert scheduler.state == "idle"
    assert sync_calls == [1]


def test_provider_backend_error_is_contained_and_never_escapes_launcher_boundary() -> None:
    class BrokenBackend:
        def get_password(self, _service: str, _username: str) -> str | None:
            raise RuntimeError("synthetic backend failure")

        def set_password(self, _service: str, _username: str, _password: str) -> None:
            raise AssertionError("not used")

        def delete_password(self, _service: str, _username: str) -> None:
            raise AssertionError("not used")

    class Page:
        url = "https://synthetic.invalid/login"

    provider = SyntheticCredentialAuthenticationProvider(
        CredentialStore(backend=BrokenBackend())
    )
    assert provider.authenticate(Page()) is AuthenticationOutcome.PROVIDER_ERROR


def test_sync_resource_monitor_samples_process_tree_only_on_demand() -> None:
    monitor = SyncResourceMonitor(interval_seconds=0.05)
    monitor.start()
    metrics = monitor.stop()
    assert metrics.peak_ram_mb > 0
    assert metrics.average_cpu_percent >= 0
    assert metrics.peak_process_count >= 1

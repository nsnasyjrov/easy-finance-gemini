from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

from easy_finance.desktop.access_manager import AccessManager
from easy_finance.desktop.activity_journal import ActivityJournal
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import (
    CoordinatorBusy,
    CoordinatorStateUnavailable,
    LocalSyncCoordinator,
    _safe_authorization_diagnostics,
)
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode


def test_activity_journal_allowlists_fields_and_filters(tmp_path) -> None:
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    journal.record(
        "refresh_requested", "mcp", "accepted", request_id="request-1",
        reason="awaiting_local_confirmation",
    )
    journal.record(
        "sync_completed", "scheduled", "success", request_id="request-1",
        run_id="run-1", reason="operations_saved", duration_ms=1250, unsafe="bank value",
    )
    journal.record(
        "mcp_handler_completed", "mcp", "completed", action="get_balances",
        reason="handler_success",
    )

    events = journal.list_events(limit=10, source="mcp")
    assert len(events) == 2
    requested = next(item for item in events if item["event_type"] == "refresh_requested")
    assert requested["request_id"] == "request-1"
    assert requested["reason"] == "awaiting_local_confirmation"
    completed = next(
        item for item in journal.list_events(limit=10)
        if item["event_type"] == "sync_completed"
    )
    assert completed["duration_ms"] == 1250
    assert "unsafe" not in str(journal.list_events(limit=10))
    assert journal.list_events(limit=10, status="success")[0]["event_type"] == "sync_completed"
    mcp_event = journal.list_events(limit=10, source="mcp")[0]
    assert mcp_event["action"] == "get_balances"


def test_activity_journal_access_lifecycle_fields_and_unbounded_export(tmp_path) -> None:
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    for index in range(525):
        journal.record(
            "access_granted", "system", "accepted", reason="user_approved",
            access_id=f"access-{index}", build_id="build-test",
            access_expires_at="2026-12-10T00:00:00+00:00",
            run_id="run-test", unsafe="must-not-be-stored",
        )

    assert len(journal.list_events(limit=500)) == 500
    all_events = journal.list_events(limit=None)
    assert len(all_events) == 525
    event = all_events[0]
    assert event["access_id"] == "access-524"
    assert event["build_id"] == "build-test"
    assert event["access_expires_at"] == "2026-12-10T00:00:00+00:00"
    assert event["run_id"] == "run-test"
    assert "must-not-be-stored" not in str(all_events)


def test_activity_journal_export_contains_safe_lifecycle_fields_as_utf8(tmp_path) -> None:
    from easy_finance.desktop.app import (
        _activity_export_text,
        _select_all_activity_rows,
        _selected_activity_events,
        _write_activity_export,
    )

    event = {
        "occurred_at": "2026-12-09T10:00:00+00:00", "source": "system",
        "event_type": "access_granted", "status": "accepted", "reason": "user_approved",
        "request_id": "request-1", "run_id": "run-1", "build_id": "build-1",
        "access_id": "access-1", "access_expires_at": "2026-12-10T10:00:00+00:00",
        "duration_ms": None, "action": None,
    }
    text = _activity_export_text([event])
    path = tmp_path / "activity.txt"
    _write_activity_export(path, [event])

    assert path.read_bytes().decode("utf-8") == text
    assert "Request ID" in text and "Run ID" in text and "Срок допуска" in text
    assert "user_approved" not in text
    assert "access-1" in text and "build-1" in text

    class SelectionTable:
        def __init__(self) -> None:
            self.selected: tuple[str, ...] = ()

        def get_children(self) -> tuple[str, ...]:
            return ("row-1", "row-2")

        def selection_set(self, row_ids: tuple[str, ...]) -> None:
            self.selected = row_ids

    table = SelectionTable()
    assert _select_all_activity_rows(table) == "break"
    assert table.selected == ("row-1", "row-2")
    selected = _selected_activity_events(
        table.selected, {"row-1": event, "row-2": {**event, "access_id": "access-2"}}
    )
    assert len(selected) == 2
    assert "access-1" in _activity_export_text(selected)
    assert "access-2" in _activity_export_text(selected)


def test_coordinator_preserves_failure_reason_when_state_is_unreadable(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{broken", encoding="utf-8")
    coordinator = LocalSyncCoordinator(path)

    try:
        coordinator.get_access()
    except CoordinatorStateUnavailable as exc:
        assert exc.reason_code == "state_unavailable"
    else:
        raise AssertionError("corrupt coordination state must be reported, not reset")


def test_activity_journal_migrates_existing_schema_and_bounds_duration(tmp_path) -> None:
    path = tmp_path / "activity.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE activity_events (event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, "
            "occurred_epoch REAL NOT NULL, event_type TEXT NOT NULL, source TEXT NOT NULL, "
            "status TEXT NOT NULL, action TEXT, request_id TEXT, run_id TEXT, reason TEXT)"
        )
    journal = ActivityJournal(path)
    journal.record("sync_completed", "scheduled", "success", duration_ms=999_999_999)
    with sqlite3.connect(path) as connection:
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(activity_events)")
        }
    assert {"build_id", "access_id", "access_expires_at"} <= columns
    assert journal.list_events(limit=1)[0]["duration_ms"] is None


def test_authorization_diagnostic_allowlist_discards_untrusted_values() -> None:
    events = _safe_authorization_diagnostics([{
        "event": "state_detected", "source": "mcp", "policy": "existing_session_only",
        "state": "unknown", "form": "login", "provider": "raw-cookie-value",
        "outcome": "auth_required", "reason": "token-value", "duration_ms": 50,
        "raw_response": "must-not-survive",
    }])
    assert events == [{
        "event": "state_detected", "source": "mcp", "policy": "existing_session_only",
        "state": "unknown", "form": "login", "provider": None,
        "outcome": "auth_required", "reason": None, "duration_ms": 50,
    }]


def test_authorization_ui_stabilization_events_survive_safe_allowlist() -> None:
    events = _safe_authorization_diagnostics([
        {
            "event": "authorization_wait_started", "source": "mcp",
            "policy": "bank_supported_quick_access",
            "state": "authentication_required", "form": "login", "duration_ms": 4,
            "url": "https://id.tbank.ru/private?token=must-not-survive",
        },
        {
            "event": "authorization_wait_finished", "source": "mcp",
            "policy": "bank_supported_quick_access",
            "state": "authentication_required", "form": "pin",
            "outcome": "stabilized", "duration_ms": 1_273,
            "raw_response": "must-not-survive",
        },
    ])

    assert events == [
        {
            "event": "authorization_wait_started", "source": "mcp",
            "policy": "bank_supported_quick_access",
            "state": "authentication_required", "form": "login", "duration_ms": 4,
        },
        {
            "event": "authorization_wait_finished", "source": "mcp",
            "policy": "bank_supported_quick_access",
            "state": "authentication_required", "form": "pin",
            "outcome": "stabilized", "duration_ms": 1_273,
        },
    ]


def test_activity_journal_prunes_by_age_and_keeps_a_size_bound(tmp_path) -> None:
    now = [datetime(2026, 12, 5, tzinfo=UTC).timestamp()]
    path = tmp_path / "activity.sqlite3"
    journal = ActivityJournal(path, retention_seconds=60, max_bytes=16 * 1024, clock=lambda: now[0])
    journal.record("sync_started", "scheduled", "started")
    now[0] += 61
    journal.record("sync_started", "scheduled", "started")
    assert len(journal.list_events(limit=10)) == 1
    assert (path.stat().st_size + path.with_name(path.name + "-wal").stat().st_size
            if path.with_name(path.name + "-wal").exists() else path.stat().st_size) <= 16 * 1024


def test_activity_journal_serializes_concurrent_writers(tmp_path) -> None:
    journal = ActivityJournal(tmp_path / "activity.sqlite3")
    def write(index: int) -> str | None:
        return journal.record(
            "sync_started", "scheduled", "started", run_id=f"run-{index}"
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(40)))
    events = journal.list_events(limit=100)
    assert 1 <= len(events) <= 40
    assert len({event["event_id"] for event in events}) == len(events)


def test_journal_failure_does_not_prevent_coordinator_work(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")

    class BrokenJournal:
        def record(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("diagnostic store unavailable")

    coordinator.activity = BrokenJournal()  # type: ignore[assignment]
    assert coordinator.begin_manual_refresh() is True
    coordinator.finish_manual_refresh({"status": "success"})
    assert coordinator.status(last_sync_at=None)["in_progress"] is False


def test_coordinator_exposes_request_lifecycle_without_claiming_acceptance_is_completion(
    tmp_path,
) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json", cooldown_seconds=1)
    request = coordinator.request_from_mcp(locally_enabled=True)
    request_id = request["request_id"]
    assert request["state"] == "awaiting_local_confirmation"
    assert coordinator.refresh_status(request_id)["state"] == "awaiting_local_confirmation"
    access = AccessManager(coordinator)
    access.grant()
    assert coordinator.begin_manual_refresh(
        approve_mcp_request=True, expected_access_id=access.status().grant_id,
    )
    assert coordinator.refresh_status(request_id)["state"] == "running"
    coordinator.finish_manual_refresh({"status": "partial"})
    status = coordinator.refresh_status(request_id)
    assert status["state"] == "partial"
    assert status["completed_at"] is not None
    latest = coordinator.status(last_sync_at=None)
    assert latest["last_sync_source"] == "mcp"
    assert latest["last_sync_outcome"] == "partial"
    assert coordinator.refresh_status("unknown")["state"] == "unavailable"


def test_stale_pending_request_expires_without_starting_sync(tmp_path) -> None:
    now = [datetime(2026, 12, 5, tzinfo=UTC).timestamp()]
    coordinator = LocalSyncCoordinator(
        tmp_path / "state.json", ttl_seconds=60, cooldown_seconds=60, clock=lambda: now[0]
    )
    request = coordinator.request_from_mcp(locally_enabled=True)
    request_id = str(request["request_id"])
    now[0] += 61
    state = coordinator.status(last_sync_at=None)
    assert state["pending_mcp_request"] is False
    assert state["in_progress"] is False
    assert coordinator.refresh_status(request_id)["state"] == "request_expired"


def test_settings_update_validates_all_values_before_atomic_write(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_sync(SyncMode.HYBRID, 900)
    previous = settings.path.read_bytes()
    try:
        settings.update(
            allow_mcp_refresh_requests=True, ttl_seconds=999999,
            sync_mode=SyncMode.ON_DEMAND, sync_interval_seconds=120,
            automatic_sync_paused=True, notifications_enabled=False,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("invalid settings update must be rejected")
    assert settings.path.read_bytes() == previous


def test_scheduler_reports_pause_and_access_skip_reasons() -> None:
    states: list[tuple[str, str | None]] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: False,
        mode=SyncMode.SCHEDULED, interval_seconds=60,
        on_state=lambda item: states.append((item.state, item.reason)),
        clock=lambda: 120,
    )
    scheduler.set_paused(True)
    scheduler.run_due(now=180)
    assert states[-1] == ("paused", "user_paused")
    scheduler.set_paused(False)
    scheduler.run_due(now=240)
    assert states[-1] == ("waiting_access", "local_access_required")


def test_scheduler_does_not_spin_after_auth_required() -> None:
    states: list[tuple[str, str | None]] = []
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True,
        mode=SyncMode.SCHEDULED, interval_seconds=60,
        on_state=lambda item: states.append((item.state, item.reason)),
        clock=lambda: 120,
    )
    scheduler.require_auth()
    scheduler.request_scheduled()
    scheduler.run_due(now=180)
    assert states[-1] == ("AUTH_REQUIRED", "auth_required")
    assert scheduler.next_scheduled_sync_at.timestamp() == 240
    count = len(states)
    scheduler.run_due(now=180)
    assert len(states) == count


def test_scheduler_survives_temporary_coordinator_busy_during_access_check() -> None:
    states: list[tuple[str, str | None]] = []
    attempts = [0]

    def access_allowed() -> bool:
        attempts[0] += 1
        if attempts[0] == 1:
            raise CoordinatorBusy("test lock")
        return True

    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=access_allowed,
        mode=SyncMode.SCHEDULED, interval_seconds=60,
        on_state=lambda item: states.append((item.state, item.reason)),
        clock=lambda: 120,
    )
    scheduler.request_scheduled()
    scheduler.run_due(now=180)
    assert states[-1] == ("waiting_access", "coordinator_busy")
    assert scheduler._pending is True

    scheduler.run_due(now=181)
    assert states[-1] == ("idle", None)
    assert scheduler._pending is False


def test_scheduler_thread_survives_busy_state_and_callback_writes() -> None:
    attempted = Event()
    attempts = [0]

    def access_allowed() -> bool:
        attempts[0] += 1
        attempted.set()
        raise CoordinatorBusy("temporary lock")

    def on_state(_status) -> None:
        raise CoordinatorBusy("journal state lock")

    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=access_allowed,
        mode=SyncMode.ON_DEMAND, interval_seconds=60, on_state=on_state,
    )
    scheduler.start()
    try:
        assert scheduler.request_sync()
        assert attempted.wait(timeout=2)
        assert scheduler._thread is not None and scheduler._thread.is_alive()
        assert scheduler._pending is True
    finally:
        scheduler.close()

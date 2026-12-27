"""Synthetic acceptance tests for scheduler and Telegram review fixes."""

from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from easy_finance.desktop.app import DesktopApplication
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode
from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider
from easy_finance.desktop.telegram.finance import OperationNotice
from easy_finance.desktop.telegram.handlers import OperationalSnapshot, TelegramCommandService
from easy_finance.desktop.telegram.notification_store import NotificationStore
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.financial_domain.engine import Kind

OWNER = dict(chat_type="private", chat_id=7, user_id=7, bot_id=70)
NOW = datetime(2026, 12, 27, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize("mode", list(SyncMode))
def test_blocked_retry_only_changes_state_when_request_is_accepted(mode):
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: False, access_allowed=lambda: True, mode=mode, clock=lambda: 1000,
    )
    scheduler.state = "blocked"
    accepted = scheduler.request_sync(clear_blocked=True)
    supported = mode in {SyncMode.HYBRID, SyncMode.ON_DEMAND}
    assert accepted is supported
    assert scheduler.state == ("idle" if supported else "blocked")
    assert scheduler._pending is supported


@pytest.mark.parametrize("guard", ["_running", "_pending", "_closed", "auth"])
def test_blocked_retry_preserves_rejection_state(guard):
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True, mode=SyncMode.HYBRID,
    )
    scheduler.state = "AUTH_REQUIRED" if guard == "auth" else "blocked"
    if guard != "auth":
        setattr(scheduler, guard, True)
    assert not scheduler.request_sync(clear_blocked=True)
    assert scheduler.state == ("AUTH_REQUIRED" if guard == "auth" else "blocked")


def test_concurrent_blocked_retries_queue_only_one_request():
    scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True, mode=SyncMode.HYBRID,
    )
    scheduler.state = "blocked"
    barrier = Barrier(8)

    def request(_):
        barrier.wait(timeout=5)
        return scheduler.request_sync(clear_blocked=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(request, range(8)))
    assert results.count(True) == 1
    assert scheduler.state == "idle" and scheduler._pending


def test_access_update_keeps_last_notice_and_scheduler_data():
    app = DesktopApplication.__new__(DesktopApplication)
    app.settings = Mock(access_control_enabled=lambda: True, automatic_sync_paused=lambda: False)
    app.access = Mock(status=lambda: SimpleNamespace(
        state="AUTHORIZED", remaining_seconds=60, pass_access_on=True, reason_code=None,
    ))
    app.scheduler = AutonomousSyncScheduler(
        sync_action=lambda: True, access_allowed=lambda: True, mode=SyncMode.HYBRID,
    )
    app.telegram_status_provider = CachedOperationalStatusProvider()
    app.telegram_status_provider.update(OperationalSnapshot(
        True, True, "LOCKED", None, NOW, "partial", "Сохранённая сводка",
        scheduler_state="idle", sync_mode=SyncMode.HYBRID, sync_interval_seconds=900,
    ))
    assert app._scheduler_access_allowed()
    status = app.telegram_status_provider.snapshot()
    assert status.access_state == "AUTHORIZED"
    assert status.last_sync_notice == "Сохранённая сводка"
    assert status.sync_mode == SyncMode.HYBRID
    assert status.next_sync_at == app.scheduler.next_scheduled_sync_at


@pytest.mark.parametrize("toast", ["disabled", "raises"])
def test_desktop_outage_is_confirmed_without_a_successful_toast(toast):
    app = DesktopApplication.__new__(DesktopApplication)
    app.settings = Mock(notifications_enabled=lambda: toast != "disabled")
    app.icon = Mock()
    app.icon.notify.side_effect = RuntimeError("synthetic toast failure")
    policy = OperationalNotifications()
    app._telegram_notifications = policy
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=0)
    policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=10)
    assert policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=100)
    app._report_telegram_outage()
    assert not policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=101)
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=110)
    assert policy.peek() is NotificationKind.TELEGRAM
    policy.acknowledge()
    policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=120)
    assert policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=210)
    app._report_telegram_outage()
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=220)
    assert policy.peek() is None


def test_late_operation_survives_restart_without_replaying_initial_history(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    old = OperationNotice("old", "booked", Kind.PURCHASE, "Synthetic", Decimal("1"),
                          NOW - timedelta(days=1))
    late = OperationNotice("late", "booked", Kind.PURCHASE, "Synthetic", Decimal("2"),
                           NOW - timedelta(hours=3))
    assert not NotificationStore(path).observe((7, 70), [old], now=NOW.timestamp(),
                                               enabled=lambda _: True)
    found = NotificationStore(path).observe((7, 70), [late, old], now=NOW.timestamp(),
                                            enabled=lambda _: True)
    assert list(found.values()) == [late]


def test_legacy_ledger_migrates_seeded_owner_without_replaying_history(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    owner = hashlib.sha256(b"7:70").hexdigest()
    old_event = hashlib.sha256(b"old:booked").hexdigest()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE telegram_delivery_meta (singleton INTEGER PRIMARY KEY, "
                   "owner TEXT NOT NULL, baseline REAL NOT NULL, last_success REAL, "
                   "last_reason TEXT, blocked_until REAL NOT NULL DEFAULT 0)")
        db.execute("INSERT INTO telegram_delivery_meta(singleton,owner,baseline) VALUES (1,?,?)",
                   (owner, NOW.timestamp()))
        db.execute("CREATE TABLE telegram_delivery (owner TEXT NOT NULL, event TEXT NOT NULL, "
                   "state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, "
                   "due REAL NOT NULL DEFAULT 0, reason TEXT, PRIMARY KEY(owner,event))")
        db.execute("INSERT INTO telegram_delivery(owner,event,state) VALUES (?,?,'skipped')",
                   (owner, old_event))
    old = OperationNotice("old", "booked", Kind.PURCHASE, "Synthetic", Decimal("1"),
                          NOW - timedelta(days=1))
    late = OperationNotice("late", "booked", Kind.PURCHASE, "Synthetic", Decimal("2"),
                           NOW - timedelta(hours=3))
    found = NotificationStore(path).observe((7, 70), [old, late], now=NOW.timestamp(),
                                            enabled=lambda _: True)
    assert list(found.values()) == [late]


def test_partial_deduplication_does_not_depend_on_russian_heading(tmp_path):
    store = NotificationStore(tmp_path / "ledger.sqlite3")
    binding = (7, 70)
    store.observe(binding, (), now=100, enabled=lambda _: True)

    def enqueue(run, new_state=False, title="Incomplete", details="Synthetic count: 2"):
        return store.enqueue_sync(
            binding, run_id=run, kind="sync_failed", text=f"{title}\n{details}", bindings={},
            reasons={}, digest="same", with_balance=False, new_state=new_state,
            sync_outcome="partial",
        )

    assert enqueue("first") is not None
    assert enqueue("second", title="Partial result") is None
    assert enqueue("third", new_state=True) is not None
    assert enqueue("fourth", details="Synthetic count: 3") is not None


def test_notification_dispatch_retains_the_sync_outcome():
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    policy.observe({"last_sync_run_id": "synthetic", "last_sync_outcome": "partial"},
                   authorized=True)
    assert policy.peek() is NotificationKind.SYNC_FAILED
    assert policy.sync_outcome() == "partial"
    policy.acknowledge()
    assert policy.sync_outcome() is None


def make_service(status, **callbacks):
    provider = CachedOperationalStatusProvider()
    provider.update(status)
    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70), status_provider=provider,
        finance=SimpleNamespace(zone=UTC),
        **callbacks,
    )
    return service, provider


def base_status(**kwargs):
    return OperationalSnapshot(True, True, "AUTHORIZED", 60, NOW, "partial", "Сводка", **kwargs)


@pytest.mark.parametrize(("state", "mode", "paused", "expected"), [
    ("waiting", SyncMode.HYBRID, False, "27.12 10:00"),
    ("waiting", SyncMode.HYBRID, True, "на паузе"),
    ("running", SyncMode.HYBRID, False, "выполняется сейчас"),
    ("AUTH_REQUIRED", SyncMode.HYBRID, False, "требуется вход в банк"),
    ("blocked", SyncMode.HYBRID, False, "заблокирован после ошибки"),
    ("waiting", SyncMode.MANUAL, False, "только вручную"),
    ("waiting", SyncMode.ON_DEMAND, False, "только вручную"),
])
def test_sync_screen_explains_next_run(state, mode, paused, expected):
    status = base_status(scheduler_state=state, sync_mode=mode, sync_interval_seconds=3600,
                         sync_paused=paused, next_sync_at=NOW)
    service, _ = make_service(status)
    reply = service.handle_callback("v1:sync:0", **OWNER)
    assert f"Следующий запуск: {expected}" in reply.text
    assert "Сводка" in reply.text and "Частично" in reply.text


def test_refresh_rejection_keeps_full_screen_and_checks_owner():
    request = Mock(return_value=False)
    service, _ = make_service(base_status(scheduler_state="running", sync_mode=SyncMode.HYBRID),
                              request_sync=request)
    assert service.handle_callback("v1:sync:refresh", **{**OWNER, "user_id": 8}) is None
    request.assert_not_called()
    reply = service.handle_callback("v1:sync:refresh", **OWNER)
    assert "уже" in reply.text.lower() and "Следующий запуск" in reply.text
    assert "Сводка" in reply.text
    request.assert_called_once()


@pytest.mark.parametrize(("state", "mode", "message"), [
    ("AUTH_REQUIRED", SyncMode.HYBRID, "Требуется вход"),
    ("idle", SyncMode.SCHEDULED, "не поддерживает"),
])
def test_refresh_rejection_explains_auth_and_unsupported_mode(state, mode, message):
    service, _ = make_service(base_status(scheduler_state=state, sync_mode=mode),
                              request_sync=lambda: False)
    reply = service.handle_callback("v1:sync:refresh", **OWNER)
    assert message in reply.text and "Следующий запуск" in reply.text


def test_pause_and_resume_refresh_the_screen(tmp_path):
    app = DesktopApplication.__new__(DesktopApplication)
    app.settings = DesktopSettings(tmp_path / "settings.json")
    app.settings.set_sync(SyncMode.HYBRID, 3600)
    app.scheduler = AutonomousSyncScheduler(sync_action=lambda: True, access_allowed=lambda: True,
                                            mode=SyncMode.HYBRID, interval_seconds=3600)
    service, provider = make_service(base_status(), sync_preferences=app._telegram_sync_preferences,
                                     set_sync_paused=app._set_telegram_sync_paused)
    app.telegram_status_provider = provider
    provider.update_scheduler(app.scheduler.snapshot())
    paused = service.handle_callback("v1:sync:pause:off", **OWNER)
    assert "Следующий запуск: на паузе" in paused.text
    assert app.settings.automatic_sync_paused()
    app.scheduler.run_due(now=app.scheduler.next_scheduled_sync_at.timestamp())
    assert app.scheduler.state == "paused"
    resumed = service.handle_callback("v1:sync:pause:on", **OWNER)
    assert "Следующий запуск: на паузе" not in resumed.text
    assert not app.settings.automatic_sync_paused()
    assert "устарела" in service.handle_callback("v1:sync:pause:on", **OWNER).text


def test_interval_selection_updates_schedule_and_rejects_stale_or_unauthorized(tmp_path):
    app = DesktopApplication.__new__(DesktopApplication)
    app.settings = DesktopSettings(tmp_path / "settings.json")
    app.settings.set_sync(SyncMode.HYBRID, 3600)
    scheduler = AutonomousSyncScheduler(sync_action=lambda: True, access_allowed=lambda: True,
                                        mode=SyncMode.HYBRID, interval_seconds=3600,
                                        clock=lambda: NOW.timestamp())
    app.scheduler = scheduler
    status = base_status(scheduler_state="waiting", sync_mode=SyncMode.HYBRID,
                         sync_interval_seconds=3600, next_sync_at=NOW + timedelta(hours=1))
    service, provider = make_service(status, sync_preferences=app._telegram_sync_preferences,
                                     set_sync_preferences=app._set_telegram_sync_preferences,
                                     set_sync_paused=app._set_telegram_sync_paused)
    app.telegram_status_provider = provider
    assert service.handle_callback("v1:sync:interval:3600:7200",
                                   **{**OWNER, "user_id": 8}) is None
    assert scheduler.interval_seconds == 3600
    menu = service.handle_callback("v1:sync:intervals", **OWNER)
    assert ("2 ч", "v1:sync:interval:3600:7200") in menu.settings_buttons
    reply = service.handle_callback("v1:sync:interval:3600:7200", **OWNER)
    assert scheduler.next_scheduled_sync_at == NOW + timedelta(hours=2)
    assert app.settings.sync_interval_seconds() == 7200
    assert "27.12 12:00" in reply.text
    stale = service.handle_callback("v1:sync:interval:3600:900", **OWNER)
    assert "устарела" in stale.text.lower() and "27.12 12:00" in stale.text
    assert scheduler.interval_seconds == 7200

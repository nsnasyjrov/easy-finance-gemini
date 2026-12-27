from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest

from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler, SyncMode
from easy_finance.desktop.telegram.finance import OperationNotice
from easy_finance.desktop.telegram.notification_store import NotificationStore
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.financial_domain.engine import Kind
from easy_finance.services.tbank_capture import TBankCapture
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import persist_capture


@pytest.mark.parametrize("raises", [False, True])
def test_blocked_scheduler_accepts_explicit_retry(raises: bool) -> None:
    action = Mock(side_effect=RuntimeError if raises else None, return_value=False)
    events = []
    scheduler = AutonomousSyncScheduler(
        sync_action=action, access_allowed=lambda: True, mode=SyncMode.HYBRID,
        clock=lambda: 1000, on_state=events.append,
    )
    assert scheduler.request_sync()
    scheduler.run_due()
    assert scheduler.state == "blocked"
    assert not scheduler.request_sync()
    assert scheduler.clear_blocked()
    assert scheduler.state == "idle"
    assert events[-1].state == "idle"
    assert scheduler.request_sync()


def test_pause_holds_an_already_pending_request() -> None:
    action = Mock(return_value=True)
    scheduler = AutonomousSyncScheduler(
        sync_action=action, access_allowed=lambda: True, mode=SyncMode.HYBRID,
        clock=lambda: 1000,
    )
    assert scheduler.request_sync()
    scheduler.set_paused(True)
    scheduler.run_due()
    action.assert_not_called()
    scheduler.set_paused(False)
    scheduler.run_due()
    action.assert_called_once()


def test_failed_commit_is_failed_but_incomplete_saved_capture_is_partial(tmp_path, monkeypatch):
    def capture() -> TBankCapture:
        result = TBankCapture()
        result.accounts_status.status = "success"
        result.operations_status.status = "success"
        result.accounts_data_received_at = datetime(2026, 1, 1, tzinfo=UTC)
        result.operations_data_received_at = result.accounts_data_received_at
        result.history_has_more = True
        return result

    repository = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    failed = capture()
    with monkeypatch.context() as patch:
        patch.setattr(repository, "save_bank_sync", Mock(side_effect=OSError))
        result = persist_capture(repository, failed)
    assert result["status"] == "failed"
    assert result["sync_lifecycle"]["persistence_state"] == "failed"
    assert any(event.get("reason") == "sqlite_commit_failed" for event in failed.stage_events)
    saved = persist_capture(repository, capture())
    assert saved["status"] == "partial"
    assert saved["sync_lifecycle"]["persistence_state"] == "saved"


def test_telegram_flaps_require_confirmed_outage_and_obey_cooldown() -> None:
    policy = OperationalNotifications()
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=0)
    for i in range(7):
        start = 10 + i * 10
        assert not policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=start)
        policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=start + 1)
        assert policy.peek() is None
    policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=100)
    assert policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=190)
    policy.confirm_telegram_disconnect()
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=200)
    assert policy.peek() is NotificationKind.TELEGRAM
    policy.acknowledge()
    policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=300)
    assert policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=400)
    policy.confirm_telegram_disconnect()
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=410)
    assert policy.peek() is None
    policy.observe_channels(mcp_ready=True, telegram_healthy=False, now=2100)
    policy.observe_channels(mcp_ready=True, telegram_healthy=True, now=2300)
    assert policy.peek() is None


def test_identical_partial_sync_is_suppressed_until_content_or_state_changes(tmp_path) -> None:
    store = NotificationStore(tmp_path / "ledger.sqlite3")
    binding = (1, 2)
    store.observe(binding, (), now=100, enabled=lambda _: True)

    def enqueue(run: str, digest: str = "a", new_state: bool = False) -> str | None:
        return store.enqueue_sync(
            binding, run_id=run, kind=NotificationKind.SYNC_FAILED.value,
            text="ℹ️ Синхронизация частичная\nСчета · 10/15", bindings={}, reasons={},
            digest=digest, with_balance=True, balance_run_id=run + "-balance",
            new_state=new_state, sync_outcome="partial",
        )

    first = enqueue("first")
    assert first is not None
    assert enqueue("first") == first
    assert enqueue("second") is None
    assert enqueue("third", "b") is not None
    assert enqueue("fourth", "b", new_state=True) is not None


def test_late_operation_is_marked_without_replaying_initial_history(tmp_path) -> None:
    now = datetime(2026, 12, 27, 10, 15, tzinfo=UTC)
    old = OperationNotice("old", "booked", Kind.PURCHASE, "Покупка", Decimal("1"),
                          now - timedelta(days=1))
    late = OperationNotice("late", "booked", Kind.PURCHASE, "Покупка", Decimal("2"),
                           now - timedelta(hours=3))
    store = NotificationStore(tmp_path / "ledger.sqlite3")
    binding = (1, 2)
    assert not store.observe(binding, [old], now=now.timestamp(), enabled=lambda _: True)
    found = store.observe(binding, [late, old], now=now.timestamp(), enabled=lambda _: True)
    assert list(found.values()) == [late]
    assert late.notification_text(now=now, timezone="Europe/Moscow").startswith(
        "Догружена · операция от 27.12 10:15\n"
    )
    assert late.notification_text(now=late.occurred_at, timezone="UTC") == "Покупка"

"""Synthetic regressions for priority account and delivery review findings."""

from __future__ import annotations

import json
import multiprocessing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram import desktop_controller
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.notifications import NotificationKind
from easy_finance.desktop.telegram.priority_accounts import (
    priority_balance_notice,
    resolve_priority_account_ids,
)
from easy_finance.storage.repository import SQLiteRepository


def _account(identifier: str, name: str = "Example Daily", currency: str = "RUB") -> dict[str, str]:
    return {
        "id": identifier,
        "name": name,
        "institution_id": "tbank",
        "account_type": "Current",
        "currency": currency,
    }


def test_saved_binding_is_never_replaced_by_a_new_exact_match() -> None:
    resolution = resolve_priority_account_ids(
        [_account("synthetic-new"), _account("synthetic-alt", "Example Credit")],
        {"b": "synthetic-old", "k": "synthetic-alt"},
    )
    assert resolution.account_ids == {"k": "synthetic-alt"}
    assert resolution.reasons["b"] == "priority_account_binding_invalid"


def _write_preference(path: str, setting: str, barrier: object) -> None:
    settings = DesktopSettings(Path(path))
    barrier.wait(timeout=20)  # type: ignore[attr-defined]
    for _ in range(60):
        if setting == "telegram":
            settings.set_telegram_enabled(True)
        else:
            settings.set_automatic_sync_paused(True)


def test_settings_writers_preserve_each_other_and_unknown_fields(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"future_setting": {"enabled": True},
                                "CONTROL_PLANE_API_KEY": "synthetic-secret"}), encoding="utf-8")
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    processes = [
        ctx.Process(target=_write_preference, args=(str(path), name, barrier))
        for name in ("telegram", "scheduler")
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
    assert [process.exitcode for process in processes] == [0, 0]
    result = json.loads(path.read_text(encoding="utf-8"))
    assert result["telegram_enabled"] is True
    assert result["automatic_sync_paused"] is True
    assert result["future_setting"] == {"enabled": True}
    assert "CONTROL_PLANE_API_KEY" not in result


def _fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = tmp_path / "synthetic.sqlite3"
    repository = SQLiteRepository(database)
    with repository._connect() as db:
        for identifier, name in (
            ("synthetic-base", "Example Daily"),
            ("synthetic-alt", "Example Credit"),
            ("synthetic-other", "Other"),
        ):
            db.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                (identifier, "synthetic", "tbank", name, "Current", "RUB", None, "now"),
            )
        for run, amount in (("A", "10"), ("B", "20"), ("empty", None), ("C", "10")):
            db.execute(
                """INSERT INTO sync_runs
                (id,started_at,completed_at,status,accounts_status,operations_status,
                 accounts_complete,operations_complete,account_rows_received,accounts_parsed,
                 operation_rows_received,operations_parsed,operations_unusable,identity_conflicts)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (run, "now", "now", "partial", "partial", "success", 0, 1, 2, 2, 0, 0, 0, 0),
            )
            if amount is not None:
                for account_id, value in (
                    ("synthetic-base", amount),
                    ("synthetic-alt", "5"),
                    ("synthetic-other", "99999"),
                ):
                    db.execute(
                        "INSERT INTO balance_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            f"{run}-{account_id}",
                            run,
                            account_id,
                            value,
                            "RUB",
                            None,
                            None,
                            None,
                            None,
                            "2026-01-01T10:00:00+00:00",
                        ),
                    )
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, True)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    state = {
        "last_balance_sync_id": "A",
        "last_sync_run_id": "local-A",
        "last_sync_outcome": "partial",
    }
    monkeypatch.setattr(coordinator, "status", lambda **_: state)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", send)

    def controller():
        result = desktop_controller.TelegramDesktopController(
            settings=settings,
            credentials=MagicMock(get_for=lambda _: "synthetic-token"),
            coordinator=coordinator,
            status_provider=MagicMock(),
            database=database,
        )
        monkeypatch.setattr(result, "can_notify_bank_auth", lambda: True)
        monkeypatch.setattr(result.worker, "snapshot", lambda: MagicMock(is_healthy=lambda: True))
        return result

    return settings, repository, state, send, controller


def _join(controller) -> None:
    thread = controller._notification_thread
    assert thread is not None
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_invalid_saved_binding_is_preserved_and_not_disclosed(tmp_path, monkeypatch) -> None:
    settings, _, state, _, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids({"b": "synthetic-deleted"})
    controller = make()
    _, notice, _ = controller._priority_balance_state(state)
    assert settings.telegram_priority_account_ids()["b"] == "synthetic-deleted"
    assert "Example Daily · 10 ₽" not in notice.text
    assert "b" not in controller._priority_callback_account_ids()


def test_delayed_partial_sync_uses_its_own_snapshot(tmp_path, monkeypatch) -> None:
    _, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл A", sync_run_id="local-A",
        balance_sync_id="A"
    )
    _join(controller)
    text = send.await_args.args[3]
    assert "Частичный цикл A" in text and "10 ₽" in text and "20 ₽" not in text
    assert "99999" not in text


def test_combined_retry_after_restart_preserves_original_message(tmp_path, monkeypatch) -> None:
    _, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл A", sync_run_id="local-A",
        balance_sync_id="A"
    )
    _join(controller)
    original = send.await_args.args[3]
    assert "Частичный цикл A" in original and "10 ₽" in original
    with controller._delivery_store._connect() as db:
        db.execute("UPDATE telegram_delivery SET due=0 WHERE state='pending'")
        db.execute("UPDATE telegram_delivery_meta SET blocked_until=0")
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    send.side_effect = None
    restarted = make()
    restarted._deliver_financial_notifications(test=False)
    attempts = [call.args[3] for call in send.await_args_list]
    assert attempts[:2] == [original, original]
    assert len(attempts) == 3 and "20 ₽" in attempts[2]


@pytest.mark.parametrize("sync_enabled,balance_enabled", [(False, True), (True, True)])
def test_new_balance_pending_gets_first_attempt_without_sync_queue(
    tmp_path, monkeypatch, sync_enabled, balance_enabled
) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, sync_enabled)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, balance_enabled)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1
    assert "20 ₽" in send.await_args.args[3] and "99999" not in send.await_args.args[3]


def test_sync_only_does_not_add_balances(tmp_path, monkeypatch) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, False)
    controller = make()
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл A", sync_run_id="local-A",
        balance_sync_id="A"
    )
    _join(controller)
    assert send.await_args.args[3] == "Частичный цикл A"


def test_no_accounts_snapshot_does_not_change_balance_fingerprint(tmp_path, monkeypatch) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, False)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="empty", last_sync_run_id="local-empty")
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="C", last_sync_run_id="local-C")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 0


def test_balance_fields_keep_their_meaning_and_require_currency() -> None:
    notice = priority_balance_notice(
        [
            {"account_id": "a", "available_balance": "12", "available_currency": "RUB"},
            {"account_id": "k", "money_amount": "7", "money_currency": "RUB"},
        ],
        {"b": "a", "k": "k"},
        {},
        other_accounts_incomplete=False,
    )
    assert "Доступно" in notice.text and "Остаток" in notice.text
    assert "Собственные средства" not in notice.text
    missing = priority_balance_notice(
        [{"account_id": "a", "own_funds": "12", "own_funds_currency": None}],
        {"b": "a"},
        {},
        other_accounts_incomplete=False,
    )
    assert "12 ₽" not in missing.text


def test_explicit_rebind_accepts_only_one_exact_local_match(tmp_path, monkeypatch) -> None:
    settings, repository, _, _, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids({"b": "synthetic-deleted"})
    controller = make()
    assert controller.rebind_priority_account("b") is True
    assert settings.telegram_priority_account_ids()["b"] == "synthetic-base"
    with repository._connect() as db:
        db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
            (
                "synthetic-duplicate", "synthetic", "tbank", "Example Daily",
                "Current", "RUB", None, "now",
            ),
        )
    assert controller.rebind_priority_account("b") is False
    assert settings.telegram_priority_account_ids()["b"] == "synthetic-base"


def test_partial_snapshot_tracks_only_confirmed_target_changes(tmp_path, monkeypatch) -> None:
    settings, repository, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, False)
    with repository._connect() as db:
        db.execute(
            "DELETE FROM balance_snapshots WHERE sync_run_id='B' AND account_id='synthetic-alt'"
        )
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1
    assert "20 ₽" in send.await_args.args[3]
    state.update(last_balance_sync_id="C", last_sync_run_id="local-C")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 2
    assert "10 ₽" in send.await_args.args[3]


def test_missing_one_target_does_not_count_as_a_change(tmp_path, monkeypatch) -> None:
    settings, repository, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, False)
    with repository._connect() as db:
        db.execute(
            "DELETE FROM balance_snapshots WHERE sync_run_id='B' AND account_id='synthetic-alt'"
        )
        db.execute(
            "UPDATE balance_snapshots SET available_balance='10' "
            "WHERE sync_run_id='B' AND account_id='synthetic-base'"
        )
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="C", last_sync_run_id="local-C")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 0


def test_malformed_saved_binding_fails_closed_without_replacement(tmp_path, monkeypatch) -> None:
    settings, _, state, _, make = _fixture(tmp_path, monkeypatch)
    settings.path.write_text(
        json.dumps({"telegram_priority_account_ids": {"b": 123}}), encoding="utf-8"
    )
    controller = make()
    _, notice, _ = controller._priority_balance_state(state)
    assert "Example Daily · 10 ₽" not in notice.text
    assert (
        json.loads(settings.path.read_text(encoding="utf-8"))["telegram_priority_account_ids"]["b"]
        == 123
    )


@pytest.mark.parametrize("sync_enabled", [False, True])
def test_balance_first_attempt_and_retry_without_sync_event(
    tmp_path, monkeypatch, sync_enabled
) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, sync_enabled)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1
    original = send.await_args.args[3]
    assert "20 ₽" in original
    with controller._delivery_store._connect() as db:
        db.execute("UPDATE telegram_delivery SET due=0 WHERE state='pending'")
        db.execute("UPDATE telegram_delivery_meta SET blocked_until=0")
    send.side_effect = None
    make()._deliver_financial_notifications(test=False)
    assert send.await_count == 2 and send.await_args.args[3] == original
    make()._deliver_financial_notifications(test=False)
    assert send.await_count == 2


def test_combined_sync_deduplicates_repeated_queue_and_balance_scan(tmp_path, monkeypatch) -> None:
    _, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл B", sync_run_id="local-B",
        balance_sync_id="B"
    )
    _join(controller)
    assert "20 ₽" in send.await_args.args[3]
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл B", sync_run_id="local-B",
        balance_sync_id="B"
    )
    _join(controller)
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1


def test_sync_payload_is_captured_before_worker_restart(tmp_path, monkeypatch) -> None:
    _, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Частичный цикл A", sync_run_id="local-A",
        balance_sync_id="A"
    )
    _join(controller)
    first = send.await_args.args[3]
    with controller._delivery_store._connect() as db:
        db.execute("UPDATE telegram_delivery SET due=0 WHERE state='pending'")
        db.execute("UPDATE telegram_delivery_meta SET blocked_until=0")
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    send.side_effect = None
    restarted = make()
    # Do not observe a new balance event in this check.
    state["in_progress"] = True
    restarted._deliver_financial_notifications(test=False)
    assert send.await_count == 2 and send.await_args.args[3] == first


def test_balance_sent_before_sync_notice_is_not_repeated(tmp_path, monkeypatch) -> None:
    _, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    controller._deliver_financial_notifications(test=False)
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1 and "20 ₽" in send.await_args.args[3]
    assert controller.queue_notification(NotificationKind.SYNC_FAILED, text="Частичный цикл B",
                                         sync_run_id="local-B", balance_sync_id="B")
    _join(controller)
    assert send.await_count == 2 and send.await_args.args[3] == "Частичный цикл B"
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 2


def test_operational_queue_keeps_each_run_id() -> None:
    from easy_finance.desktop.telegram.notifications import OperationalNotifications

    notifications = OperationalNotifications()
    notifications.observe({"last_sync_run_id": "initial"}, authorized=True)
    notifications.observe({"last_sync_run_id": "local-A", "last_balance_sync_id": "A",
                           "last_sync_outcome": "failed"}, authorized=True)
    notifications.observe({"last_sync_run_id": "local-B", "last_balance_sync_id": "B",
                           "last_sync_outcome": "partial"}, authorized=True)
    assert notifications.sync_run_id() == "local-A"
    assert notifications.balance_sync_id() == "A"
    notifications.acknowledge()
    assert notifications.sync_run_id() == "local-B"
    assert notifications.balance_sync_id() == "B"


def test_newly_confirmed_target_balance_is_reported(tmp_path, monkeypatch) -> None:
    """A target confirmed for the first time must not be hidden by an unchanged sibling."""
    settings, repository, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, False)
    with repository._connect() as db:
        db.execute(
            "DELETE FROM balance_snapshots WHERE sync_run_id='A' AND account_id='synthetic-alt'"
        )
        db.execute(
            "UPDATE balance_snapshots SET available_balance='10' "
            "WHERE sync_run_id='B' AND account_id='synthetic-base'"
        )
    controller = make()
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B")
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 1
    text = send.await_args.args[3]
    assert "Example Daily · 10 ₽" in text
    assert "Example Credit · 5 ₽" in text


def test_failed_run_without_bank_sync_id_delivers_notice_without_balances(
    tmp_path, monkeypatch
) -> None:
    """A run that was never persisted has no snapshot ID; the notice must still arrive."""
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    state.update(
        last_sync_outcome="failed", last_balance_sync_id=None, last_sync_run_id="local-F"
    )
    controller = make()

    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="⚠️ Синхронизация не завершена",
        sync_run_id="local-F", balance_sync_id=None,
    )
    _join(controller)

    assert send.await_count == 1
    text = send.await_args.args[3]
    assert text == "⚠️ Синхронизация не завершена"
    assert "Приоритетные счета" not in text
    # No snapshot of any other cycle may be read for this event.
    assert "10 ₽" not in text and "5 ₽" not in text
    assert "reply_markup" not in send.await_args.kwargs


def test_operational_queue_never_substitutes_the_local_run_for_a_snapshot(tmp_path) -> None:
    from easy_finance.desktop.telegram.notifications import OperationalNotifications

    notifications = OperationalNotifications()
    notifications.observe({"last_sync_run_id": "initial"}, authorized=True)
    notifications.observe(
        {"last_sync_run_id": "local-F", "last_sync_outcome": "failed"}, authorized=True
    )

    assert notifications.sync_run_id() == "local-F"
    assert notifications.balance_sync_id() is None
    assert notifications.notice() is not None


def test_failed_and_saved_runs_keep_separate_delivery_events(tmp_path, monkeypatch) -> None:
    """The event key follows the local run; balances follow the persistence run only."""
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()

    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Цикл без записи", sync_run_id="local-F",
        balance_sync_id=None,
    )
    _join(controller)
    assert send.await_count == 1
    assert send.await_args.args[3] == "Цикл без записи"

    state.update(last_balance_sync_id="A", last_sync_run_id="local-A")
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="Цикл с записью", sync_run_id="local-A",
        balance_sync_id="A",
    )
    _join(controller)
    assert send.await_count == 2
    combined = send.await_args.args[3]
    assert combined.startswith("Цикл с записью")
    assert "Example Daily · 10 ₽" in combined
    assert "reply_markup" in send.await_args.kwargs


def test_existing_delivery_ledger_keeps_its_nine_columns(tmp_path) -> None:
    """An older local ledger must keep working after the identifier split."""
    import sqlite3

    from easy_finance.desktop.telegram.notification_store import NotificationStore, _key

    path = tmp_path / "journal.sqlite3"
    binding = (7, 70)
    owner = _key("7:70")
    with sqlite3.connect(path) as db:
        db.execute("""CREATE TABLE telegram_sync_payload (
            owner TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
            kind TEXT NOT NULL, text TEXT NOT NULL, bindings TEXT NOT NULL,
            reasons TEXT NOT NULL, digest TEXT, with_balance INTEGER NOT NULL,
            PRIMARY KEY(owner,event))""")
    store = NotificationStore(path)
    store.observe(binding, (), now=0.0, enabled=lambda _: False)

    event = store.enqueue_sync(
        binding, run_id="local-A", kind="sync_failed", text="Цикл A", bindings={"b": "x"},
        reasons={}, digest="digest", with_balance=True, balance_run_id="A",
    )
    pending = store.pending_sync(binding, now=1.0)

    assert [delivery.event for delivery in pending] == [event]
    assert pending[0].run_id == "local-A"
    assert pending[0].balance_run_id == "A"
    assert pending[0].with_balance is True
    assert store.has_sync_delivery(binding, "A") is True
    assert store.has_sync_delivery(binding, "local-A") is False
    with sqlite3.connect(path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(telegram_sync_payload)")}
    assert len(columns) == 9 and "balance_run_id" not in columns
    assert owner


def test_run_without_snapshot_id_is_never_enqueued_with_balances(tmp_path) -> None:
    from easy_finance.desktop.telegram.notification_store import NotificationStore

    store = NotificationStore(tmp_path / "journal.sqlite3")
    binding = (7, 70)
    store.observe(binding, (), now=0.0, enabled=lambda _: False)

    store.enqueue_sync(
        binding, run_id="local-F", kind="sync_failed", text="Цикл без записи",
        bindings={"b": "x"}, reasons={"b": "priority_account_not_found"}, digest="digest",
        with_balance=True, balance_run_id=None,
    )
    delivery = store.pending_sync(binding, now=1.0)[0]

    assert delivery.with_balance is False
    assert delivery.balance_run_id is None
    assert delivery.bindings == {} and delivery.reasons == {}
    assert delivery.digest is None
    assert delivery.text == "Цикл без записи"

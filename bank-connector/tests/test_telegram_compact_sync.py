"""Synthetic capture-to-Telegram coverage for compact sync notices."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram import desktop_controller
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.services.tbank_capture import ACCOUNTS_PATH, OPERATIONS_PATH, TBankCapture
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import persist_capture


class SyntheticResponse:
    def __init__(self, path, rows):
        self.url = "https://www.tbank.ru" + path
        self.request = SimpleNamespace(method="GET")
        self.status = 200
        self.headers = {"content-type": "application/json"}
        self._body = json.dumps({"payload": rows}).encode()

    def body(self):
        return self._body


def account(name, currency=None, amount="10"):
    row = {
        "id": "synthetic-" + name,
        "name": name,
        "accountType": "Current",
        "availableBalance": {"amount": amount},
    }
    if currency:
        row["currency"] = currency
    return row


def capture_rows(rows):
    capture = TBankCapture()
    capture.on_response(SyntheticResponse(ACCOUNTS_PATH, rows))
    capture.on_response(SyntheticResponse(OPERATIONS_PATH, []))
    return capture


def test_partial_capture_reports_safe_name_type_candidates_without_assuming_currency():
    rows = [account("Example Daily", "RUB"), account("Example Credit", "RUB")]
    rows += [account(f"Other {n}", "RUB") for n in range(9)]
    rows += [account(f"Unknown {n}") for n in range(4)]
    capture = capture_rows(rows)
    assert len(capture.accounts) == 11
    assert capture.account_rejection_counts == {"missing_currency": 4}
    assert capture.priority_currency_candidates == {}
    assert capture.accounts_status.status == "partial"
    assert capture.operations_status.status == "success"


def test_missing_target_currency_is_only_a_candidate_and_amount_currency_is_not_identity():
    rows = [account("Example Daily", "RUB"), account("Example Credit")]
    rows[1]["availableBalance"]["currency"] = "RUB"
    rows += [account(f"Other {n}", "RUB") for n in range(10)]
    rows += [account(f"Unknown {n}") for n in range(3)]
    capture = capture_rows(rows)
    assert len(capture.accounts) == 11
    assert capture.account_rejection_counts == {"missing_currency": 4}
    assert capture.priority_currency_candidates == {"k": 1}
    assert "synthetic-" not in json.dumps(capture.priority_currency_candidates)


def test_unrecognized_numeric_currency_is_not_a_confirmed_account_currency():
    capture = capture_rows([account("Example Daily", "000"), account("Example Credit", "999")])
    assert not capture.accounts
    assert capture.account_rejection_counts == {"missing_currency": 2}
    assert capture.accounts_status.status == "partial"


def test_compact_notice_and_buttons_from_persisted_partial_run(tmp_path, monkeypatch):
    from easy_finance.desktop.sync_summary import telegram_summary_data

    repo = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    complete = capture_rows([
        account("Example Daily", "RUB"), account("Example Credit", "RUB", "20"),
    ])
    old = persist_capture(repo, complete)
    rows = [account("Example Daily", "RUB", "11"), account("Example Credit", "RUB", "21")]
    rows += [account(f"Other {n}", "RUB", "999") for n in range(9)]
    rows += [account(f"Unknown {n}") for n in range(4)]
    result = persist_capture(repo, capture_rows(rows))
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, True)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", send)
    controller = desktop_controller.TelegramDesktopController(
        settings=settings,
        credentials=MagicMock(get_for=lambda _: "synthetic-token"),
        coordinator=coordinator,
        status_provider=MagicMock(),
        database=repo.path,
    )
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: True)
    monkeypatch.setattr(controller, "_can_notify_with_binding", lambda _binding: True)
    monkeypatch.setattr(controller.worker, "snapshot", lambda: MagicMock(is_healthy=lambda: True))
    state = {"last_sync_run_id": "initial"}
    policy = OperationalNotifications()
    policy.observe(state, authorized=True)
    state = {
        "last_sync_run_id": "local-run",
        "last_sync_outcome": "partial",
        "last_balance_sync_id": result["bank_sync_id"],
        "last_sync_telegram_summary": telegram_summary_data(result, "partial"),
    }
    monkeypatch.setattr(coordinator, "status", lambda **_: state)
    policy.observe(state, authorized=True)
    assert controller.queue_notification(
        policy.peek(), text=policy.notice(), sync_run_id=policy.sync_run_id(),
        balance_sync_id=policy.balance_sync_id()
    )
    controller._notification_thread.join(timeout=5)
    assert not controller._notification_thread.is_alive()
    text = send.await_args.args[3]
    assert text == (
        "ℹ️ Синхронизация частичная\nОперации · 0/0\n"
        "Счета · 11/15 · у 4 не подтверждена валюта\n\n"
        "💰 Приоритетные счета\n🏦 Example Daily · 11 ₽ · Доступно\n"
        "🏦 Example Credit · 21 ₽ · Доступно\n"
        "По остальным счетам данные неполные."
    )
    buttons = send.await_args.kwargs["reply_markup"].inline_keyboard[0]
    assert [(b.text, b.callback_data) for b in buttons] == [
        ("Операции: Example Daily", "v1:p:b"),
        ("Операции: Example Credit", "v1:p:k"),
    ]
    assert "999" not in text and "Other" not in text and "••" not in text
    assert "Операции · 0/0" in text
    assert old["bank_sync_id"] != result["bank_sync_id"]


def test_full_notice_and_missing_target_never_use_old_snapshot(tmp_path, monkeypatch):
    from easy_finance.desktop.telegram.notifications import telegram_sync_notice
    from easy_finance.desktop.telegram.priority_accounts import priority_balance_notice

    summary = {
        "status": "success",
        "operations": 349,
        "operations_received_this_sync": 349,
        "operations_complete": True,
        "accounts": 15,
        "accounts_received_this_sync": 15,
        "accounts_complete": True,
    }
    assert telegram_sync_notice("success", summary) == (
        "✅ Синхронизация завершена\nОперации · 349/349\nСчета · 15/15"
    )
    notice = priority_balance_notice(
        [{"account_id": "synthetic-base", "available_balance": "0", "available_currency": "RUB"}],
        {"b": "synthetic-base", "k": "synthetic-alt"},
        {},
        other_accounts_incomplete=True,
    )
    assert notice.text == (
        "💰 Приоритетные счета\n🏦 Example Daily · 0 ₽ · Доступно\n"
        "🏦 Example Credit · баланс недоступен · не обновлён в этом цикле"
    )
    assert "Неполнота касается" not in notice.text


def test_target_without_currency_is_not_replaced_by_a_previous_snapshot(tmp_path):
    from easy_finance.desktop.telegram.priority_accounts import priority_balance_notice

    repo = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    old = persist_capture(
        repo, capture_rows([
            account("Example Daily", "RUB", "100"), account("Example Credit", "RUB", "200"),
        ])
    )
    rows = [account("Example Daily", "RUB", "101"), account("Example Credit", None, "999")]
    result = persist_capture(repo, capture_rows(rows))
    assert result["priority_currency_candidates"] == {"k": 1}
    accounts = SQLiteRepository(repo.path, read_only=True).list_accounts()
    from easy_finance.desktop.telegram.priority_accounts import resolve_priority_account_ids

    ids = resolve_priority_account_ids(accounts, {}).account_ids
    snapshot = SQLiteRepository(repo.path, read_only=True).balance_rows_for_sync(
        result["bank_sync_id"]
    )
    assert snapshot is not None
    notice = priority_balance_notice(snapshot[0], ids, {}, other_accounts_incomplete=snapshot[1])
    assert "🏦 Example Daily · 101 ₽ · Доступно" in notice.text
    assert "🏦 Example Credit · баланс недоступен · не обновлён в этом цикле" in notice.text
    assert "200 ₽" not in notice.text and "999 ₽" not in notice.text
    assert old["bank_sync_id"] != result["bank_sync_id"]


def test_coordinator_keeps_only_safe_summary_for_this_run(tmp_path):
    from easy_finance.desktop.sync_summary import telegram_summary_data

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    result = {
        "status": "partial",
        "accounts": 11,
        "accounts_received_this_sync": 15,
        "operations": 349,
        "operations_received_this_sync": 349,
        "accounts_complete": False,
        "operations_complete": True,
        "account_rejection_counts": {"missing_currency": 4, "private": 9},
        "priority_currency_candidates": {"k": 1, "private": 123},
        "raw": "synthetic-secret",
    }
    coordinator.finish_manual_refresh(result)
    summary = coordinator.status(last_sync_at=None)["last_sync_telegram_summary"]
    assert summary == telegram_summary_data(result, "partial")
    assert summary["priority_currency_candidates"] == {"k": 1}
    assert "synthetic-secret" not in json.dumps(summary) and "private" not in json.dumps(summary)


def test_missing_response_and_inconsistent_success_are_not_reported_as_complete():
    from easy_finance.desktop.sync_summary import telegram_sync_notice

    notice = telegram_sync_notice(
        "success",
        {
            "status": "success",
            "accounts": 0,
            "accounts_received_this_sync": 0,
            "accounts_complete": False,
            "accounts_response_received": False,
            "operations": 3,
            "operations_received_this_sync": 3,
            "operations_complete": True,
        },
    )
    assert "✅ Синхронизация завершена" not in notice
    assert "Счета · ответ не получен" in notice and "Счета · 0/0" not in notice


def test_inconsistent_counts_cannot_report_success():
    from easy_finance.desktop.sync_summary import telegram_sync_notice

    notice = telegram_sync_notice("success", {
        "status": "success", "accounts": 11, "accounts_received_this_sync": 15,
        "accounts_complete": True, "operations": 349, "operations_received_this_sync": 349,
        "operations_complete": True,
    })
    assert notice.startswith("⚠️ Синхронизация частичная")
    assert "Счета · 11/15" in notice


def test_complete_capture_sends_exact_compact_message(tmp_path, monkeypatch):
    from easy_finance.desktop.sync_summary import telegram_summary_data

    rows = [account("Example Daily", "RUB", "12"), account("Example Credit", "RUB", "34")]
    for currency in ("EUR", "PLN"):
        foreign = account("Example Credit", currency, "888")
        foreign["id"] = "synthetic-alt-" + currency
        rows.append(foreign)
    rows += [account(f"Other {n}", "RUB", "999") for n in range(11)]
    repo = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    result = persist_capture(repo, capture_rows(rows))
    assert result["status"] == "success" and result["accounts"] == 15
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_SUCCESS, True)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, True)
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    state = {
        "last_sync_run_id": "local-run",
        "last_balance_sync_id": result["bank_sync_id"],
        "last_sync_outcome": "success",
        "last_sync_telegram_summary": telegram_summary_data(result, "success"),
    }
    monkeypatch.setattr(coordinator, "status", lambda **_: state)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", send)
    controller = desktop_controller.TelegramDesktopController(
        settings=settings,
        credentials=MagicMock(get_for=lambda _: "synthetic-token"),
        coordinator=coordinator,
        status_provider=MagicMock(),
        database=repo.path,
    )
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: True)
    monkeypatch.setattr(controller.worker, "snapshot", lambda: MagicMock(is_healthy=lambda: True))
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    policy.observe(state, authorized=True)
    assert controller.queue_notification(
        policy.peek(), text=policy.notice(), sync_run_id=policy.sync_run_id(),
        balance_sync_id=policy.balance_sync_id()
    )
    controller._notification_thread.join(timeout=5)
    assert not controller._notification_thread.is_alive()
    assert send.await_args.args[3] == (
        "✅ Синхронизация завершена\nОперации · 0/0\nСчета · 15/15\n\n"
        '💰 Приоритетные счета\n🏦 Example Daily · 12 ₽ · Доступно\n'
        '🏦 Example Credit · 34 ₽ · Доступно'
    )
    assert [b.callback_data for b in send.await_args.kwargs["reply_markup"].inline_keyboard[0]] == [
        "v1:p:b",
        "v1:p:k",
    ]
    assert "888" not in send.await_args.args[3] and "999" not in send.await_args.args[3]

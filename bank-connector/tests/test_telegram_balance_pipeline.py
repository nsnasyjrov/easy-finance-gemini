import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from easy_finance.desktop.sync_summary import sync_notice, sync_summary_data
from easy_finance.desktop.telegram.finance import TelegramFinanceReader, money
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.models import Direction, Transaction
from easy_finance.services.tbank_capture import (
    CapturedOperation,
    TBankCapture,
    _account_rows,
)
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import persist_capture

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)


def test_balance_uses_amount_currency_without_relabeling():
    rows, invalid, _, _ = _account_rows(
        {
            "payload": [
                {
                    "id": "a",
                    "name": "Synthetic",
                    "accountType": "debit",
                    "currency": "RUB",
                    "availableBalance": {"value": "12.50", "currency": "USD"},
                    "ownFunds": {"value": "1", "currency": "RUB"},
                    "ownBalance": {"value": "2", "currency": "RUB"},
                }
            ]
        }
    )
    assert invalid == 0
    assert rows[0].balance.currency == "USD"
    assert rows[0].own_funds is None


def capture():
    rows, invalid, missing, _ = _account_rows(
        {
            "payload": [
                {
                    "id": "a",
                    "name": "Debit",
                    "accountType": "debit",
                    "currency": "RUB",
                    "moneyAmount": {"value": "1234.50", "currency": "RUB"},
                    "ownFunds": {"value": "0", "currency": "RUB"},
                },
                {
                    "id": "b",
                    "name": "Credit",
                    "accountType": "credit",
                    "currency": "USD",
                    "availableBalance": {"value": "0", "currency": "USD"},
                    "creditLimit": {"value": "500", "currency": "USD"},
                },
                {"id": "c", "name": "Missing", "accountType": "debit", "currency": "EUR"},
            ]
        }
    )
    assert invalid == 0 and missing == 2
    c = TBankCapture()
    c.accounts = rows
    c.account_payload_rows = 3
    c.accounts_status.status = c.operations_status.status = "success"
    c.accounts_data_received_at = c.operations_data_received_at = NOW
    return c


def test_balance_pipeline_and_legacy_read(tmp_path):
    path = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(path)
    persist_capture(repo, capture())
    reader = TelegramFinanceReader(path)
    card = reader.view("balance").text
    assert "Доступные остатки · 1 из 3" in card
    assert "Суммы банка · 1 из 3" in card
    assert "1\u202f234,50 ₽" in card
    assert "Собственные средства · 0 ₽" in card
    assert "Доступно · 0 USD" in card and "Кредитный лимит · 500 USD" in card
    assert "банк не передал остаток" in card and "неполные" in card
    assert money(Decimal("1.235"), "RUB") == "1,24 ₽"
    assert money(Decimal("1234"), "JPY") == "1\u202f234 JPY"
    # A read-only view also handles databases created before migration 8.
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE balance_snapshots DROP COLUMN own_funds")
        db.execute("ALTER TABLE balance_snapshots DROP COLUMN own_funds_currency")
    assert "Собственные средства" not in reader.view("balance").text
    SQLiteRepository(path)
    with sqlite3.connect(path) as db:
        assert "own_funds" in {r[1] for r in db.execute("PRAGMA table_info(balance_snapshots)")}


def test_similar_operations_and_repeat_import(tmp_path):
    path = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(path)
    c = capture()
    account = c.accounts[0].account.id
    tx = Transaction(
        account_id=account,
        occurred_at=NOW,
        amount=Decimal("10"),
        currency="RUB",
        direction=Direction.OUT,
        status="booked",
    )
    op = CapturedOperation(
        tx, None, Decimal("-10"), None, None, None, "Debit", "booked", "Shop", False, None
    )
    c.captured_operations = [
        replace(op, transaction=tx.model_copy(update={"bank_operation_id": "one"})),
        replace(op, transaction=tx.model_copy(update={"bank_operation_id": "two"})),
        op,
        op,
    ]
    c.operation_payload_rows = 4
    persist_capture(repo, c)
    persist_capture(repo, c)
    assert repo.count_transactions() == 4
    reader = TelegramFinanceReader(path, clock=lambda: NOW)
    first = reader.view("transactions")
    assert first == reader.view("transactions")
    assert first.text.count("Shop") == 4
    assert "🧾 Операция · −10 ₽" in first.text
    assert "Shop" in first.text and "Проведена" in first.text
    with sqlite3.connect(path) as db:
        assert (
            db.execute("SELECT COUNT(*) FROM transactions WHERE identity_uncertain=1").fetchone()[0]
            == 2
        )
    assert "Не определён" not in first.text


def test_partial_notification_is_safe_and_keeps_run_details():
    data = sync_summary_data(
        {
            "status": "partial",
            "operations": 338,
            "operations_received_this_sync": 338,
            "operations_complete": True,
            "accounts": 11,
            "accounts_received_this_sync": 15,
            "accounts_complete": False,
            "account_rejection_counts": {"missing_currency": 4, "secret": 99},
            "last_error_message": "SECRET",
        }
    )
    text = sync_notice(data)
    assert "Операции · 338/338" in text and "Счета · 11/15" in text
    assert "у счетов отсутствует валюта · 4" in text and "SECRET" not in text
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    policy.observe(
        {"last_sync_run_id": "a", "last_sync_outcome": "partial", "last_sync_notice": data},
        authorized=True,
    )
    policy.observe({"last_sync_run_id": "b", "last_sync_outcome": "success"}, authorized=True)
    assert policy.peek() == NotificationKind.SYNC_FAILED
    notice = policy.notice()
    assert notice == ("ℹ️ Синхронизация частичная\nОперации · 338/338\n"
                      "Счета · 11/15 · у 4 не подтверждена валюта")
    assert "SECRET" not in notice
    policy.acknowledge()
    assert policy.peek() == NotificationKind.SYNC_SUCCESS


def test_operation_pages_are_stable_for_equal_timestamps(tmp_path):
    path = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(path)
    c = capture()
    account = c.accounts[0].account.id
    tx = Transaction(
        account_id=account,
        occurred_at=NOW,
        amount=Decimal("10"),
        currency="RUB",
        direction=Direction.OUT,
        status="booked",
    )
    op = CapturedOperation(
        tx, None, Decimal("-10"), None, None, None, "Debit", "booked", "Shop", False, None
    )
    c.captured_operations = [
        replace(op, transaction=tx.model_copy(update={"bank_operation_id": f"id-{i}"}))
        for i in range(12)
    ]
    c.operation_payload_rows = 12
    persist_capture(repo, c)
    reader = TelegramFinanceReader(path, clock=lambda: NOW)
    first, second = reader.view("transactions"), reader.view("transactions", 1)
    assert first.next and second.previous and not second.next
    assert first.text.count("Shop") == 10 and second.text.count("Shop") == 2
    assert reader.view("transactions", 1) == second
    assert reader.view("transactions", 999) == second

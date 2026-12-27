import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from easy_finance.models import BalanceSnapshot, BankAccount, Direction, Transaction
from easy_finance.services.historical_import import apply_statement_import
from easy_finance.services.tbank_capture import (
    CapturedAccount,
    CapturedOperation,
    TBankCapture,
)
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import _local_id, persist_capture


def _capture(*, status: str = "OK", amount: str = "12.30") -> TBankCapture:
    capture = TBankCapture()
    capture.accounts_status.status = "success"
    capture.operations_status.status = "success"
    capture.account_payload_rows = 1
    at = datetime(2026, 12, 1, 12, tzinfo=UTC)
    capture.accounts_status.received_at = at
    capture.operations_status.received_at = at + timedelta(minutes=1)
    capture.accounts_data_received_at = at
    capture.operations_data_received_at = at + timedelta(minutes=1)
    account = BankAccount(
        id="bank-account-secret-4711",
        connection_id="tbank",
        name="Daily",
        account_type="debit",
        currency="RUB",
        account_number_masked='••••0000',
        institution_id="tbank",
    )
    capture.accounts.append(
        CapturedAccount(
            account=account,
            balance=BalanceSnapshot(
                account_id=account.id,
                amount=Decimal("0"),
                currency="RUB",
                as_of=at,
            ),
            credit_debt=None,
            debt_currency=None,
            money_amount=Decimal("123.4500"),
            money_amount_currency="RUB",
            debt_amount=None,
            debt_balance=Decimal("0"),
            credit_limit=Decimal("2500.00"),
        )
    )
    tx = Transaction(
        bank_operation_id="bank-operation-secret-90210",
        account_id=account.id,
        occurred_at=at + timedelta(hours=3),
        amount=Decimal(amount),
        currency="RUB",
        direction=Direction.UNKNOWN,
        status=status,
    )
    capture.captured_operations.append(
        CapturedOperation(
            transaction=tx,
            row_identifier="row-internal-id",
            amount_value=Decimal(amount),
            account_amount=Decimal("12.300"),
            account_currency="RUB",
            cashback_amount=None,
            operation_type="Debit",
            status=status,
            description="Cafe",
            category_info_present=False,
            brand_present=None,
        )
    )
    capture.transactions.append(tx)
    return capture


def test_persists_exact_decimal_separate_amounts_and_no_source_ids(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    result = persist_capture(repository, _capture())

    assert result["accounts"] == 1
    assert repository.list_accounts()[0]["institution_id"] == "tbank"
    assert result["operations"] == 1
    assert set(result["performance_timings_ms"]) == {"data_normalization", "sqlite_transaction"}
    assert all(value >= 0 for value in result["performance_timings_ms"].values())
    account = repository.list_accounts()[0]
    transaction = repository.list_persisted_transactions()[0]
    assert account["id"].startswith("acct_")
    assert transaction["amount"] == "12.30"
    assert transaction["account_amount"] == "12.300"
    assert transaction["direction"] == "out"
    assert transaction["occurred_at"].endswith("+00:00")
    assert "bank-account-secret-4711" not in str(account)
    assert "bank-operation-secret-90210" not in str(transaction)
    with repository._connect() as connection:
        balance = connection.execute("SELECT * FROM balance_snapshots").fetchone()
        credit = connection.execute("SELECT * FROM credit_snapshots").fetchone()
    assert balance["available_balance"] == "0"
    assert balance["money_amount"] == "123.4500"
    assert credit["debt_amount"] is None
    assert credit["debt_balance"] == "0"
    assert credit["credit_limit"] == "2500.00"
    statement = repository.summary()
    assert statement["latest_balances"][0]["money_amount"] == "123.4500"
    assert statement["latest_credit_snapshots"][0]["credit_limit"] == "2500.00"
    assert statement["transaction_totals"][0]["currency"] == "RUB"
    statement = repository.summary()
    assert statement["latest_balances"][0]["money_amount"] == "123.4500"
    assert statement["latest_credit_snapshots"][0]["credit_limit"] == "2500.00"
    assert statement["transaction_totals"][0]["currency"] == "RUB"


def test_repeat_sync_updates_status_keeps_history_and_appends_snapshots(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    first = _capture(status="OK")
    persist_capture(repository, first)
    persist_capture(repository, _capture(status="FAILED"))

    rows = repository.list_persisted_transactions()
    assert len(rows) == 1
    assert rows[0]["status"] == "FAILED"
    with repository._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM balance_snapshots").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM credit_snapshots").fetchone()[0] == 2


def test_incomplete_sync_does_not_delete_prior_transactions(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    persist_capture(repository, _capture())
    partial = TBankCapture()
    partial.accounts_status.status = "partial"
    partial.operations_status.status = "not_captured"
    result = persist_capture(repository, partial)

    assert len(repository.list_persisted_transactions()) == 1
    assert repository.latest_sync()["operations_complete"] == 0
    assert result["operations_received_this_sync"] == 0
    assert result["operations_in_database"] == 1


def test_fresh_empty_operations_response_is_successful_and_saved(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "empty-operations.sqlite3")
    capture = _capture()
    capture.transactions.clear()
    capture.captured_operations.clear()
    capture.operations_status.status = "success"
    capture.operations_status.received_at = datetime.now(UTC)
    capture.operations_data_received_at = capture.operations_status.received_at
    capture.sync_lifecycle.operations_response_state = "received"
    capture.sync_lifecycle.operations_response_at = capture.operations_status.received_at
    capture.operation_payload_rows = 0

    result = persist_capture(repository, capture)

    assert result["status"] == "success"
    assert result["operations_received_this_sync"] == 0
    assert result["operations_in_database"] == 0
    assert repository.latest_sync()["operations_complete"] == 1
    assert result["sync_lifecycle"]["operations_response_state"] == "received"
    assert result["sync_lifecycle"]["persistence_state"] == "saved"


def test_prior_sqlite_operations_do_not_count_as_current_response(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "current-run-evidence.sqlite3")
    persist_capture(repository, _capture())
    current = TBankCapture()
    current.accounts_status.status = "success"
    current.accounts_status.received_at = datetime.now(UTC)
    current.accounts_data_received_at = current.accounts_status.received_at

    persist_capture(repository, current)

    latest = repository.latest_sync()
    assert latest is not None
    assert latest["operations_received_at"] is None
    assert latest["operations_complete"] == 0
    assert repository.count_transactions() == 1


def test_live_sync_reuses_historical_transaction_and_keeps_import_attributes(tmp_path) -> None:
    database = tmp_path / "isolated.sqlite3"
    repository = SQLiteRepository(database)
    capture = _capture(amount="-12.30")
    local_account_id = _local_id("acct", "tbank", capture.accounts[0].account.id)
    operation = capture.captured_operations[0]
    transaction = operation.transaction.model_copy(
        update={
            "occurred_at": datetime(2026, 12, 1, 15, 0, tzinfo=UTC),
            "amount": Decimal("12.30"),
            "direction": Direction.OUT,
        }
    )
    capture.captured_operations[0] = replace(operation, transaction=transaction)
    capture.transactions[0] = transaction
    capture.accounts[0] = replace(
        capture.accounts[0],
        account=capture.accounts[0].account.model_copy(update={"name": "Daily"}),
    )
    repository.register_account(
        capture.accounts[0].account.model_copy(update={"id": local_account_id})
    )
    statement = tmp_path / "history.csv"
    statement.write_text(
        "Имя счёта;Дата операции;Сумма операции;Валюта операции;Статус;Описание;MCC;"
        "Учёт в аналитике\nDaily;01.12.2026 18:00:00;-12,30;RUB;OK;Cafe;5812;Да\n",
        encoding="utf-8-sig",
    )

    applied = apply_statement_import(
        statement, database, account_mapping={"Daily": local_account_id}
    )
    imported_id = repository.list_persisted_transactions()[0]["id"]
    result = persist_capture(repository, capture)

    assert applied.inserted_rows == 1
    assert result["operations_in_database"] == 1
    assert repository.count_transactions() == 1
    assert repository.list_persisted_transactions()[0]["id"] == imported_id
    with repository._connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM transaction_source_attributes").fetchone()[0]
            == 1
        )
    assert result["sync_lifecycle"]["operations_response_state"] == "not_received"


def test_operation_id_conflict_is_reported_without_replacing_row(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    persist_capture(repository, _capture(amount="12.30"))

    result = persist_capture(repository, _capture(amount="99.00"))

    assert result["identity_conflicts"] == 1
    assert result["status"] == "partial"
    latest = repository.latest_sync()
    assert latest is not None
    assert latest["status"] == "partial"
    assert latest["operations_status"] == "partial"
    assert latest["operations_complete"] == 0
    assert latest["identity_conflicts"] == 1
    assert repository.list_persisted_transactions()[0]["amount"] == "12.30"


def test_period_filter_requires_aware_datetimes(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    persist_capture(repository, _capture())
    try:
        repository.list_persisted_transactions(since=datetime(2026, 12, 1))
    except ValueError as error:
        assert "timezone-aware" in str(error)
    else:
        raise AssertionError("naive datetime was accepted")


def test_schema_upgrade_adds_fields_to_existing_sqlite_schema(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, name TEXT NOT NULL, "
            "account_type TEXT NOT NULL, currency TEXT NOT NULL, "
            "account_number_masked TEXT, updated_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE credit_snapshots (id TEXT PRIMARY KEY, sync_run_id TEXT, "
            "account_id TEXT, credit_debt TEXT, debt_currency TEXT, debt_amount TEXT, "
            "debt_balance TEXT, credit_limit TEXT, current_minimal_payment TEXT, "
            "next_payment_amount TEXT, next_payment_date TEXT, grace_period_end_date TEXT, "
            "remaining_payments_count INTEGER, past_due_debt TEXT, goal_amount TEXT, as_of TEXT)"
        )

    read_only_repository = SQLiteRepository(path, read_only=True)
    assert read_only_repository.list_persisted_transactions() == []
    assert read_only_repository.count_persisted_transactions() == 0
    repository = SQLiteRepository(path)
    result = persist_capture(repository, _capture())

    assert result["accounts"] == 1
    with repository._connect() as connection:
        account_columns = {row["name"] for row in connection.execute("PRAGMA table_info(accounts)")}
        credit_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(credit_snapshots)")
        }
        versions = connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert "connection_id" in account_columns
    assert "institution_id" in account_columns
    assert "debt_amount_currency" in credit_columns
    assert versions == 8
    with repository._connect() as connection:
        receipt_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(historical_imports)")
        }
        snapshot_table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='historical_balance_snapshots'"
        ).fetchone()
    assert {
        "technical_status", "source_completeness_status",
        "bank_reconciliation_status", "economic_classification_status",
    } <= receipt_columns
    assert snapshot_table is not None


def test_legacy_account_institution_backfill_is_conservative(tmp_path) -> None:
    path = tmp_path / "legacy-institutions.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE accounts (id TEXT PRIMARY KEY, connection_id TEXT NOT NULL, "
            "name TEXT NOT NULL, account_type TEXT NOT NULL, currency TEXT NOT NULL, "
            "account_number_masked TEXT, updated_at TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("known", "tbank", "Synthetic", "debit", "RUB", None, "2026-01-01"),
                ("custom", "local-link-7", "Synthetic 2", "debit", "RUB", None, "2026-01-01"),
            ],
        )

    SQLiteRepository(path)

    with sqlite3.connect(path) as connection:
        rows = dict(connection.execute("SELECT id, institution_id FROM accounts"))
    assert rows == {"known": "tbank", "custom": "unknown"}


def test_legacy_institution_backfill_runs_once(tmp_path) -> None:
    path = tmp_path / "institution-backfill-once.sqlite3"
    SQLiteRepository(path)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("preserved", "tbank", "unknown", "Synthetic", "debit", "RUB", None, "2026-01-01"),
        )

    SQLiteRepository(path)

    with sqlite3.connect(path) as connection:
        institution_id = connection.execute(
            "SELECT institution_id FROM accounts WHERE id = 'preserved'"
        ).fetchone()[0]
    assert institution_id == "unknown"


def test_registered_accounts_keep_local_connection_and_institution_separate(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "multi-bank.sqlite3")
    for account_id, institution in (("alfa-1", "alfa"), ("sber-1", "sber")):
        repository.register_account(
            BankAccount(
                id=account_id,
                connection_id="statement-import",
                institution_id=institution,
                name="Synthetic account",
                account_type="debit",
                currency="RUB",
            )
        )

    accounts = {str(item["id"]): item for item in repository.list_accounts()}

    assert accounts["alfa-1"]["connection_id"] == "statement-import"
    assert accounts["alfa-1"]["institution_id"] == "alfa"
    assert accounts["sber-1"]["institution_id"] == "sber"
    with pytest.raises(ValueError, match="institution"):
        repository.register_account(
            BankAccount(
                id="unknown-1",
                connection_id="statement-import",
                name="Synthetic account",
                account_type="debit",
                currency="RUB",
            )
        )
    with pytest.raises(ValueError, match="another institution"):
        repository.register_account(
            BankAccount(
                id="alfa-1",
                connection_id="statement-import",
                institution_id="sber",
                name="Synthetic account",
                account_type="debit",
                currency="RUB",
            )
        )


def test_bank_account_rejects_unknown_institution_values() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BankAccount(
            id="synthetic",
            connection_id="statement-import",
            institution_id="alhpha",
            name="Synthetic account",
            account_type="debit",
            currency="RUB",
        )


def test_partial_capture_persists_safe_dataset_diagnostics_and_receipt_times(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "diagnostics.sqlite3")
    capture = _capture()
    capture.accounts_status.status = "partial"
    capture.account_rejection_counts = {"missing_account_id": 4}
    capture.operations_status.status = "not_captured"
    capture.operations_status.received_at = None
    capture.operations_data_received_at = None
    capture._stop("operations_response_timeout")

    persist_capture(repository, capture)
    latest = repository.latest_sync()

    assert latest is not None
    assert latest["source"] == "tbank_passive_browser"
    assert latest["accounts_received_at"] == capture.accounts_data_received_at.isoformat()
    assert latest["operations_received_at"] is None
    assert latest["last_error_code"] == "operations_response_timeout"
    assert latest["last_error_stage"] == "operations"
    assert latest["last_error_message"] == (
        "Не получен ответ раздела операций за отведённое время."
    )
    assert "secret" not in latest["last_error_message"].casefold()
    assert json.loads(latest["account_rejection_counts"]) == {"missing_account_id": 4}
    assert latest["sync_duration_seconds"] >= 0


@pytest.mark.parametrize(
    ("account_status", "operation_status", "stop_reason", "expected"),
    [
        ("success", "success", None, "success"),
        ("partial", "success", None, "partial"),
        ("session_expired", "not_captured", "session_expired", "session_expired"),
    ],
)
def test_persist_capture_journals_success_partial_and_unsuccessful_runs(
    tmp_path, account_status, operation_status, stop_reason, expected
) -> None:
    from easy_finance.services.tbank_capture import ResponseDiagnostics

    repository = SQLiteRepository(tmp_path / "journal.sqlite3")
    capture = TBankCapture() if stop_reason else _capture()
    capture.accounts_status.status = account_status
    capture.operations_status.status = operation_status
    capture.account_response_diagnostics = ResponseDiagnostics(
        endpoint="accounts",
        http_status=200,
        content_type="application/json",
        known_field_shapes={
            "accounts.currency": "string",
            "accounts.name": "string",
            "accounts.private-value": "string",
        },
    )
    capture.operation_response_diagnostics = ResponseDiagnostics(
        endpoint="operations",
        http_status=200,
        content_type="application/json",
        known_field_shapes={"operations.amount": "number"},
    )
    if stop_reason:
        capture._stop(stop_reason)

    component = "cli" if expected == "partial" else "desktop"
    persist_capture(repository, capture, component=component)

    events = [
        json.loads(line)
        for path in (tmp_path / "logs").glob("acquisition.jsonl*")
        for line in path.read_text().splitlines()
    ]
    assert {event["dataset"] for event in events} == {"accounts", "operations"}
    assert all(event["status"] == expected for event in events if event["dataset"] == "accounts")
    assert all(event["component"] == component for event in events)
    assert all(event["persistence"] == "saved" for event in events)
    serialized = "\n".join(json.dumps(event) for event in events)
    forbidden_values = (
        "bank-account-secret-4711",
        "bank-operation-secret-90210",
        "123.4500",
        "Daily",
        "private-value",
    )
    for forbidden in forbidden_values:
        assert forbidden not in serialized


def test_journal_failure_does_not_prevent_sqlite_commit(tmp_path, monkeypatch) -> None:
    from easy_finance.storage.acquisition_journal import AcquisitionJournal

    repository = SQLiteRepository(tmp_path / "journal-failure.sqlite3")
    monkeypatch.setattr(AcquisitionJournal, "record", lambda *args, **kwargs: False)

    result = persist_capture(repository, _capture(), component="cli")

    assert result["status"] == "success"
    assert repository.count_transactions() == 1
    assert repository.latest_sync() is not None


def test_failed_auth_response_does_not_refresh_dataset_age(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "auth-failure.sqlite3")
    capture = TBankCapture()
    capture.accounts_status.status = "session_expired"
    capture.accounts_status.received_at = datetime.now(UTC)
    capture._stop("session_expired")

    persist_capture(repository, capture)

    latest = repository.latest_sync()
    assert latest is not None
    assert latest["accounts_received_at"] is None
    assert latest["operations_received_at"] is None
    assert latest["last_error_code"] == "session_expired"


def test_browser_failure_keeps_safe_stage_and_category_only(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "browser-error.sqlite3")
    capture = TBankCapture()
    capture._stop("browser_error")
    capture.browser_diagnostic = {
        "stage": "operations_navigation",
        "exception_category": "target_closed",
    }

    persist_capture(repository, capture)

    latest = repository.latest_sync()
    assert latest is not None
    assert latest["last_error_code"] == "browser_target_closed"
    assert latest["last_error_stage"] == "operations_navigation"
    assert latest["last_error_message"] == ("Контекст Firefox был закрыт во время синхронизации.")


def test_operations_can_refresh_when_accounts_response_is_missing(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "operations-only.sqlite3")
    capture = _capture()
    capture.accounts.clear()
    capture.accounts_status.status = "not_captured"
    capture.accounts_status.received_at = None
    capture.accounts_data_received_at = None

    persist_capture(repository, capture)

    latest = repository.latest_sync()
    assert latest is not None
    assert latest["accounts_received_at"] is None
    assert latest["operations_received_at"] == capture.operations_data_received_at.isoformat()
    assert latest["last_error_code"] == "accounts_not_captured"
    transactions = repository.list_persisted_transactions()
    assert len(transactions) == 1
    assert transactions[0]["institution_id"] == "unknown"


def test_absent_optional_values_do_not_erase_persisted_account_or_operation_fields(
    tmp_path,
) -> None:
    repository = SQLiteRepository(tmp_path / "preserve.sqlite3")
    persist_capture(repository, _capture(status="OK"))
    changed = _capture(status="FAILED")
    changed.accounts[0] = replace(
        changed.accounts[0],
        account=changed.accounts[0].account.model_copy(update={"account_number_masked": None}),
    )
    changed.captured_operations[0] = replace(changed.captured_operations[0], description=None)
    persist_capture(repository, changed)

    assert repository.list_accounts()[0]["account_number_masked"] == '••••0000'
    transaction = repository.list_persisted_transactions()[0]
    assert transaction["status"] == "FAILED"
    assert transaction["description"] == "Cafe"


def test_failed_sync_write_rolls_back_run_metadata(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "isolated.sqlite3")
    persist_capture(repository, _capture(amount="12.30"))
    prior_sync = repository.latest_sync()
    now = datetime.now(UTC).isoformat()
    run = {
        "id": "run-local",
        "started_at": now,
        "completed_at": now,
        "status": "partial",
        "accounts_status": "partial",
        "operations_status": "not_captured",
        "accounts_complete": 0,
        "operations_complete": 0,
        "account_rows_received": 0,
        "accounts_parsed": 0,
        "operation_rows_received": 0,
        "operations_parsed": 0,
        "operations_unusable": 0,
        "identity_conflicts": 0,
    }
    with pytest.raises(KeyError):
        repository.save_bank_sync(
            run=run, accounts=[{"id": "incomplete"}], transactions=[], balances=[], credits=[]
        )
    assert repository.latest_sync() == prior_sync
    saved = repository.list_persisted_transactions()
    assert len(saved) == 1
    assert saved[0]["amount"] == "12.30"


def test_auth_required_without_responses_is_failed_and_preserves_cache(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "auth.sqlite3")
    persist_capture(repository, _capture())
    capture = TBankCapture()
    capture._stop("auth_required")
    capture.browser_diagnostic = {"stage": "authorization_form_detection"}
    result = persist_capture(repository, capture)
    assert result["status"] == "failed"
    assert result["last_error_code"] == "auth_required"
    assert repository.count_transactions() == 1
    assert repository.latest_sync()["accounts_received_at"] is None
    assert repository.latest_sync()["operations_received_at"] is None

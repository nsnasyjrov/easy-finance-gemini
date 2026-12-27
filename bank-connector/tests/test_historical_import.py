import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest

from easy_finance.models import BankAccount, InstitutionId
from easy_finance.services.historical_import import (
    HistoricalImportError,
    _fingerprint,
    _resolve_accounts,
    _transaction_identity_fingerprint,
    apply_statement_import,
    diagnose_statement_conflicts,
    preview_statement_import,
)
from easy_finance.services.importer import (
    StatementBalanceSnapshot,
    StatementOperation,
    StatementProvider,
    read_statement_file,
)
from easy_finance.storage.repository import SQLiteRepository


def _statement(tmp_path):
    path = tmp_path / "statement.csv"
    path.write_text(
        "Имя счёта;Дата операции;Сумма операции;Валюта операции;Валюта счёта;"
        "Статус;Описание;MCC;Категория по-умолчанию;Ваша категория;"
        "Бонусы (включая кэшбэк);Учёт в аналитике\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;5411;Groceries;Food;0,00;Да\n"
        "Daily;02.12.2025 12:20:51;-2,00;RUB;RUB;Ошибка;Declined;5411;;;0,00;Нет\n"
        "Daily;03.12.2025 12:20:51;-3,00;RUB;RUB;OK;Excluded;5411;;;0,00;Нет\n",
        encoding="utf-8-sig",
    )
    return path


def _register_account(database, account_id: str = "acct-1", name: str = "Daily") -> None:
    SQLiteRepository(database).register_account(
        BankAccount(
            id=account_id,
            connection_id="synthetic-import",
            institution_id=InstitutionId.TBANK,
            name=name,
            account_type="debit",
            currency="RUB",
        )
    )


def test_dry_run_does_not_change_database(tmp_path) -> None:
    db = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(db)
    _register_account(db)
    before = repo.count_transactions()

    preview = preview_statement_import(
        _statement(tmp_path), db, account_mapping={"Daily": "acct-1"}
    )

    assert preview.counts["total"] == 3
    assert preview.counts["new"] == 3
    assert preview.unsuccessful_rows == 1
    assert preview.analytics_excluded == 2
    assert repo.count_transactions() == before
    assert not list(tmp_path.glob("backups/*"))


def test_missing_status_is_not_counted_as_a_successful_operation(tmp_path) -> None:
    statement = tmp_path / "without-status.csv"
    statement.write_text("date,amount,currency\n2026-11-02,-10.00,USD\n", encoding="utf-8")

    report = preview_statement_import(statement, tmp_path / "empty.sqlite3")

    assert report.successful_rows == 0
    assert report.unsuccessful_rows == 1
    assert report.analytics_unknown == 1


def test_import_dry_run_rejects_unregistered_account_mapping(tmp_path) -> None:
    report = preview_statement_import(
        _statement(tmp_path),
        tmp_path / "empty.sqlite3",
        account_mapping={"Daily": "acct_not_registered"},
    )

    assert report.counts["conflict"] == report.counts["total"]
    assert report.can_apply is False


def test_apply_is_atomic_repeatable_and_keeps_source_attributes(tmp_path) -> None:
    db = tmp_path / "finance.sqlite3"
    SQLiteRepository(db)
    _register_account(db)
    path = _statement(tmp_path)

    first = apply_statement_import(path, db, account_mapping={"Daily": "acct-1"})
    second = apply_statement_import(path, db, account_mapping={"Daily": "acct-1"})

    repo = SQLiteRepository(db, read_only=True)
    assert first.inserted_rows == 3
    assert first.backup_path is not None and first.backup_path.is_file()
    assert second.already_imported is True
    assert repo.count_transactions() == 3
    with repo._connect() as connection:
        receipt = connection.execute(
            "SELECT technical_status, source_completeness_status, "
            "bank_reconciliation_status, economic_classification_status "
            "FROM historical_imports"
        ).fetchone()
        attributes = connection.execute(
            "SELECT COUNT(*) FROM transaction_source_attributes"
        ).fetchone()[0]
        excluded = connection.execute(
            "SELECT COUNT(*) FROM transactions WHERE analytics_included = 0"
        ).fetchone()[0]
        mcc = connection.execute(
            "SELECT attributes_json FROM transaction_source_attributes "
            "WHERE attributes_json LIKE '%5411%' LIMIT 1"
        ).fetchone()[0]
    assert attributes == 3
    assert tuple(receipt) == ("applied", "unknown", "not_provided", "unclassified")
    assert excluded == 2
    assert repo.summary()["transaction_totals"] == [
        {"currency": "RUB", "direction": "out", "amount": "10.00"}
    ]
    assert json.loads(mcc)["mcc"] == "5411"
    assert json.loads(mcc)["default_category"] == "Groceries"
    assert json.loads(mcc)["user_category"] == "Food"


def test_existing_legacy_import_receipt_uses_conservative_status_defaults(tmp_path) -> None:
    database = tmp_path / "legacy.sqlite3"
    statement = tmp_path / "statement.csv"
    statement.write_text("date,amount,currency\n2026-12-01,10,RUB\n", encoding="utf-8")
    import_id = hashlib.sha256(statement.read_bytes()).hexdigest()
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE historical_imports (
                import_id TEXT PRIMARY KEY, source_kind TEXT NOT NULL, imported_at TEXT NOT NULL,
                rows_total INTEGER NOT NULL, rows_new INTEGER NOT NULL,
                rows_matched INTEGER NOT NULL, rows_ambiguous INTEGER NOT NULL,
                rows_conflict INTEGER NOT NULL, importer_version TEXT NOT NULL)"""
        )
        connection.execute(
            """INSERT INTO historical_imports VALUES (?, 'csv', '2026-12-06T00:00:00Z',
                1, 1, 0, 0, 0, 'legacy')""",
            (import_id,),
        )

    report = apply_statement_import(statement, database)

    assert report.already_imported is True
    assert report.technical_status == "applied"
    assert report.source_completeness_status == "unknown"
    assert report.bank_reconciliation_status == "not_provided"
    assert report.economic_classification_status == "unclassified"
    assert report.counts["identity_uncertain"] == 0


def test_apply_refuses_ambiguous_matches_without_mutating_database(tmp_path) -> None:
    db = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(db)
    path = _statement(tmp_path)
    _register_account(db)

    with repo._connect() as connection, connection:
        for tx_id in ("one", "two"):
            connection.execute(
                """INSERT INTO transactions
                (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
                 category, description, status, is_internal_transfer, imported_at)
                VALUES (?, ?, 'acct-1', '2025-12-01T09:20:51+00:00', '-10', 'RUB',
                        'out', NULL, 'Market', 'OK', 0, '2026-12-06T00:00:00+00:00')""",
                (tx_id, tx_id),
            )
    before = repo.count_transactions()

    with pytest.raises(HistoricalImportError):
        apply_statement_import(path, db, account_mapping={"Daily": "acct-1"})

    assert repo.count_transactions() == before
    with repo._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_apply_rejects_duplicate_source_rows_with_different_attributes(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database)
    statement = tmp_path / "duplicates.csv"
    statement.write_text(
        "Имя счёта;Дата операции;Сумма операции;Валюта операции;Валюта счёта;"
        "Статус;Описание;Бонусы (включая кэшбэк);Учёт в аналитике;Ваша категория\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;0,00;Да;Food\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;1,00;Да;Travel\n",
        encoding="utf-8-sig",
    )

    report = preview_statement_import(statement, database, account_mapping={"Daily": "acct-1"})
    with pytest.raises(HistoricalImportError):
        apply_statement_import(statement, database, account_mapping={"Daily": "acct-1"})

    assert report.counts["ambiguous"] == 2
    assert not report.can_apply
    assert repository.count_transactions() == 0
    with repository._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_identical_source_rows_keep_distinct_origin_fingerprints(tmp_path) -> None:
    statement = tmp_path / "identical-synthetic.csv"
    statement.write_text(
        "account name,date,amount,currency,status,description\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n",
        encoding="utf-8",
    )

    rows = read_statement_file(statement)
    attributes = [row.safe_attributes() for row in rows]
    transactions = [
        row.transaction.model_copy(update={"account_id": "synthetic-account"}) for row in rows
    ]

    assert [row.source_origin for row in rows] == ["row:2", "row:3"]
    assert attributes[0]["source_row"] != attributes[1]["source_row"]
    assert _fingerprint(transactions[0], attributes[0]) != _fingerprint(
        transactions[1], attributes[1]
    )
    assert _transaction_identity_fingerprint(transactions[0]) == (
        _transaction_identity_fingerprint(transactions[1])
    )


def test_identical_repeated_source_operations_are_imported_and_reexported_once(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database, name="Synthetic")
    statement = tmp_path / "first.csv"
    reexport = tmp_path / "reexport.csv"
    header = "account name,date,amount,currency,status,description\n"
    repeated = "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n"
    statement.write_text(header + repeated + repeated, encoding="utf-8")
    reexport.write_text(header + "\n" + repeated + repeated, encoding="utf-8")

    preview = preview_statement_import(statement, database, account_mapping={"Synthetic": "acct-1"})
    assert preview.counts["ambiguous"] == 0
    assert preview.counts["new"] == 2
    assert preview.can_apply

    first = apply_statement_import(statement, database, account_mapping={"Synthetic": "acct-1"})
    ids_after_first_import = {
        str(row["id"]) for row in repository.list_persisted_transactions()
    }
    second = apply_statement_import(reexport, database, account_mapping={"Synthetic": "acct-1"})

    assert first.inserted_rows == 2
    assert second.inserted_rows == 0
    assert second.matched_rows == 2
    assert repository.count_transactions() == 2
    assert {str(row["id"]) for row in repository.list_persisted_transactions()} == (
        ids_after_first_import
    )


def test_repeated_source_rows_with_different_attributes_remain_ambiguous(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _register_account(database, name="Synthetic")
    statement = tmp_path / "duplicates.csv"
    statement.write_text(
        "account name,date,amount,currency,status,description,bonus\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation,0.00\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation,1.00\n",
        encoding="utf-8",
    )

    report = preview_statement_import(statement, database, account_mapping={"Synthetic": "acct-1"})

    assert report.counts["ambiguous"] == 2
    assert not report.can_apply


def test_uncertain_posting_date_resolution_keeps_separate_provenance(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database, name="Synthetic")
    statement = tmp_path / "uncertain.csv"
    statement.write_text(
        "account name,date,posting date,amount,currency,status,description\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-02T00:00:00,-10.00,RUB,booked,Same operation\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-03T00:00:00,-10.00,RUB,booked,Same operation\n",
        encoding="utf-8",
    )

    blocked = preview_statement_import(
        statement, database, account_mapping={"Synthetic": "acct-1"}
    )
    preview = preview_statement_import(
        statement,
        database,
        account_mapping={"Synthetic": "acct-1"},
        preserve_uncertain_source_rows=frozenset({2, 3}),
    )
    applied = apply_statement_import(
        statement,
        database,
        account_mapping={"Synthetic": "acct-1"},
        preserve_uncertain_source_rows=frozenset({2, 3}),
    )
    repeated = apply_statement_import(
        statement,
        database,
        account_mapping={"Synthetic": "acct-1"},
        preserve_uncertain_source_rows=frozenset({2, 3}),
    )

    transactions = repository.list_persisted_transactions()
    assert blocked.counts["ambiguous"] == 2
    assert preview.counts["ambiguous"] == 0
    assert preview.counts["identity_uncertain"] == 2
    assert preview.can_apply
    assert applied.inserted_rows == 2
    assert repeated.already_imported is True
    assert repeated.counts["identity_uncertain"] == 2
    assert len({str(row["id"]) for row in transactions}) == 2
    with repository._connect() as connection:
        attributes = connection.execute(
            "SELECT attributes_json FROM transaction_source_attributes"
        ).fetchall()
    assert len(attributes) == 2
    assert all(json.loads(row[0])["identity_uncertain"] is True for row in attributes)
    assert all(
        json.loads(row[0])["identity_resolution"] == "preserve_as_separate_uncertain"
        for row in attributes
    )
    assert all(
        bool(row["identity_uncertain"]) for row in repository.list_persisted_transactions()
    )


def test_uncertain_resolution_rejects_partial_or_non_posting_difference(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _register_account(database, name="Synthetic")
    statement = tmp_path / "uncertain.csv"
    statement.write_text(
        "account name,date,posting date,amount,currency,status,description,user category\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-02T00:00:00,-10.00,RUB,booked,Same operation,Food\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-03T00:00:00,-10.00,RUB,booked,"
        "Same operation,Travel\n",
        encoding="utf-8",
    )

    with pytest.raises(HistoricalImportError):
        preview_statement_import(
            statement,
            database,
            account_mapping={"Synthetic": "acct-1"},
            preserve_uncertain_source_rows=frozenset({2}),
        )


def test_sber_import_persists_historical_balance_snapshots_with_provenance(
    tmp_path, monkeypatch
) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from easy_finance.models import BalanceSnapshot, Direction, Transaction

    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    repository.register_account(
        BankAccount(
            id="sber-debit",
            connection_id="statement-import",
            institution_id=InstitutionId.SBER,
            name="Synthetic Sber debit",
            account_type="debit",
            currency="RUB",
            account_number_masked="••••5555",
        )
    )
    statement = tmp_path / "sber.pdf"
    statement.write_bytes(b"synthetic parser fixture")
    operation = StatementOperation(
        transaction=Transaction(
            account_id="unmapped",
            occurred_at=datetime(2026, 12, 1, tzinfo=UTC),
            amount=Decimal("-10.00"),
            currency="RUB",
            direction=Direction.OUT,
            description="Synthetic expense",
            status="booked",
        ),
        account_name="Synthetic Sber debit",
        account_number_masked="••••5555",
        source_row=2,
        source_origin="row:2",
        source_provider=StatementProvider.SBER,
    )
    monkeypatch.setattr(
        "easy_finance.services.historical_import.read_statement_file",
        lambda *_args, **_kwargs: [operation],
    )
    monkeypatch.setattr(
        "easy_finance.services.historical_import.read_statement_balance_snapshots",
        lambda _path, *, account_id, timezone_name: [
            StatementBalanceSnapshot(
                snapshot=BalanceSnapshot(
                    account_id=account_id,
                    amount=Decimal("25.50"),
                    currency="RUB",
                    as_of=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
                ),
                source_provider=StatementProvider.SBER,
                source_account_number_masked="••••5555",
                source_origin="page:1:y:42.0",
            )
        ],
    )

    report = preview_statement_import(
        statement, database, account_mapping={"sber:Synthetic Sber debit": "sber-debit"}
    )
    applied = apply_statement_import(
        statement, database, account_mapping={"sber:Synthetic Sber debit": "sber-debit"}
    )

    assert report.balance_snapshots_count == 1
    assert report.balance_snapshot_status == "available"
    assert report.technical_status == "ready"
    assert report.source_completeness_status == "unknown"
    assert report.bank_reconciliation_status == "not_provided"
    assert report.economic_classification_status == "unclassified"
    assert applied.balance_snapshots_count == 1
    assert applied.technical_status == "applied"
    history = repository.list_balance_history(account_id="sber-debit")
    assert len(history) == 1
    assert history[0]["snapshot_amount"] == "25.50"
    assert history[0]["snapshot_currency"] == "RUB"
    assert history[0]["source_kind"] == "historical_statement"
    assert history[0]["source_origin"] == "page:1:y:42.0"


def test_repeated_rows_match_local_once_and_keep_extra_occurrence(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database, name="Synthetic")
    with repository._connect() as connection, connection:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at)
            VALUES ('live-1', 'live-1', 'acct-1', '2026-12-01T07:00:00+00:00', '-10',
                    'RUB', 'out', NULL, 'Same operation', 'booked', 0,
                    '2026-12-06T00:00:00+00:00')"""
        )
    statement = tmp_path / "repeated.csv"
    statement.write_text(
        "account name,date,amount,currency,status,description\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n"
        "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n",
        encoding="utf-8",
    )

    report = preview_statement_import(statement, database, account_mapping={"Synthetic": "acct-1"})
    applied = apply_statement_import(statement, database, account_mapping={"Synthetic": "acct-1"})

    assert report.counts["matched"] == 1
    assert report.counts["new"] == 1
    assert report.can_apply
    assert applied.matched_rows == 1
    assert applied.inserted_rows == 1
    assert repository.count_transactions() == 2


def test_reexport_with_changed_row_location_preserves_transaction_identity(tmp_path) -> None:
    database = tmp_path / "identity.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database, name="Synthetic")
    first = tmp_path / "first.csv"
    second = tmp_path / "second.csv"
    header = "account name,date,amount,currency,status,description\n"
    operation = "Synthetic,2026-12-01T10:00:00,-10.00,RUB,booked,Same operation\n"
    first.write_text(header + operation, encoding="utf-8")
    second.write_text(header + "\n" + operation, encoding="utf-8")

    initial = apply_statement_import(first, database, account_mapping={"Synthetic": "acct-1"})
    initial_id = repository.list_persisted_transactions()[0]["id"]
    repeated = apply_statement_import(second, database, account_mapping={"Synthetic": "acct-1"})

    rows = repository.list_persisted_transactions()
    assert initial.inserted_rows == 1
    assert repeated.matched_rows == 1
    assert len(rows) == 1
    assert rows[0]["id"] == initial_id
    with repository._connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM transaction_source_attributes").fetchone()[0]
            == 2
        )


def test_sber_pdf_import_persists_identity_and_page_origin(tmp_path, monkeypatch) -> None:
    import easy_finance.services.importer as importer

    class SyntheticPage:
        def extract_text(self) -> str:
            return "Account currency RUB"

        def extract_words(self) -> list[dict[str, object]]:
            return [
                {"top": 100.0, "x0": 40.0, "text": "01.12.2026"},
                {"top": 100.0, "x0": 100.0, "text": "10:30:00"},
                {"top": 100.0, "x0": 150.0, "text": "Покупка synthetic"},
                {"top": 100.0, "x0": 430.0, "text": "-200,00"},
                {"top": 100.0, "x0": 530.0, "text": "1300,00"},
                {"top": 140.0, "x0": 40.0, "text": "02.12.2026"},
                {"top": 140.0, "x0": 100.0, "text": "11:15:00"},
                {"top": 140.0, "x0": 150.0, "text": "Зачисление synthetic"},
                {"top": 140.0, "x0": 430.0, "text": "300,00"},
                {"top": 140.0, "x0": 530.0, "text": "1600,00"},
            ]

    class SyntheticPdf:
        pages = [SyntheticPage()]

        def __enter__(self) -> "SyntheticPdf":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    statement = tmp_path / "sber-synthetic.pdf"
    statement.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(importer, "open_pdf", lambda _path: SyntheticPdf())
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database)
    repository.register_account(
        BankAccount(
            id="sber-account",
            connection_id="statement-import",
            institution_id="sber",
            name="Synthetic account",
            account_type="debit",
            currency="RUB",
        )
    )

    result = apply_statement_import(
        statement,
        database,
        account_mapping={"Сбербанк statement": "sber-account"},
    )
    repeated = apply_statement_import(
        statement,
        database,
        account_mapping={"Сбербанк statement": "sber-account"},
    )

    assert result.inserted_rows == 2
    assert repeated.already_imported is True
    with repository._connect() as connection:
        source_kind = connection.execute("SELECT source_kind FROM historical_imports").fetchone()[0]
        attributes = connection.execute(
            "SELECT attributes_json FROM transaction_source_attributes ORDER BY transaction_id"
        ).fetchall()
        identities = connection.execute(
            "SELECT identity_fingerprint FROM transactions ORDER BY id"
        ).fetchall()
    assert source_kind == "pdf"
    assert len(identities) == 2
    assert all(row[0] for row in identities)
    assert all('"source_origin": "page:1:y:' in row[0] for row in attributes)


def test_apply_inserts_distinct_bank_ids_without_merging_sequential_new_rows(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    _register_account(database)
    statement = tmp_path / "distinct-ids.csv"
    statement.write_text(
        "Имя счёта;Дата операции;Сумма операции;Валюта операции;Валюта счёта;"
        "Статус;Описание;Бонусы (включая кэшбэк);Учёт в аналитике;Ваша категория;ID операции\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;0,00;Да;Food;bank-a\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;1,00;Да;Travel;bank-b\n",
        encoding="utf-8-sig",
    )

    result = apply_statement_import(statement, database, account_mapping={"Daily": "acct-1"})

    assert result.inserted_rows == 2
    assert repository.count_transactions() == 2


def test_apply_rejects_database_change_after_backup_before_transaction(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(db)
    _register_account(db)
    path = _statement(tmp_path)
    original_apply = SQLiteRepository.apply_historical_import

    def insert_concurrent_match(self, **kwargs):
        with sqlite3.connect(db) as connection:
            connection.execute(
                """INSERT INTO transactions
                (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
                 category, description, status, is_internal_transfer, imported_at)
                VALUES ('concurrent', 'concurrent', 'acct-1',
                        '2025-12-01T09:20:51+00:00', '-10', 'RUB', 'out',
                        NULL, 'Market', 'ok', 0, '2026-12-06T00:00:00+00:00')"""
            )
        return original_apply(self, **kwargs)

    monkeypatch.setattr(SQLiteRepository, "apply_historical_import", insert_concurrent_match)

    with pytest.raises(HistoricalImportError, match="changed"):
        apply_statement_import(path, db, account_mapping={"Daily": "acct-1"})

    assert repo.count_transactions() == 1
    with repo._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_tbank_account_auto_mapping_requires_provider_and_currency(tmp_path) -> None:
    operations = read_statement_file(_statement(tmp_path))
    matching = {
        "id": "acct-1",
        "connection_id": "local-link-1",
        "institution_id": "tbank",
        "name": "Daily",
        "currency": "RUB",
        "account_number_masked": None,
    }
    wrong_provider = {**matching, "institution_id": "alfa"}
    wrong_currency = {**matching, "currency": "USD"}

    assert _resolve_accounts(
        operations, [matching], explicit_mapping=None, fallback_account_id=None
    ) == {"tbank:daily": "acct-1"}
    connection_is_not_institution = {**matching, "connection_id": "tbank"}
    assert _resolve_accounts(
        operations,
        [connection_is_not_institution],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {"tbank:daily": "acct-1"}
    assert (
        _resolve_accounts(
            operations, [wrong_provider], explicit_mapping=None, fallback_account_id=None
        )
        == {}
    )
    assert (
        _resolve_accounts(
            operations, [wrong_currency], explicit_mapping=None, fallback_account_id=None
        )
        == {}
    )
    source_with_suffix = [
        replace(operation, account_number_masked="••••1234") for operation in operations
    ]
    assert _resolve_accounts(
        source_with_suffix,
        [{**matching, "account_number_masked": None}],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {"tbank:daily": "acct-1"}
    assert _resolve_accounts(
        source_with_suffix,
        [{**matching, "account_number_masked": "••••5678"}],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {}
    assert _resolve_accounts(
        source_with_suffix,
        [{**matching, "account_number_masked": "••••1234"}],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {"tbank:daily": "acct-1"}
    source_card_suffix = [
        replace(operation, card_number_masked="••••5678") for operation in operations
    ]
    assert _resolve_accounts(
        source_card_suffix,
        [{**matching, "account_number_masked": None}],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {"tbank:daily": "acct-1"}
    generic_operations = [
        replace(operation, source_provider=StatementProvider.GENERIC) for operation in operations
    ]
    assert (
        _resolve_accounts(
            generic_operations, [matching], explicit_mapping=None, fallback_account_id=None
        )
        == {}
    )
    assert _resolve_accounts(
        operations,
        [wrong_provider, matching],
        explicit_mapping=None,
        fallback_account_id=None,
    ) == {"tbank:daily": "acct-1"}
    assert (
        _resolve_accounts(
            operations + generic_operations,
            [],
            explicit_mapping={"Daily": "acct-1"},
            fallback_account_id=None,
        )
        == {}
    )


def test_conflict_diagnostics_include_row_fields_and_local_candidate(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    with repository._connect() as connection, connection:
        connection.execute(
            """INSERT INTO accounts
            (id, connection_id, name, account_type, currency, account_number_masked, updated_at)
            VALUES ('acct-1', 'tbank', 'Daily', 'debit', 'RUB', NULL,
                    '2026-12-06T00:00:00+00:00')"""
        )
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             account_amount, account_currency, category, description, status,
             is_internal_transfer, imported_at)
            VALUES ('local-1', 'local-1', 'acct-1', '2025-12-01T09:20:51+00:00',
                    '-10', 'RUB', 'out', '-9', 'USD', 'Groceries', 'Different', 'booked', 0,
                    '2026-12-06T00:00:00+00:00')"""
        )

    details = diagnose_statement_conflicts(
        _statement(tmp_path), database, account_mapping={"Daily": "acct-1"}
    )

    assert len(details) == 1
    detail = details[0].safe_dict()
    assert detail["source_row"] == 2
    assert detail["account_name"] == "Daily"
    candidate = detail["candidates"][0]
    assert candidate["account_name"] == "Daily"
    assert candidate["amount"] == "-10"
    assert {field["field"] for field in candidate["fields"]} >= {
        "status",
        "description",
        "account_amount",
        "account_currency",
        "user_category",
    }

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from easy_finance.financial_domain.financial_memory import MemoryEntry, MemoryKind
from easy_finance.financial_domain.intelligence import overview_payload
from easy_finance.financial_domain.memory_store import SqliteMemoryStore
from easy_finance.financial_domain.orchestrator import FlowQuery, analyze_flows
from easy_finance.models import InstitutionId
from easy_finance.services.financial_reader import FinancialSQLiteReader
from easy_finance.storage.repository import SQLiteRepository


def test_read_only_reader_maps_flags_account_currency_and_unknowns(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    connection = sqlite3.connect(database)
    connection.execute(
        """INSERT INTO accounts
        (id, connection_id, institution_id, name, account_type, currency,
         account_number_masked, updated_at)
        VALUES ('acct_test', 'local', 'sber', 'Synthetic', 'debit', 'RUB', NULL,
                '2025-03-10T00:00:00+00:00')"""
    )
    connection.execute(
        """INSERT INTO accounts
        (id, connection_id, institution_id, name, account_type, currency,
         account_number_masked, updated_at)
        VALUES ('acct_alfa', 'local', 'alfa', 'Synthetic Alfa', 'debit', 'RUB', NULL,
                '2025-03-10T00:00:00+00:00')"""
    )
    connection.execute(
        """INSERT INTO historical_imports
        (import_id, source_kind, imported_at, rows_total, rows_new, rows_matched,
         rows_ambiguous, rows_conflict, importer_version)
        VALUES ('receipt-test', 'synthetic', '2025-03-10T00:00:00+00:00', 4, 4, 0, 0, 0, 'test')"""
    )
    records = (
        ("certain", "2025-03-09T21:00:00+00:00", "25", "USD", "out", "ok", 0, 1, "1000", "RUB"),
        (
            "identity-uncertain",
            "2025-03-10T12:00:00+00:00",
            "500",
            "RUB",
            "out",
            "ok",
            1,
            1,
            None,
            None,
        ),
        ("excluded", "2025-03-10T13:00:00+00:00", "999", "RUB", "out", "ok", 0, 0, None, None),
        (
            "unknown-status",
            "2025-03-10T14:00:00+00:00",
            "2000",
            "RUB",
            "in",
            "cleared",
            0,
            1,
            None,
            None,
        ),
        ("signed-out", "2025-03-10T14:30:00+00:00", "-30", "RUB", "out", "ok", 0, 1, None, None),
        (
            "unknown-currency",
            "2025-03-10T15:00:00+00:00",
            "12",
            "XX",
            "out",
            "ok",
            0,
            1,
            None,
            None,
        ),
        ("after-period", "2025-03-10T21:00:00+00:00", "14", "RUB", "out", "ok", 0, 1, None, None),
    )
    for (
        row_id,
        occurred_at,
        amount,
        currency,
        direction,
        status,
        uncertain,
        included,
        acct_amount,
        acct_currency,
    ) in records:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at,
             account_amount, account_currency, identity_uncertain, analytics_included)
            VALUES (?, ?, 'acct_test', ?, ?, ?, ?, NULL, 'private synthetic description', ?,
                    0, '2025-03-10T00:00:00+00:00', ?, ?, ?, ?)""",
            (
                row_id,
                f"dedupe-{row_id}",
                occurred_at,
                amount,
                currency,
                direction,
                status,
                acct_amount,
                acct_currency,
                uncertain,
                included,
            ),
        )
        connection.execute(
            """INSERT INTO transaction_source_attributes
            (transaction_id, import_id, attributes_json, source_fingerprint)
            VALUES (?, 'receipt-test', ?, ?)""",
            (
                row_id,
                json.dumps({"default_category": "Супермаркеты", "mcc": "5411"}),
                f"fp-{row_id}",
            ),
        )
    connection.execute(
        """INSERT INTO transactions
        (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
         category, description, status, is_internal_transfer, imported_at,
         identity_uncertain, analytics_included)
        VALUES ('alfa-only', 'dedupe-alfa', 'acct_alfa', '2025-03-10T16:00:00+00:00',
                '10', 'RUB', 'out', NULL, 'synthetic', 'OK', 0,
                '2025-03-10T00:00:00+00:00', 0, 1)"""
    )
    connection.commit()
    connection.close()

    query = FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow")
    batch = FinancialSQLiteReader(database, institution_id=InstitutionId.SBER).load_flows((query,))[
        0
    ]
    report = analyze_flows(batch)

    assert not batch.source_complete
    assert batch.expected_ids == (
        "certain",
        "excluded",
        "identity-uncertain",
        "signed-out",
        "unknown-currency",
        "unknown-status",
    )
    assert report.audit.amount("RUB", "out", "purchase") == Decimal("1030")
    certain = next(row for row in report.audit.decisions if row.event_id == "certain")
    assert certain.reason == "purchase"
    assert report.audit.missing_ids == ("unknown-currency",)
    assert report.audit.review_count == 2
    payload = json.dumps(overview_payload(report), ensure_ascii=False)
    assert "private synthetic description" not in payload
    assert "Synthetic" not in payload
    alfa_batch = FinancialSQLiteReader(database, institution_id=InstitutionId.ALFA).load_flows(
        (query,)
    )[0]
    assert alfa_batch.expected_ids == ("alfa-only",)


def test_reader_normalizes_offsets_and_keeps_unscopable_rows_in_inventory(tmp_path):
    database = tmp_path / "periods.sqlite3"
    SQLiteRepository(database)
    connection = sqlite3.connect(database)
    connection.execute(
        """INSERT INTO accounts
        (id, connection_id, institution_id, name, account_type, currency,
         account_number_masked, updated_at)
        VALUES ('acct_period', 'local', 'tbank', 'Synthetic', 'debit', 'RUB', NULL,
                '2025-03-01T00:00:00+00:00')"""
    )
    records = (
        ("day-before-start", "2025-03-09T15:59:59-05:00"),
        ("day-start-other-offset", "2025-03-09T19:00:00-05:00"),
        ("day-inside-after-utc-end-text", "2025-03-11T00:30:00+05:00"),
        ("legacy-space-utc", "2025-03-10 10:00:00"),
        ("iso-z-fractional", "2025-03-10T12:00:00.500000Z"),
        ("day-end-exclusive", "2025-03-11T00:00:00+03:00"),
        ("month-start-other-offset", "2025-03-31T10:00:00-05:00"),
        ("month-inside-positive-offset", "2025-04-30T23:00:00+14:00"),
        ("month-end-exclusive", "2025-05-01T00:00:00+09:00"),
        ("dst-before-start", "2025-03-08T23:59:59-05:00"),
        ("dst-start", "2025-03-09T00:00:00-05:00"),
        ("dst-after-transition", "2025-03-09T03:00:00-04:00"),
        ("dst-end-exclusive", "2025-03-10T00:00:00-04:00"),
        ("invalid-timestamp", "not-a-timestamp"),
    )
    for row_id, occurred_at in records:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at,
             identity_uncertain, analytics_included)
            VALUES (?, ?, 'acct_period', ?, '1', 'RUB', 'out', NULL, NULL, 'ok',
                    0, '2025-03-01T00:00:00+00:00', 0, 1)""",
            (row_id, f"dedupe-{row_id}", occurred_at),
        )
    connection.commit()
    connection.close()

    queries = (
        FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow"),
        FlowQuery(date(2025, 4, 1), date(2025, 5, 1), "Asia/Tokyo"),
        FlowQuery(date(2025, 3, 9), date(2025, 3, 10), "America/New_York"),
    )
    batches = FinancialSQLiteReader(database).load_flows(queries)

    assert batches[0].expected_ids == (
        "day-inside-after-utc-end-text",
        "day-start-other-offset",
        "dst-end-exclusive",
        "invalid-timestamp",
        "iso-z-fractional",
        "legacy-space-utc",
    )
    assert batches[0].expected_ids is not None
    assert "invalid-timestamp" not in {row.fact.id for row in batches[0].rows}
    assert batches[1].expected_ids == (
        "invalid-timestamp",
        "month-inside-positive-offset",
        "month-start-other-offset",
    )
    assert batches[2].expected_ids == (
        "day-before-start",
        "day-start-other-offset",
        "dst-after-transition",
        "dst-start",
        "invalid-timestamp",
    )
    for batch in batches:
        coverage = analyze_flows(batch).audit
        assert coverage.missing_ids == ("invalid-timestamp",)


def test_reader_preserves_classification_signals_without_inference(tmp_path):
    database = tmp_path / "classification-signals.sqlite3"
    SQLiteRepository(database)
    connection = sqlite3.connect(database)
    connection.execute(
        """INSERT INTO accounts
        (id, connection_id, institution_id, name, account_type, currency,
         account_number_masked, updated_at)
        VALUES ('acct_signals', 'local', 'sber', 'Synthetic', 'debit', 'RUB', NULL,
                '2025-03-10T00:00:00+00:00')"""
    )
    connection.execute(
        """INSERT INTO historical_imports
        (import_id, source_kind, imported_at, rows_total, rows_new, rows_matched,
         rows_ambiguous, rows_conflict, importer_version)
        VALUES ('receipt-signals', 'synthetic', '2025-03-10T00:00:00+00:00',
                3, 3, 0, 0, 0, 'test')"""
    )
    rows = (
        (
            "historical-signals",
            "Подарки",
            "debit",
            "booked",
            '{"default_category":"Супермаркеты","user_category":"Подарки",'
            '"source_status":"completed","mcc":"5411","private_extra":"SENTINEL"}',
        ),
        ("live-signals", "Food", "debit", "booked", None),
        (
            "unconfirmed-signals",
            "Groceries",
            "credit",
            "unknown",
            '{"default_category":"Супермаркеты","user_category":"Groceries",'
            '"source_status":"cleared"}',
        ),
    )
    for row_id, category, operation_type, status, attributes in rows:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at,
             operation_type, identity_uncertain, analytics_included)
            VALUES (?, ?, 'acct_signals', '2025-03-10T12:00:00+00:00', '10', 'RUB',
                    'out', ?, NULL, ?, 0, '2025-03-10T00:00:00+00:00', ?, 0, 1)""",
            (row_id, f"dedupe-{row_id}", category, status, operation_type),
        )
        if attributes is not None:
            connection.execute(
                """INSERT INTO transaction_source_attributes
                (transaction_id, import_id, attributes_json, source_fingerprint)
                VALUES (?, 'receipt-signals', ?, ?)""",
                (row_id, attributes, f"fp-{row_id}"),
            )
    connection.commit()
    connection.close()

    batch = FinancialSQLiteReader(database).load_flows(
        (FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow"),)
    )[0]
    facts = {row.fact.id: row.fact for row in batch.rows}
    report = analyze_flows(batch)
    decisions = {row.event_id: row for row in report.audit.decisions}

    historical = facts["historical-signals"]
    assert historical.status.value == "booked"
    assert historical.persisted_category == "Подарки"
    assert historical.bank_category == "Супермаркеты"
    assert historical.default_category == "Супермаркеты"
    assert historical.user_category == "Подарки"
    assert historical.operation_type == "debit"
    assert historical.source_status == "completed"
    assert historical.hint is None
    assert decisions["historical-signals"].reason == "purchase"
    assert next(row for row in batch.rows if row.fact.id == "historical-signals").mcc == "5411"

    live = facts["live-signals"]
    assert live.persisted_category == "Food"
    assert live.operation_type == "debit"
    assert live.bank_category == ""
    assert live.user_category is None
    assert live.hint is None
    assert decisions["live-signals"].reason == "unresolved"

    unconfirmed = facts["unconfirmed-signals"]
    assert unconfirmed.status.value == "unknown"
    assert unconfirmed.source_status == "cleared"
    assert decisions["unconfirmed-signals"].reason == "unknown_status"
    payload = json.dumps(overview_payload(report), ensure_ascii=False)
    assert "SENTINEL" not in payload
    assert "Подарки" not in payload
    assert "Food" not in payload


def test_persistent_rules_apply_to_existing_and_new_rows_and_correction_wins(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    connection = sqlite3.connect(database)
    for account_id in ("acct_old", "acct_new"):
        connection.execute(
            """INSERT INTO accounts
            (id, connection_id, institution_id, name, account_type, currency,
             account_number_masked, updated_at)
            VALUES (?, 'local', 'tbank', ?, 'debit', 'RUB', NULL, '2025-03-10T00:00:00Z')""",
            (account_id, account_id),
        )
    connection.execute(
        """INSERT INTO transactions
        (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
         category, description, status, is_internal_transfer, imported_at,
         operation_type, identity_uncertain, analytics_included)
        VALUES ('old-op', 'dedupe-old', 'acct_old', '2025-03-10T10:00:00Z', '20', 'RUB',
                'out', 'Супермаркеты', 'Synthetic shop', 'booked', 0,
                '2025-03-10T00:00:00Z', 'debit', 0, 1)"""
    )
    connection.commit()
    connection.close()

    memory_path = tmp_path / "financial-memory.sqlite3"
    confirmed_at = datetime(2025, 3, 10, 12, tzinfo=UTC)
    with sqlite3.connect(memory_path) as connection:
        store = SqliteMemoryStore(connection)
        store.initialize()
        rule = MemoryEntry(
            "rule-1", "classification:synthetic-shop", MemoryKind.RULE,
            '{"description":"Synthetic shop","direction":"out","kind":"purchase",'
            '"category":"groceries","provider":"tbank"}',
            confirmed_at, "synthetic-user-confirmation",
        )
        store.append(rule)
        store.append(MemoryEntry(
            "correction-1", "correction:old-op", MemoryKind.CORRECTION,
            '{"category":"gifts"}', confirmed_at + timedelta(seconds=1),
            "synthetic-user-confirmation",
        ))
        store.append(MemoryEntry(
            "salary-rule", "classification:salary", MemoryKind.RULE,
            '{"description":"Synthetic payroll","direction":"in","kind":"salary",'
            '"provider":"tbank"}',
            confirmed_at + timedelta(seconds=2), "synthetic-user-confirmation",
        ))
        store.append(MemoryEntry(
            "salary-source", "income-source:salary-op", MemoryKind.INCOME_SOURCE,
            '{"source":"Synthetic Employer"}',
            confirmed_at + timedelta(seconds=3), "synthetic-user-confirmation",
        ))

    connection = sqlite3.connect(database)
    connection.execute(
        """INSERT INTO transactions
        (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
         category, description, status, is_internal_transfer, imported_at,
         operation_type, identity_uncertain, analytics_included)
        VALUES ('new-op', 'dedupe-new', 'acct_new', '2025-03-10T11:00:00Z', '30', 'RUB',
                'out', NULL, 'Synthetic shop', 'booked', 0,
                '2025-03-10T13:00:00Z', 'debit', 0, 1)"""
    )
    connection.execute(
        """INSERT INTO transactions
        (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
         category, description, status, is_internal_transfer, imported_at,
         operation_type, identity_uncertain, analytics_included)
        VALUES ('salary-op', 'dedupe-salary', 'acct_new', '2025-03-10T12:00:00Z', '50', 'RUB',
                'in', NULL, 'Synthetic payroll', 'booked', 0,
                '2025-03-10T13:00:00Z', 'credit', 0, 1)"""
    )
    connection.commit()
    connection.close()

    query = FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow")
    reader = FinancialSQLiteReader(database, memory_database=memory_path)
    loaded = reader.load_flows((query,))[0]
    report = analyze_flows(loaded)
    assert loaded.memory_available
    assert report.categories[("RUB", "gifts")] == Decimal("20")
    assert report.categories[("RUB", "groceries")] == Decimal("30")
    assert report.income_by_kind[("RUB", "salary")] == Decimal("50")
    assert report.income_history[("Synthetic Employer", "RUB", date(2025, 3, 1))] == Decimal("50")
    assert not any("financial_memory" in issue for issue in report.issues)

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT category FROM transactions WHERE id='old-op'"
        ).fetchone() == ("Супермаркеты",)


def test_confirmed_transfer_memory_excludes_both_legs_and_missing_memory_is_partial(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    connection = sqlite3.connect(database)
    for account_id in ("acct_out", "acct_in"):
        connection.execute(
            """INSERT INTO accounts
            (id, connection_id, institution_id, name, account_type, currency,
             account_number_masked, updated_at)
            VALUES (?, 'local', 'tbank', ?, 'debit', 'RUB', NULL, '2025-03-10T00:00:00Z')""",
            (account_id, account_id),
        )
    for row_id, account, direction in (
        ("out-leg", "acct_out", "out"), ("in-leg", "acct_in", "in")
    ):
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at,
             operation_type, identity_uncertain, analytics_included)
            VALUES (?, ?, ?, '2025-03-10T10:00:00Z', '25', 'RUB', ?, NULL,
                    'Перевод СБП', 'booked', 0, '2025-03-10T00:00:00Z',
                    NULL, 0, 1)""",
            (row_id, "dedupe-" + row_id, account, direction),
        )
    connection.commit()
    connection.close()
    memory_path = tmp_path / "financial-memory.sqlite3"
    with sqlite3.connect(memory_path) as connection:
        store = SqliteMemoryStore(connection)
        store.initialize()
        store.append(MemoryEntry(
            "transfer-1", "transfer:out-leg:in-leg", MemoryKind.TRANSFER_CONFIRMATION,
            '{"outgoing_id":"out-leg","incoming_id":"in-leg"}',
            datetime(2025, 3, 10, 12, tzinfo=UTC), "synthetic-user-confirmation",
        ))
    query = FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow")
    report = analyze_flows(
        FinancialSQLiteReader(database, memory_database=memory_path).load_flows((query,))[0]
    )
    assert len(report.confirmed_pairs) == 1
    assert report.periods[0].income == 0 and report.periods[0].expense == 0
    assert [row.reason for row in report.audit.decisions] == [
        "internal_transfer", "internal_transfer"
    ]

    unavailable = FinancialSQLiteReader(database, memory_database=tmp_path / "missing.sqlite")
    incomplete = analyze_flows(unavailable.load_flows((query,))[0])
    assert "financial_memory_unavailable" in incomplete.issues
    assert not incomplete.complete


def test_historical_or_other_bank_transfer_peer_is_known_but_out_of_scope(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    with sqlite3.connect(database) as connection:
        for account_id, provider in (("acct_local", "tbank"), ("acct_peer", "alfa")):
            connection.execute(
                """INSERT INTO accounts
                (id, connection_id, institution_id, name, account_type, currency,
                 account_number_masked, updated_at)
                VALUES (?, 'local', ?, ?, 'debit', 'RUB', NULL, '2025-03-10T00:00:00Z')""",
                (account_id, provider, account_id),
            )
        for row_id, account, occurred_at, direction in (
            ("out-leg", "acct_local", "2025-03-10T10:00:00Z", "out"),
            ("in-leg", "acct_peer", "2025-02-10T10:00:00Z", "in"),
        ):
            connection.execute(
                """INSERT INTO transactions
                (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
                 category, description, status, is_internal_transfer, imported_at,
                 operation_type, identity_uncertain, analytics_included)
                VALUES (?, ?, ?, ?, '25', 'RUB', ?, NULL, 'СБП', 'booked', 0,
                        '2025-03-10T00:00:00Z', NULL, 0, 1)""",
                (row_id, "dedupe-" + row_id, account, occurred_at, direction),
            )
    memory_path = tmp_path / "financial-memory.sqlite3"
    with sqlite3.connect(memory_path) as connection:
        store = SqliteMemoryStore(connection)
        store.initialize()
        store.append(MemoryEntry(
            "transfer-historical", "transfer:out-leg:in-leg",
            MemoryKind.TRANSFER_CONFIRMATION,
            '{"outgoing_id":"out-leg","incoming_id":"in-leg"}',
            datetime(2025, 3, 10, 12, tzinfo=UTC), "synthetic-user-confirmation",
        ))

    query = FlowQuery(date(2025, 3, 10), date(2025, 3, 11), "Europe/Moscow")
    batch = FinancialSQLiteReader(
        database, institution_id=InstitutionId.TBANK, memory_database=memory_path
    ).load_flows((query,))[0]
    report = analyze_flows(batch)

    assert batch.expected_ids == ("out-leg",)
    assert batch.known_operation_ids == frozenset({"out-leg", "in-leg"})
    assert not report.confirmed_pairs
    assert "financial_memory_conflict" not in report.issues
    assert report.audit.decisions[0].reason == "unresolved"

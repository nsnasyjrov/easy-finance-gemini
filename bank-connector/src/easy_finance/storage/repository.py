"""SQLite repository for imported transactions."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from easy_finance.models import BankAccount, InstitutionId, Transaction, TransactionCategory


class SQLiteRepository:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            connection = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
            connection.execute("PRAGMA query_only = ON")
        else:
            connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS transactions (
                    id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    bank_operation_id TEXT,
                    occurred_at TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    category TEXT,
                    description TEXT,
                    status TEXT NOT NULL,
                    is_internal_transfer INTEGER NOT NULL,
                    imported_at TEXT NOT NULL,
                    analytics_included INTEGER,
                    source_fingerprint TEXT,
                    identity_uncertain INTEGER NOT NULL DEFAULT 0
                        CHECK(identity_uncertain IN (0, 1))
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )"""
            )
            columns = {
                str(row["name"]) for row in connection.execute("PRAGMA table_info(transactions)")
            }
            for name, declaration in (
                ("account_amount", "TEXT"),
                ("account_currency", "TEXT"),
                ("cashback_amount", "TEXT"),
                ("operation_type", "TEXT"),
                ("identity_fingerprint", "TEXT"),
                ("analytics_included", "INTEGER"),
                ("source_fingerprint", "TEXT"),
            ):
                if name not in columns:
                    connection.execute(f"ALTER TABLE transactions ADD COLUMN {name} {declaration}")
            if "identity_uncertain" not in columns:
                connection.execute(
                    "ALTER TABLE transactions ADD COLUMN identity_uncertain "
                    "INTEGER NOT NULL DEFAULT 0 CHECK(identity_uncertain IN (0, 1))"
                )
            connection.executescript(
                """CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    connection_id TEXT NOT NULL,
                    institution_id TEXT NOT NULL DEFAULT 'unknown',
                    name TEXT NOT NULL,
                    account_type TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    account_number_masked TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_runs (
                    id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    accounts_status TEXT NOT NULL,
                    operations_status TEXT NOT NULL,
                    accounts_complete INTEGER NOT NULL,
                    operations_complete INTEGER NOT NULL,
                    account_rows_received INTEGER NOT NULL,
                    accounts_parsed INTEGER NOT NULL,
                    operation_rows_received INTEGER NOT NULL,
                    operations_parsed INTEGER NOT NULL,
                    operations_unusable INTEGER NOT NULL,
                    identity_conflicts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS balance_snapshots (
                    id TEXT PRIMARY KEY,
                    sync_run_id TEXT NOT NULL REFERENCES sync_runs(id),
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    available_balance TEXT,
                    available_currency TEXT,
                    money_amount TEXT,
                    money_currency TEXT,
                    own_funds TEXT,
                    own_funds_currency TEXT,
                    as_of TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS credit_snapshots (
                    id TEXT PRIMARY KEY,
                    sync_run_id TEXT NOT NULL REFERENCES sync_runs(id),
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    credit_debt TEXT,
                    debt_currency TEXT,
                    debt_amount TEXT,
                    debt_amount_currency TEXT,
                    debt_balance TEXT,
                    debt_balance_currency TEXT,
                    credit_limit TEXT,
                    credit_limit_currency TEXT,
                    current_minimal_payment TEXT,
                    current_minimal_payment_currency TEXT,
                    next_payment_amount TEXT,
                    next_payment_currency TEXT,
                    next_payment_date TEXT,
                    grace_period_end_date TEXT,
                    remaining_payments_count INTEGER,
                    past_due_debt TEXT,
                    past_due_debt_currency TEXT,
                    goal_amount TEXT,
                    goal_amount_currency TEXT,
                    as_of TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_transactions_occurred_at
                    ON transactions(occurred_at);
                CREATE INDEX IF NOT EXISTS idx_transactions_account_time
                    ON transactions(account_id, occurred_at);
                CREATE TABLE IF NOT EXISTS historical_imports (
                    import_id TEXT PRIMARY KEY,
                    source_kind TEXT NOT NULL,
                    imported_at TEXT NOT NULL,
                    rows_total INTEGER NOT NULL,
                    rows_new INTEGER NOT NULL,
                    rows_matched INTEGER NOT NULL,
                    rows_ambiguous INTEGER NOT NULL,
                    rows_conflict INTEGER NOT NULL,
                    importer_version TEXT NOT NULL,
                    technical_status TEXT NOT NULL DEFAULT 'applied',
                    source_completeness_status TEXT NOT NULL DEFAULT 'unknown',
                    bank_reconciliation_status TEXT NOT NULL DEFAULT 'not_provided',
                    economic_classification_status TEXT NOT NULL DEFAULT 'unclassified',
                    balance_snapshot_status TEXT NOT NULL DEFAULT 'not_applicable',
                    balance_snapshot_count INTEGER NOT NULL DEFAULT 0,
                    identity_uncertain_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS historical_balance_snapshots (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    source_provider TEXT NOT NULL CHECK(source_provider = 'sber'),
                    import_id TEXT NOT NULL REFERENCES historical_imports(import_id),
                    source_origin TEXT NOT NULL,
                    UNIQUE(import_id, source_origin)
                );
                CREATE INDEX IF NOT EXISTS idx_historical_balance_account_asof
                    ON historical_balance_snapshots(account_id, as_of);
                CREATE TABLE IF NOT EXISTS transaction_source_attributes (
                    transaction_id TEXT NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
                    import_id TEXT NOT NULL REFERENCES historical_imports(import_id),
                    attributes_json TEXT NOT NULL,
                    source_fingerprint TEXT NOT NULL,
                    PRIMARY KEY(transaction_id, import_id)
                );
                CREATE INDEX IF NOT EXISTS idx_transactions_source_fingerprint
                    ON transactions(source_fingerprint);
                """
            )
            sync_columns = {
                str(row["name"]) for row in connection.execute("PRAGMA table_info(sync_runs)")
            }
            for name, declaration in (
                ("source", "TEXT NOT NULL DEFAULT 'tbank_passive_browser'"),
                ("accounts_received_at", "TEXT"),
                ("operations_received_at", "TEXT"),
                ("sync_duration_seconds", "REAL NOT NULL DEFAULT 0"),
                ("last_error_code", "TEXT"),
                ("last_error_stage", "TEXT"),
                ("last_error_message", "TEXT"),
                ("account_rejection_counts", "TEXT NOT NULL DEFAULT '{}'"),
                ("operation_rejection_counts", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if name not in sync_columns:
                    connection.execute(f"ALTER TABLE sync_runs ADD COLUMN {name} {declaration}")
            connection.execute(
                "UPDATE sync_runs SET accounts_received_at=completed_at "
                "WHERE accounts_received_at IS NULL AND accounts_status IN ('success', 'partial')"
            )
            connection.execute(
                "UPDATE sync_runs SET operations_received_at=completed_at "
                "WHERE operations_received_at IS NULL "
                "AND operations_status IN ('success', 'partial')"
            )
            connection.execute(
                "UPDATE sync_runs SET sync_duration_seconds="
                "MAX(0, julianday(completed_at)-julianday(started_at))*86400 "
                "WHERE sync_duration_seconds=0 AND started_at<>completed_at"
            )
            account_columns = {
                str(row["name"]) for row in connection.execute("PRAGMA table_info(accounts)")
            }
            institution_migration_applied = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 6"
            ).fetchone() is not None
            if "connection_id" not in account_columns:
                connection.execute(
                    "ALTER TABLE accounts ADD COLUMN connection_id TEXT NOT NULL DEFAULT 'tbank'"
                )
            if "institution_id" not in account_columns:
                connection.execute(
                    "ALTER TABLE accounts ADD COLUMN institution_id TEXT NOT NULL DEFAULT 'unknown'"
                )
            if not institution_migration_applied:
                connection.execute(
                    "UPDATE accounts SET institution_id = 'tbank' "
                    "WHERE institution_id = 'unknown' AND lower(connection_id) = 'tbank'"
                )
                connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (6, ?)",
                    (datetime.now(UTC).isoformat(),),
                )
            balance_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(balance_snapshots)")
            }
            for name in ("own_funds", "own_funds_currency"):
                if name not in balance_columns:
                    connection.execute(f"ALTER TABLE balance_snapshots ADD COLUMN {name} TEXT")
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (8, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            credit_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(credit_snapshots)")
            }
            for name in (
                "debt_amount_currency",
                "debt_balance_currency",
                "credit_limit_currency",
                "current_minimal_payment_currency",
                "next_payment_currency",
                "past_due_debt_currency",
                "goal_amount_currency",
            ):
                if name not in credit_columns:
                    connection.execute(f"ALTER TABLE credit_snapshots ADD COLUMN {name} TEXT")
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (1, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (2, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (3, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (4, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (5, ?)",
                (datetime.now(UTC).isoformat(),),
            )
            import_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(historical_imports)")
            }
            for name, declaration in (
                ("technical_status", "TEXT NOT NULL DEFAULT 'applied'"),
                ("source_completeness_status", "TEXT NOT NULL DEFAULT 'unknown'"),
                ("bank_reconciliation_status", "TEXT NOT NULL DEFAULT 'not_provided'"),
                ("economic_classification_status", "TEXT NOT NULL DEFAULT 'unclassified'"),
                ("balance_snapshot_status", "TEXT NOT NULL DEFAULT 'not_applicable'"),
                ("balance_snapshot_count", "INTEGER NOT NULL DEFAULT 0"),
                ("identity_uncertain_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if name not in import_columns:
                    connection.execute(
                        f"ALTER TABLE historical_imports ADD COLUMN {name} {declaration}"
                    )
            connection.executescript(
                """CREATE TABLE IF NOT EXISTS historical_balance_snapshots (
                    id TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL REFERENCES accounts(id),
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    as_of TEXT NOT NULL,
                    source_provider TEXT NOT NULL CHECK(source_provider = 'sber'),
                    import_id TEXT NOT NULL REFERENCES historical_imports(import_id),
                    source_origin TEXT NOT NULL,
                    UNIQUE(import_id, source_origin)
                );
                CREATE INDEX IF NOT EXISTS idx_historical_balance_account_asof
                    ON historical_balance_snapshots(account_id, as_of);
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (7, ?)",
                (datetime.now(UTC).isoformat(),),
            )

    @staticmethod
    def _dedupe_key(transaction: Transaction) -> str:
        if transaction.bank_operation_id:
            source = f"{transaction.account_id}|bank-id|{transaction.bank_operation_id}"
        else:
            source = "|".join(
                (
                    transaction.account_id,
                    transaction.occurred_at.isoformat(),
                    str(transaction.amount),
                    transaction.currency,
                    (transaction.description or "").casefold().strip(),
                )
            )
        return hashlib.sha256(source.encode("utf-8")).hexdigest()

    def save_transactions(self, transactions: list[Transaction]) -> int:
        inserted = 0
        with closing(self._connect()) as connection, connection:
            for transaction in transactions:
                category = transaction.category.name if transaction.category else None
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO transactions
                    (id, dedupe_key, account_id, bank_operation_id, occurred_at, amount, currency,
                     direction,
                     category, description, status, is_internal_transfer, imported_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        transaction.id,
                        self._dedupe_key(transaction),
                        transaction.account_id,
                        transaction.bank_operation_id,
                        transaction.occurred_at.isoformat(),
                        str(transaction.amount),
                        transaction.currency,
                        transaction.direction.value,
                        category,
                        transaction.description,
                        transaction.status,
                        int(transaction.is_internal_transfer),
                        transaction.imported_at.isoformat(),
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    @staticmethod
    def create_consistent_backup(source: Path, destination: Path) -> None:
        """Use SQLite's backup API to include a consistent view of WAL databases."""
        if not source.is_file():
            raise FileNotFoundError("Database file does not exist")
        if destination.exists():
            raise FileExistsError("Backup destination already exists")
        destination.parent.mkdir(parents=True, exist_ok=True)
        source_uri = f"{source.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True)) as origin:
            with closing(sqlite3.connect(destination)) as backup:
                origin.backup(backup)

    def apply_historical_import(
        self,
        *,
        import_id: str,
        source_kind: str,
        imported_at: datetime,
        rows: list[dict[str, Any]],
        counts: dict[str, int],
        importer_version: str,
        expected_state_fingerprint: str,
        balance_snapshots: list[dict[str, Any]] | None = None,
        balance_snapshot_status: str = "not_applicable",
        source_completeness_status: str = "unknown",
        bank_reconciliation_status: str = "not_provided",
        economic_classification_status: str = "unclassified",
    ) -> dict[str, int | bool | str]:
        """Atomically persist reconciled historical operations and provenance."""
        if self.read_only:
            raise RuntimeError("Historical import requires a writable repository")
        if source_kind not in {"csv", "xlsx", "pdf"}:
            raise ValueError("unsupported statement source kind")
        if counts.get("ambiguous", 0) or counts.get("conflict", 0):
            raise ValueError("unresolved reconciliation rows prevent import")
        allowed_statuses = {
            "balance_snapshot_status": {
                "not_applicable", "available", "unavailable", "account_unresolved"
            },
            "source_completeness_status": {
                "unknown", "partial", "claimed_complete", "verified_complete"
            },
            "bank_reconciliation_status": {"not_provided", "pending", "passed", "failed"},
            "economic_classification_status": {"unclassified", "partial", "classified"},
        }
        supplied_statuses = {
            "balance_snapshot_status": balance_snapshot_status,
            "source_completeness_status": source_completeness_status,
            "bank_reconciliation_status": bank_reconciliation_status,
            "economic_classification_status": economic_classification_status,
        }
        if any(value not in allowed_statuses[key] for key, value in supplied_statuses.items()):
            raise ValueError("invalid historical import assessment status")
        snapshots = balance_snapshots or []
        if len({str(row.get("source_origin")) for row in snapshots}) != len(snapshots):
            raise ValueError("historical snapshot provenance must be unique")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if self._reconciliation_fingerprint(connection) != expected_state_fingerprint:
                raise sqlite3.IntegrityError("database changed since reconciliation preview")
            matched_ids = [
                str(item.get("local_transaction_id"))
                for item in rows
                if item.get("state") == "matched"
            ]
            if len(matched_ids) != len(set(matched_ids)):
                raise sqlite3.IntegrityError("reconciliation plan reuses a local transaction")
            claimed_ids = set(matched_ids)
            new_identity_fingerprints: list[str] = []
            for item in rows:
                transaction = item.get("transaction")
                if item.get("state") != "new" or not isinstance(transaction, Transaction):
                    continue
                identity_fingerprint = item.get("identity_fingerprint")
                identity_ordinal = item.get("identity_ordinal", 0)
                if (
                    not isinstance(identity_fingerprint, str)
                    or not isinstance(identity_ordinal, int)
                    or identity_ordinal < 0
                ):
                    raise ValueError("invalid historical identity instance")
                new_identity_fingerprints.append(identity_fingerprint)
            if len(new_identity_fingerprints) != len(set(new_identity_fingerprints)):
                raise sqlite3.IntegrityError("reconciliation plan reuses an identity instance")
            prior = connection.execute(
                "SELECT * FROM historical_imports WHERE import_id = ?",
                (import_id,),
            ).fetchone()
            if prior is not None:
                connection.rollback()
                return {
                    "already_imported": True,
                    "inserted": int(prior["rows_new"]),
                    "matched": int(prior["rows_matched"]),
                    "enriched": 0,
                    "balance_snapshots": int(prior["balance_snapshot_count"]),
                    "identity_uncertain": int(prior["identity_uncertain_count"]),
                    "balance_snapshot_status": str(prior["balance_snapshot_status"]),
                    "source_completeness_status": str(prior["source_completeness_status"]),
                    "bank_reconciliation_status": str(prior["bank_reconciliation_status"]),
                    "economic_classification_status": str(
                        prior["economic_classification_status"]
                    ),
                }

            connection.execute(
                """INSERT INTO historical_imports
                (import_id, source_kind, imported_at, rows_total, rows_new, rows_matched,
                 rows_ambiguous, rows_conflict, importer_version, technical_status,
                 source_completeness_status, bank_reconciliation_status,
                 economic_classification_status, balance_snapshot_status,
                 balance_snapshot_count, identity_uncertain_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'applied', ?, ?, ?, ?, ?, ?)""",
                (
                    import_id,
                    source_kind,
                    imported_at.astimezone(UTC).isoformat(),
                    counts.get("total", len(rows)),
                    counts.get("new", 0),
                    counts.get("matched", 0),
                    counts.get("ambiguous", 0),
                    counts.get("conflict", 0),
                    importer_version,
                    source_completeness_status,
                    bank_reconciliation_status,
                    economic_classification_status,
                    balance_snapshot_status,
                    len(snapshots),
                    counts.get("identity_uncertain", 0),
                ),
            )
            inserted = matched = enriched = 0
            baseline_transactions = connection.execute(
                "SELECT id, account_id, occurred_at, amount, currency, direction, "
                "description, bank_operation_id FROM transactions"
            ).fetchall()
            for item in rows:
                transaction = item.get("transaction")
                fingerprint = item.get("source_fingerprint")
                identity_fingerprint = item.get("identity_fingerprint")
                attributes = item.get("attributes")
                state = item.get("state")
                if (
                    not isinstance(transaction, Transaction)
                    or not isinstance(fingerprint, str)
                    or not isinstance(identity_fingerprint, str)
                ):
                    raise ValueError("invalid normalized import row")
                if not isinstance(attributes, dict) or state not in {"new", "matched"}:
                    raise ValueError("invalid reconciliation plan row")

                if state == "new":
                    description = " ".join(str(transaction.description or "").casefold().split())
                    live_candidates = [
                        candidate
                        for candidate in baseline_transactions
                        if candidate["account_id"] == transaction.account_id
                        and candidate["occurred_at"]
                        == transaction.occurred_at.astimezone(UTC).isoformat()
                        and candidate["currency"] == transaction.currency
                        and candidate["direction"] == transaction.direction.value
                        and description
                        and abs(Decimal(str(candidate["amount"]))) == abs(transaction.amount)
                        and " ".join(str(candidate["description"] or "").casefold().split())
                        == description
                        and candidate["id"] not in claimed_ids
                        and (
                            candidate["bank_operation_id"] is None
                            or transaction.bank_operation_id is None
                            or candidate["bank_operation_id"] == transaction.bank_operation_id
                        )
                    ]
                    if len(live_candidates) > 1:
                        raise sqlite3.IntegrityError("concurrent import match is ambiguous")
                    if live_candidates:
                        candidate = live_candidates[0]
                        if (
                            candidate["bank_operation_id"] is not None
                            and transaction.bank_operation_id is not None
                            and candidate["bank_operation_id"] != transaction.bank_operation_id
                        ):
                            raise sqlite3.IntegrityError("concurrent import identity conflicts")
                        transaction_id = str(candidate["id"])
                        claimed_ids.add(transaction_id)
                        included = attributes.get("analytics_included")
                        connection.execute(
                            """UPDATE transactions SET category=COALESCE(category, ?),
                            analytics_included=COALESCE(?, analytics_included)
                            WHERE id = ?""",
                            (
                                transaction.category.name if transaction.category else None,
                                int(included) if isinstance(included, bool) else None,
                                transaction_id,
                            ),
                        )
                        matched += 1
                        enriched += 1
                    else:
                        transaction_id = f"hist_{identity_fingerprint[:40]}"
                        identity_ordinal = int(item.get("identity_ordinal", 0))
                        dedupe_key = self._dedupe_key(transaction)
                        if identity_ordinal:
                            dedupe_key = hashlib.sha256(
                                f"{dedupe_key}|historical-occurrence:{identity_ordinal}".encode()
                            ).hexdigest()
                        stable = transaction.model_copy(
                            update={
                                "id": transaction_id,
                                "imported_at": imported_at.astimezone(UTC),
                            }
                        )
                        category = stable.category.name if stable.category else None
                        included = attributes.get("analytics_included")
                        cursor = connection.execute(
                            """INSERT INTO transactions
                            (id, dedupe_key, account_id, bank_operation_id, occurred_at, amount,
                             currency, direction, category, description, status,
                             is_internal_transfer, imported_at, analytics_included,
                             identity_fingerprint, source_fingerprint, identity_uncertain)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                stable.id,
                                dedupe_key,
                                stable.account_id,
                                stable.bank_operation_id,
                                stable.occurred_at.astimezone(UTC).isoformat(),
                                str(stable.amount),
                                stable.currency,
                                stable.direction.value,
                                category,
                                stable.description,
                                stable.status,
                                int(stable.is_internal_transfer),
                                stable.imported_at.isoformat(),
                                int(included) if isinstance(included, bool) else None,
                                identity_fingerprint,
                                fingerprint,
                                int(attributes.get("identity_uncertain") is True),
                            ),
                        )
                        if cursor.rowcount != 1:
                            raise sqlite3.IntegrityError(
                                "historical transaction identity collision"
                            )
                        transaction_id = stable.id
                        inserted += 1
                else:
                    candidate_id = item.get("local_transaction_id")
                    if not isinstance(candidate_id, str):
                        raise ValueError("matched row has no local transaction ID")
                    transaction_id = candidate_id
                    prior_attributes = connection.execute(
                        "SELECT 1 FROM transaction_source_attributes "
                        "WHERE transaction_id = ? AND import_id = ?",
                        (transaction_id, import_id),
                    ).fetchone()
                    included = attributes.get("analytics_included")
                    connection.execute(
                        """UPDATE transactions SET
                        category=COALESCE(category, ?),
                        analytics_included=COALESCE(?, analytics_included),
                        identity_uncertain=MAX(identity_uncertain, ?)
                        WHERE id = ?""",
                        (
                            transaction.category.name if transaction.category else None,
                            int(included) if isinstance(included, bool) else None,
                            int(attributes.get("identity_uncertain") is True),
                            transaction_id,
                        ),
                    )
                    if connection.execute("SELECT changes()").fetchone()[0] != 1:
                        raise ValueError("matched transaction disappeared during import")
                    matched += 1
                    enriched += int(prior_attributes is None)

                connection.execute(
                    """INSERT OR IGNORE INTO transaction_source_attributes
                    (transaction_id, import_id, attributes_json, source_fingerprint)
                    VALUES (?, ?, ?, ?)""",
                    (
                        transaction_id,
                        import_id,
                        json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                        fingerprint,
                    ),
                )
            connection.execute(
                "UPDATE historical_imports SET rows_new = ?, rows_matched = ? WHERE import_id = ?",
                (inserted, matched, import_id),
            )
            for snapshot in snapshots:
                try:
                    amount = Decimal(str(snapshot["amount"]))
                    as_of = datetime.fromisoformat(str(snapshot["as_of"]))
                    if not amount.is_finite() or as_of.utcoffset() is None:
                        raise ValueError
                    provider = str(snapshot["source_provider"])
                    if provider != "sber":
                        raise ValueError
                    required = ("id", "account_id", "currency", "source_origin")
                    if any(not isinstance(snapshot.get(key), str) or not snapshot[key]
                           for key in required):
                        raise ValueError
                except (KeyError, ValueError, TypeError):
                    raise ValueError("invalid historical balance snapshot") from None
                connection.execute(
                    """INSERT INTO historical_balance_snapshots
                    (id, account_id, amount, currency, as_of, source_provider, import_id,
                     source_origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        snapshot["id"], snapshot["account_id"], str(amount),
                        snapshot["currency"], as_of.astimezone(UTC).isoformat(), provider,
                        import_id, snapshot["source_origin"],
                    ),
                )
            connection.execute(
                "UPDATE historical_imports SET balance_snapshot_count = ? WHERE import_id = ?",
                (len(snapshots), import_id),
            )
            connection.commit()
            return {
                "already_imported": False,
                "inserted": inserted,
                "matched": matched,
                "enriched": enriched,
                "balance_snapshots": len(snapshots),
                "balance_snapshot_status": balance_snapshot_status,
                "source_completeness_status": source_completeness_status,
                "bank_reconciliation_status": bank_reconciliation_status,
                "economic_classification_status": economic_classification_status,
            }
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_transactions(
        self, account_id: str | None = None, since: datetime | None = None
    ) -> list[Transaction]:
        query = "SELECT * FROM transactions"
        conditions: list[str] = []
        parameters: list[str] = []
        if account_id is not None:
            conditions.append("account_id = ?")
            parameters.append(account_id)
        if since is not None:
            conditions.append("occurred_at >= ?")
            parameters.append(since.isoformat())
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY occurred_at DESC, id"
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._transaction_from_row(row) for row in rows]

    @staticmethod
    def _transaction_from_row(row: sqlite3.Row) -> Transaction:
        return Transaction(
            id=row["id"],
            bank_operation_id=row["bank_operation_id"],
            account_id=row["account_id"],
            occurred_at=datetime.fromisoformat(row["occurred_at"]),
            amount=row["amount"],
            currency=row["currency"],
            direction=row["direction"],
            category=TransactionCategory(name=row["category"]) if row["category"] else None,
            description=row["description"],
            status=row["status"],
            is_internal_transfer=bool(row["is_internal_transfer"]),
            imported_at=datetime.fromisoformat(row["imported_at"]),
        )

    @staticmethod
    def _reconciliation_fingerprint(connection: sqlite3.Connection) -> str:
        state: dict[str, list[dict[str, Any]]] = {"accounts": [], "transactions": []}
        for table in ("accounts", "transactions"):
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists is not None:
                state[table] = [
                    dict(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY id")
                ]
        payload = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def empty_reconciliation_fingerprint() -> str:
        payload = json.dumps(
            {"accounts": [], "transactions": []},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def reconciliation_snapshot(
        self,
    ) -> tuple[list[dict[str, Any]], list[Transaction], str, list[dict[str, Any]]]:
        """Read accounts and transactions from one SQLite snapshot for planning."""
        connection = self._connect()
        try:
            connection.execute("BEGIN")
            account_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
            ).fetchone()
            transaction_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions'"
            ).fetchone()
            accounts = (
                [dict(row) for row in connection.execute("SELECT * FROM accounts ORDER BY id")]
                if account_table is not None
                else []
            )
            transaction_rows = (
                connection.execute("SELECT * FROM transactions ORDER BY id").fetchall()
                if transaction_table is not None
                else []
            )
            fingerprint = self._reconciliation_fingerprint(connection)
            transactions = [self._transaction_from_row(row) for row in transaction_rows]
            persisted_transactions = [dict(row) for row in transaction_rows]
            return accounts, transactions, fingerprint, persisted_transactions
        finally:
            connection.rollback()
            connection.close()

    def list_account_ids(self) -> list[str]:
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(
                "SELECT DISTINCT account_id FROM transactions ORDER BY account_id"
            ).fetchall()
        return [str(row["account_id"]) for row in rows]

    def save_bank_sync(
        self,
        *,
        run: dict[str, Any],
        accounts: list[dict[str, Any]],
        transactions: list[dict[str, Any]],
        balances: list[dict[str, Any]],
        credits: list[dict[str, Any]],
    ) -> int:
        """Atomically upsert normalized records and append snapshots/run metadata."""
        conflicts = 0
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """INSERT INTO sync_runs
                (id, started_at, completed_at, status, accounts_status, operations_status,
                 accounts_complete, operations_complete, account_rows_received,
                 accounts_parsed, operation_rows_received, operations_parsed,
                 operations_unusable, identity_conflicts, source, accounts_received_at,
                 operations_received_at, sync_duration_seconds, last_error_code,
                 last_error_stage, last_error_message, account_rejection_counts,
                 operation_rejection_counts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    *(
                        run[name]
                        for name in (
                            "id",
                            "started_at",
                            "completed_at",
                            "status",
                            "accounts_status",
                            "operations_status",
                            "accounts_complete",
                            "operations_complete",
                            "account_rows_received",
                            "accounts_parsed",
                            "operation_rows_received",
                            "operations_parsed",
                            "operations_unusable",
                            "identity_conflicts",
                        )
                    ),
                    run.get("source", "tbank_passive_browser"),
                    run.get("accounts_received_at"),
                    run.get("operations_received_at"),
                    run.get("sync_duration_seconds", 0.0),
                    run.get("last_error_code"),
                    run.get("last_error_stage"),
                    run.get("last_error_message"),
                    json.dumps(run.get("account_rejection_counts", {}), sort_keys=True),
                    json.dumps(run.get("operation_rejection_counts", {}), sort_keys=True),
                ),
            )
            for account in accounts:
                connection.execute(
                    """INSERT INTO accounts
                    (id, connection_id, institution_id, name, account_type, currency,
                     account_number_masked, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                    institution_id=excluded.institution_id,
                    account_type=excluded.account_type, currency=excluded.currency,
                    account_number_masked=COALESCE(excluded.account_number_masked,
                                                    accounts.account_number_masked),
                    updated_at=excluded.updated_at""",
                    (
                        account["id"],
                        account["connection_id"],
                        account.get(
                            "institution_id",
                            "tbank"
                            if str(account.get("connection_id", "")).casefold() == "tbank"
                            else "unknown",
                        ),
                        account["name"],
                        account["account_type"],
                        account["currency"],
                        account["account_number_masked"],
                        account["updated_at"],
                    ),
                )
            for transaction in transactions:
                prior = connection.execute(
                    "SELECT identity_fingerprint FROM transactions WHERE dedupe_key = ?",
                    (transaction["dedupe_key"],),
                ).fetchone()
                if prior is None:
                    candidates = connection.execute(
                        """SELECT id, amount, description, bank_operation_id
                        FROM transactions WHERE source_fingerprint IS NOT NULL
                        AND account_id = ? AND occurred_at = ? AND currency = ?
                        AND direction = ?""",
                        (
                            transaction["account_id"],
                            transaction["occurred_at"],
                            transaction["currency"],
                            transaction["direction"],
                        ),
                    ).fetchall()
                    amount = Decimal(str(transaction["amount"]))
                    description = " ".join(
                        str(transaction.get("description") or "").casefold().split()
                    )
                    candidates = [
                        candidate
                        for candidate in candidates
                        if abs(Decimal(str(candidate["amount"]))) == abs(amount)
                        and description
                        and " ".join(str(candidate["description"] or "").casefold().split())
                        == description
                    ]
                    if len(candidates) > 1:
                        conflicts += 1
                        continue
                    if len(candidates) == 1:
                        candidate = candidates[0]
                        incoming_operation_id = transaction.get("bank_operation_id")
                        if (
                            candidate["bank_operation_id"] is not None
                            and candidate["bank_operation_id"] != incoming_operation_id
                        ):
                            conflicts += 1
                            continue
                        connection.execute(
                            """UPDATE transactions SET dedupe_key = ?,
                            bank_operation_id = COALESCE(bank_operation_id, ?),
                            account_amount = COALESCE(?, account_amount),
                            account_currency = COALESCE(?, account_currency),
                            cashback_amount = COALESCE(?, cashback_amount),
                            operation_type = COALESCE(?, operation_type),
                            identity_fingerprint = ?,
                            status = CASE WHEN ? = '' THEN status ELSE ? END,
                            imported_at = ? WHERE id = ?""",
                            (
                                transaction["dedupe_key"],
                                incoming_operation_id,
                                transaction.get("account_amount"),
                                transaction.get("account_currency"),
                                transaction.get("cashback_amount"),
                                transaction.get("operation_type"),
                                transaction["identity_fingerprint"],
                                transaction["status"],
                                transaction["status"],
                                transaction["imported_at"],
                                candidate["id"],
                            ),
                        )
                        continue
                if prior is not None and prior[0] != transaction["identity_fingerprint"]:
                    conflicts += 1
                    continue
                connection.execute(
                    """INSERT INTO transactions
                    (id, dedupe_key, account_id, bank_operation_id, occurred_at, amount,
                     currency, direction, category, description, status,
                     is_internal_transfer, imported_at, account_amount, account_currency,
                     cashback_amount, operation_type, identity_fingerprint, identity_uncertain)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(dedupe_key) DO UPDATE SET
                    status=CASE WHEN excluded.status='' THEN transactions.status
                                ELSE excluded.status END,
                    description=COALESCE(excluded.description, transactions.description),
                    account_amount=COALESCE(excluded.account_amount, transactions.account_amount),
                    account_currency=COALESCE(excluded.account_currency,
                                              transactions.account_currency),
                    cashback_amount=COALESCE(excluded.cashback_amount,
                                             transactions.cashback_amount),
                    operation_type=COALESCE(excluded.operation_type, transactions.operation_type),
                    identity_uncertain=MAX(transactions.identity_uncertain,
                                           excluded.identity_uncertain),
                    imported_at=excluded.imported_at""",
                    tuple(
                        transaction[name]
                        for name in (
                            "id",
                            "dedupe_key",
                            "account_id",
                            "bank_operation_id",
                            "occurred_at",
                            "amount",
                            "currency",
                            "direction",
                            "category",
                            "description",
                            "status",
                            "is_internal_transfer",
                            "imported_at",
                            "account_amount",
                            "account_currency",
                            "cashback_amount",
                            "operation_type",
                            "identity_fingerprint",
                        )
                    ) + (transaction.get("identity_uncertain", 0),),
                )
            for snapshot in balances:
                connection.execute(
                    """INSERT INTO balance_snapshots
                    (id, sync_run_id, account_id, available_balance, available_currency,
                     money_amount, money_currency, own_funds, own_funds_currency, as_of)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    tuple(
                        snapshot.get(name)
                        for name in (
                            "id",
                            "sync_run_id",
                            "account_id",
                            "available_balance",
                            "available_currency",
                            "money_amount",
                            "money_currency",
                            "own_funds",
                            "own_funds_currency",
                            "as_of",
                        )
                    ),
                )
            for snapshot in credits:
                connection.execute(
                    """INSERT INTO credit_snapshots
                    (id, sync_run_id, account_id, credit_debt, debt_currency, debt_amount,
                     debt_amount_currency, debt_balance, debt_balance_currency, credit_limit,
                     credit_limit_currency, current_minimal_payment,
                     current_minimal_payment_currency, next_payment_amount, next_payment_currency,
                     next_payment_date, grace_period_end_date, remaining_payments_count,
                     past_due_debt, past_due_debt_currency, goal_amount,
                     goal_amount_currency, as_of)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    tuple(
                        snapshot[name]
                        for name in (
                            "id",
                            "sync_run_id",
                            "account_id",
                            "credit_debt",
                            "debt_currency",
                            "debt_amount",
                            "debt_amount_currency",
                            "debt_balance",
                            "debt_balance_currency",
                            "credit_limit",
                            "credit_limit_currency",
                            "current_minimal_payment",
                            "current_minimal_payment_currency",
                            "next_payment_amount",
                            "next_payment_currency",
                            "next_payment_date",
                            "grace_period_end_date",
                            "remaining_payments_count",
                            "past_due_debt",
                            "past_due_debt_currency",
                            "goal_amount",
                            "goal_amount_currency",
                            "as_of",
                        )
                    ),
                )
            connection.execute(
                """UPDATE sync_runs SET identity_conflicts = ?,
                    status = CASE WHEN ? > 0 AND status = 'success'
                                  THEN 'partial' ELSE status END,
                    operations_complete = CASE WHEN ? > 0 THEN 0
                                               ELSE operations_complete END,
                    operations_status = CASE WHEN ? > 0 AND operations_status = 'success'
                                             THEN 'partial' ELSE operations_status END
                    WHERE id = ?""",
                (conflicts, conflicts, conflicts, conflicts, run["id"]),
            )
        return conflicts

    def list_accounts(
        self,
        *,
        institution_id: InstitutionId | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT id, connection_id, institution_id, name, account_type, currency, "
            "account_number_masked, updated_at FROM accounts"
        )
        params: list[str | int] = []
        if institution_id is not None:
            query += " WHERE institution_id = ?"
            params.append(institution_id.value)
        query += " ORDER BY name, id"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        with closing(self._connect()) as connection, connection:
            return [dict(row) for row in connection.execute(query, params)]

    def register_account(self, account: BankAccount, *, updated_at: datetime | None = None) -> None:
        """Register a local account with an explicit stable financial institution ID."""
        if self.read_only:
            raise RuntimeError("read-only repository cannot register accounts")
        if account.institution_id == "unknown":
            raise ValueError("account institution must be explicit")
        timestamp = (updated_at or datetime.now(UTC)).astimezone(UTC).isoformat()
        with closing(self._connect()) as connection, connection:
            existing = connection.execute(
                "SELECT institution_id FROM accounts WHERE id = ?", (account.id,)
            ).fetchone()
            if existing is not None and str(existing["institution_id"]) != account.institution_id:
                raise ValueError("account ID already belongs to another institution")
            connection.execute(
                """INSERT INTO accounts
                (id, connection_id, institution_id, name, account_type, currency,
                 account_number_masked, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    connection_id=excluded.connection_id,
                    name=excluded.name,
                    account_type=excluded.account_type,
                    currency=excluded.currency,
                    account_number_masked=COALESCE(excluded.account_number_masked,
                                                    accounts.account_number_masked),
                    updated_at=excluded.updated_at""",
                (
                    account.id,
                    account.connection_id,
                    account.institution_id,
                    account.name,
                    account.account_type,
                    account.currency,
                    account.account_number_masked,
                    timestamp,
                ),
            )

    def count_accounts(self, *, institution_id: InstitutionId | None = None) -> int:
        query = "SELECT COUNT(*) FROM accounts"
        params: tuple[str, ...] = ()
        if institution_id is not None:
            query += " WHERE institution_id = ?"
            params = (institution_id.value,)
        with closing(self._connect()) as connection, connection:
            row = connection.execute(query, params).fetchone()
            return int(row[0])

    def list_persisted_transactions(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        *,
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
        direction: str | None = None,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = """SELECT t.id, t.account_id,
            COALESCE(a.institution_id, 'unknown') AS institution_id,
            t.occurred_at, t.amount,
            t.currency, t.direction, t.account_amount, t.account_currency, t.cashback_amount,
            t.operation_type, t.category, t.description, t.status, {analytics_column},
            {identity_column}, {source_attributes} AS source_attributes_json FROM transactions t
            LEFT JOIN accounts a ON a.id=t.account_id"""
        clauses: list[str] = []
        params: list[str | int] = []
        if since is not None:
            clauses.append("t.occurred_at >= ?")
            params.append(_utc_iso(since))
        if until is not None:
            clauses.append("t.occurred_at < ?")
            params.append(_utc_iso(until))
        if account_id is not None:
            clauses.append("t.account_id = ?")
            params.append(account_id)
        if institution_id is not None:
            clauses.append("a.institution_id = ?")
            params.append(institution_id.value)
        if direction is not None:
            clauses.append("t.direction = ?")
            params.append(direction)
        if status is not None:
            clauses.append("t.status = ?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY t.occurred_at DESC, t.id"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        with closing(self._connect()) as connection, connection:
            transaction_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions'"
            ).fetchone()
            if transaction_table is None:
                return []
            transaction_columns = {
                str(column["name"])
                for column in connection.execute("PRAGMA table_info(transactions)")
            }
            analytics_column = (
                "t.analytics_included AS analytics_included"
                if "analytics_included" in transaction_columns
                else "NULL AS analytics_included"
            )
            identity_column = (
                "t.identity_uncertain AS identity_uncertain"
                if "identity_uncertain" in transaction_columns
                else "0 AS identity_uncertain"
            )
            attributes_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='transaction_source_attributes'"
            ).fetchone()
            source_attributes = (
                "(SELECT attributes_json FROM transaction_source_attributes s "
                "WHERE s.transaction_id=t.id "
                "ORDER BY s.import_id DESC LIMIT 1)"
                if attributes_table is not None
                else "NULL"
            )
            rows = connection.execute(
                query.format(
                    source_attributes=source_attributes,
                    analytics_column=analytics_column,
                    identity_column=identity_column,
                ),
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_attributes = item.pop("source_attributes_json", None)
            attributes: object = None
            if isinstance(raw_attributes, str):
                try:
                    attributes = json.loads(raw_attributes)
                except json.JSONDecodeError:
                    attributes = None
            item["mcc"] = attributes.get("mcc") if isinstance(attributes, dict) else None
            result.append(item)
        return result

    def count_persisted_transactions(
        self,
        since: datetime | None = None,
        until: datetime | None = None,
        *,
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
        direction: str | None = None,
        status: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[str] = []
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(_utc_iso(since))
        if until is not None:
            clauses.append("occurred_at < ?")
            params.append(_utc_iso(until))
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if institution_id is not None:
            clauses.append(
                "account_id IN (SELECT id FROM accounts WHERE institution_id = ?)"
            )
            params.append(institution_id.value)
        if direction is not None:
            clauses.append("direction = ?")
            params.append(direction)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        query = "SELECT COUNT(*) FROM transactions"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with closing(self._connect()) as connection, connection:
            transaction_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transactions'"
            ).fetchone()
            if transaction_table is None:
                return 0
            row = connection.execute(query, params).fetchone()
            return int(row[0])

    def list_balance_history(
        self,
        *,
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        query = """SELECT id, account_id, institution_id, available_balance,
            available_currency, money_amount, money_currency, as_of, source_kind,
            snapshot_amount, snapshot_currency, source_origin FROM (
            SELECT b.id AS id, b.account_id AS account_id, a.institution_id AS institution_id,
                b.available_balance AS available_balance,
                b.available_currency AS available_currency, b.money_amount AS money_amount,
                b.money_currency AS money_currency, b.as_of AS as_of,
                'sync' AS source_kind, NULL AS snapshot_amount, NULL AS snapshot_currency,
                NULL AS source_origin
            FROM balance_snapshots b JOIN accounts a ON a.id=b.account_id
            UNION ALL
            SELECT h.id AS id, h.account_id AS account_id, a.institution_id AS institution_id,
                NULL AS available_balance, NULL AS available_currency, NULL AS money_amount,
                NULL AS money_currency, h.as_of AS as_of, 'historical_statement' AS source_kind,
                h.amount AS snapshot_amount, h.currency AS snapshot_currency,
                h.source_origin AS source_origin
            FROM historical_balance_snapshots h JOIN accounts a ON a.id=h.account_id
            )"""
        params: list[str | int] = []
        clauses: list[str] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if institution_id is not None:
            clauses.append("institution_id = ?")
            params.append(institution_id.value)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY as_of DESC, id LIMIT ? OFFSET ?"
        params.extend((limit, offset))
        with closing(self._connect()) as connection, connection:
            return [dict(row) for row in connection.execute(query, params)]

    def count_balance_history(
        self,
        *,
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
    ) -> int:
        query = """SELECT COUNT(*) FROM (
            SELECT b.id, b.account_id, a.institution_id
            FROM balance_snapshots b JOIN accounts a ON a.id=b.account_id
            UNION ALL
            SELECT h.id, h.account_id, a.institution_id
            FROM historical_balance_snapshots h JOIN accounts a ON a.id=h.account_id
            )"""
        params: list[str] = []
        clauses: list[str] = []
        if account_id is not None:
            clauses.append("account_id = ?")
            params.append(account_id)
        if institution_id is not None:
            clauses.append("institution_id = ?")
            params.append(institution_id.value)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with closing(self._connect()) as connection, connection:
            row = connection.execute(query, params).fetchone()
            return int(row[0])

    def summary(self, *, institution_id: InstitutionId | None = None) -> dict[str, Any]:
        with closing(self._connect()) as connection, connection:
            transaction_query = (
                "SELECT t.currency, t.direction, t.amount, t.status, t.analytics_included "
                "FROM transactions t"
            )
            balance_query = """SELECT b.account_id, COALESCE(a.institution_id, 'unknown')
                AS institution_id, a.name,
                a.account_type, a.currency,
                b.available_balance, b.available_currency, b.money_amount, b.money_currency,
                b.as_of FROM balance_snapshots b JOIN accounts a ON a.id=b.account_id"""
            credit_query = """SELECT c.account_id, COALESCE(a.institution_id, 'unknown')
                AS institution_id, a.name,
                a.account_type, c.credit_debt,
                c.debt_currency, c.debt_amount, c.debt_amount_currency, c.debt_balance,
                c.debt_balance_currency, c.credit_limit, c.credit_limit_currency,
                c.current_minimal_payment, c.current_minimal_payment_currency,
                c.next_payment_amount, c.next_payment_currency, c.next_payment_date,
                c.grace_period_end_date, c.remaining_payments_count, c.past_due_debt,
                c.past_due_debt_currency, c.goal_amount, c.goal_amount_currency, c.as_of
                FROM credit_snapshots c JOIN accounts a ON a.id=c.account_id"""
            transaction_params: tuple[str, ...] = ()
            snapshot_params: tuple[str, ...] = ()
            if institution_id is not None:
                transaction_query += (
                    " JOIN accounts a ON a.id=t.account_id WHERE a.institution_id = ?"
                )
                transaction_params = snapshot_params = (institution_id.value,)
            rows = connection.execute(transaction_query, transaction_params).fetchall()
            latest_balance = (
                "b.id=(SELECT b2.id FROM balance_snapshots b2 "
                "WHERE b2.account_id=b.account_id ORDER BY b2.as_of DESC, b2.id DESC LIMIT 1)"
            )
            latest_credit = (
                "c.id=(SELECT c2.id FROM credit_snapshots c2 "
                "WHERE c2.account_id=c.account_id ORDER BY c2.as_of DESC, c2.id DESC LIMIT 1)"
            )
            if institution_id is not None:
                latest_balance += " AND a.institution_id = ?"
                latest_credit += " AND a.institution_id = ?"
            balances = connection.execute(
                balance_query + " WHERE " + latest_balance + " ORDER BY a.name, b.account_id",
                snapshot_params,
            ).fetchall()
            credits = connection.execute(
                credit_query + " WHERE " + latest_credit + " ORDER BY a.name, c.account_id",
                snapshot_params,
            ).fetchall()
        totals: dict[tuple[str, str], Decimal] = {}
        for row in rows:
            if str(row["status"]).casefold() != "ok" or row["analytics_included"] == 0:
                continue
            key = (str(row["currency"]), str(row["direction"]))
            totals[key] = totals.get(key, Decimal(0)) + abs(Decimal(str(row["amount"])))
        transaction_totals = [
            {"currency": currency, "direction": direction, "amount": str(amount)}
            for (currency, direction), amount in sorted(totals.items())
        ]
        return {
            "transaction_totals": transaction_totals,
            "latest_balances": [dict(row) for row in balances],
            "latest_credit_snapshots": [dict(row) for row in credits],
        }

    def balance_rows_for_sync(self, sync_id: str) -> tuple[list[dict[str, Any]], bool] | None:
        """Read this run's balances and report account-data completeness separately."""
        with closing(self._connect()) as connection, connection:
            run = connection.execute(
                "SELECT status, accounts_complete FROM sync_runs WHERE id=?", (sync_id,)
            ).fetchone()
            if run is None:
                return None
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(balance_snapshots)")
            }
            own = "b.own_funds" if "own_funds" in columns else "NULL AS own_funds"
            currency = (
                "b.own_funds_currency" if "own_funds_currency" in columns
                else "NULL AS own_funds_currency"
            )
            rows = connection.execute(
                f"""SELECT b.account_id, a.institution_id, a.account_number_masked,
                b.available_balance, b.available_currency, b.money_amount, b.money_currency,
                {own}, {currency}, b.as_of
                FROM balance_snapshots b JOIN accounts a ON a.id=b.account_id
                WHERE b.sync_run_id=? ORDER BY b.account_id""", (sync_id,)
            ).fetchall()
            account_data_incomplete = run["accounts_complete"] != 1
            return [dict(row) for row in rows], account_data_incomplete

    def latest_balance_snapshots(
        self, *, institution_id: InstitutionId | None = None
    ) -> list[dict[str, Any]]:
        """Return current balances without reading transaction history."""
        query = """SELECT b.account_id, a.name, a.account_type, a.currency, a.institution_id,
            b.available_balance, b.available_currency, b.money_amount, b.money_currency, b.as_of
            FROM balance_snapshots b JOIN accounts a ON a.id=b.account_id
            WHERE b.id=(SELECT b2.id FROM balance_snapshots b2
                WHERE b2.account_id=b.account_id ORDER BY b2.as_of DESC, b2.id DESC LIMIT 1)"""
        params: tuple[str, ...] = ()
        if institution_id is not None:
            query += " AND a.institution_id = ?"
            params = (institution_id.value,)
        query += " ORDER BY a.name, b.account_id"
        with closing(self._connect()) as connection, connection:
            columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(balance_snapshots)")
            }
            own = "b.own_funds" if "own_funds" in columns else "NULL AS own_funds"
            currency = (
                "b.own_funds_currency" if "own_funds_currency" in columns
                else "NULL AS own_funds_currency"
            )
            query = query.replace(
                "SELECT b.account_id", f"SELECT {own}, {currency}, b.account_id", 1
            )
            rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def latest_credit_snapshots(
        self, *, institution_id: InstitutionId | None = None
    ) -> list[dict[str, Any]]:
        """Return current credit fields without scanning transactions or balances."""
        query = """SELECT c.account_id, a.name, a.account_type, a.institution_id, c.credit_debt,
            c.debt_currency, c.debt_amount, c.debt_amount_currency, c.debt_balance,
            c.debt_balance_currency, c.credit_limit, c.credit_limit_currency,
            c.current_minimal_payment, c.current_minimal_payment_currency,
            c.next_payment_amount, c.next_payment_currency, c.next_payment_date,
            c.grace_period_end_date, c.remaining_payments_count, c.past_due_debt,
            c.past_due_debt_currency, c.goal_amount, c.goal_amount_currency, c.as_of
            FROM credit_snapshots c JOIN accounts a ON a.id=c.account_id
            WHERE c.id=(SELECT c2.id FROM credit_snapshots c2
                WHERE c2.account_id=c.account_id ORDER BY c2.as_of DESC, c2.id DESC LIMIT 1)"""
        params: tuple[str, ...] = ()
        if institution_id is not None:
            query += " AND a.institution_id = ?"
            params = (institution_id.value,)
        query += " ORDER BY a.name, c.account_id"
        with closing(self._connect()) as connection, connection:
            rows = connection.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def latest_sync(self) -> dict[str, Any] | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT * FROM sync_runs ORDER BY completed_at DESC, id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None

    def latest_successful_sync(self) -> dict[str, Any] | None:
        with closing(self._connect()) as connection, connection:
            row = connection.execute(
                "SELECT * FROM sync_runs WHERE status = 'success' "
                "AND accounts_complete=1 AND operations_complete=1 "
                "ORDER BY completed_at DESC, id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None

    def latest_dataset_sync(self, dataset: str) -> dict[str, Any] | None:
        if dataset not in {"accounts", "operations"}:
            raise ValueError("unsupported dataset")
        received_column = f"{dataset}_received_at"
        with closing(self._connect()) as connection, connection:
            columns = {
                str(column["name"]) for column in connection.execute("PRAGMA table_info(sync_runs)")
            }
            if received_column in columns:
                row = connection.execute(
                    f"SELECT * FROM sync_runs WHERE {received_column} IS NOT NULL "
                    f"ORDER BY {received_column} DESC, id DESC LIMIT 1"
                ).fetchone()
            else:
                status_column = f"{dataset}_status"
                row = connection.execute(
                    f"SELECT * FROM sync_runs WHERE {status_column} IN ('success', 'partial') "
                    f"ORDER BY completed_at DESC, id DESC LIMIT 1"
                ).fetchone()
            return dict(row) if row is not None else None

    def count_transactions(self) -> int:
        with closing(self._connect()) as connection, connection:
            row = connection.execute("SELECT COUNT(*) FROM transactions").fetchone()
            return int(row[0])

    def historical_import(self, import_id: str) -> dict[str, Any] | None:
        """Return aggregate metadata for an already applied import, if present."""
        with closing(self._connect()) as connection, connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='historical_imports'"
            ).fetchone()
            if table is None:
                return None
            row = connection.execute(
                "SELECT * FROM historical_imports WHERE import_id = ?", (import_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def list_historical_import_assessments(self) -> list[dict[str, Any]]:
        """Return fixed assessment metadata for readers; never include source contents."""
        query = """SELECT import_id, source_kind, imported_at, technical_status,
            source_completeness_status, bank_reconciliation_status,
            economic_classification_status, balance_snapshot_status,
            balance_snapshot_count FROM historical_imports ORDER BY imported_at, import_id"""
        with closing(self._connect()) as connection, connection:
            return [dict(row) for row in connection.execute(query)]


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC).isoformat()

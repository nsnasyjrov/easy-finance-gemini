"""Read-only, snapshot-scoped adapter from the application SQLite schema."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from easy_finance.financial_domain.engine import Category, Direction, Fact, Rule, Status
from easy_finance.financial_domain.financial_memory import memory_at
from easy_finance.financial_domain.memory_store import (
    SqliteMemoryStore,
    classification_corrections,
    classification_rules,
    confirmed_income_sources,
    confirmed_transfer_pairs,
)
from easy_finance.financial_domain.orchestrator import FlowBatch, FlowQuery, FlowRow
from easy_finance.financial_domain.transfer_review import AccountRef, ConfirmedPair
from easy_finance.models import InstitutionId


@dataclass(frozen=True, slots=True)
class _MemorySnapshot:
    rules: tuple[Rule, ...]
    corrections: dict[str, tuple[Category, str]]
    income_sources: dict[str, str]
    pairs: tuple[ConfirmedPair, ...]
    available: bool


class FinancialSQLiteReader:
    """Build conservative flow batches from one read-only SQLite snapshot.

    Persisted rows are not proof of complete source history. The adapter always
    marks that assessment unknown and keeps malformed rows in the expected-ID
    inventory so the domain reports the omission.
    """

    def __init__(
        self,
        database: Path,
        *,
        institution_id: InstitutionId | None = None,
        memory_database: Path | None = None,
    ) -> None:
        self._database = database
        self._institution_id = institution_id
        self._memory_database = memory_database or database.with_name("financial-memory.sqlite3")

    def load_flows(self, queries: tuple[FlowQuery, ...]) -> tuple[FlowBatch, ...]:
        if not queries:
            return ()
        rows = self._read_snapshot()
        memory = self._read_memory()
        known_operation_ids = frozenset(str(row["id"]) for row in rows)
        owned_accounts = frozenset(
            AccountRef(str(row["institution_id"]), str(row["account_id"]))
            for row in rows
            if row["institution_id"] != "unknown"
        )
        unscopable_ids = tuple(
            str(row["id"])
            for row in rows
            if not isinstance(row.get("occurred_at"), datetime)
            and (
                self._institution_id is None
                or row["institution_id"] == self._institution_id.value
            )
        )
        batches = []
        for query in queries:
            start, end = _utc_bounds(query)
            scoped = []
            for row in rows:
                if (
                    self._institution_id is not None
                    and row["institution_id"] != self._institution_id.value
                ):
                    continue
                occurred_at = row.get("occurred_at")
                if isinstance(occurred_at, datetime) and start <= occurred_at < end:
                    scoped.append(row)
            expected_ids = tuple(
                sorted((*unscopable_ids, *(str(row["id"]) for row in scoped)))
            )
            flow_rows = []
            currencies = set()
            zone = ZoneInfo(query.timezone)
            for row in scoped:
                try:
                    flow_row = _flow_row(row, zone)
                except (InvalidOperation, TypeError, ValueError):
                    continue
                flow_rows.append(flow_row)
                currencies.add(flow_row.fact.currency)
            batches.append(
                FlowBatch(
                    query=query,
                    rows=tuple(flow_rows),
                    expected_ids=expected_ids,
                    currencies=frozenset(currencies),
                    source_complete=False,
                    receipt_ref="local-unverified-snapshot",
                    rules=memory.rules,
                    owned_accounts=owned_accounts,
                    corrections=memory.corrections,
                    income_sources=memory.income_sources,
                    confirmed_memory_pairs=memory.pairs,
                    memory_available=memory.available,
                    known_operation_ids=known_operation_ids,
                )
            )
        return tuple(batches)

    def _read_memory(self) -> _MemorySnapshot:
        if not self._memory_database.is_file():
            return _empty_memory()
        try:
            uri = f"{self._memory_database.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only = ON")
                store = SqliteMemoryStore(connection)
                entries = store.entries()
            now = datetime.now(UTC)
            memory_at(entries, now)
            return _MemorySnapshot(
                classification_rules(entries, now),
                classification_corrections(entries, now),
                confirmed_income_sources(entries, now),
                confirmed_transfer_pairs(entries, now),
                True,
            )
        except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
            return _empty_memory()

    def _read_snapshot(self) -> list[dict[str, object]]:
        uri = f"{self._database.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN")
            _require_schema(connection)
            rows = connection.execute(
                """SELECT t.id, t.account_id,
                    COALESCE(a.institution_id, 'unknown') AS institution_id,
                    t.occurred_at, t.amount, t.currency, t.direction, t.status,
                    t.description, t.category, t.operation_type,
                    t.account_amount, t.account_currency,
                    t.identity_uncertain, t.analytics_included,
                    (SELECT s.attributes_json FROM transaction_source_attributes s
                     WHERE s.transaction_id=t.id ORDER BY s.import_id DESC LIMIT 1)
                        AS source_attributes_json
                FROM transactions t LEFT JOIN accounts a ON a.id=t.account_id
                WHERE 1=1
                ORDER BY t.occurred_at, t.id""",
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["occurred_at"] = _parse_timestamp(row["occurred_at"])
                result.append(item)
            return result


def _require_schema(connection: sqlite3.Connection) -> None:
    transaction_columns = {
        str(row[1]) for row in connection.execute("PRAGMA table_info(transactions)")
    }
    account_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(accounts)")}
    required_transaction_columns = {
        "id",
        "account_id",
        "occurred_at",
        "amount",
        "currency",
        "direction",
        "status",
        "description",
        "account_amount",
        "account_currency",
        "category",
        "operation_type",
        "identity_uncertain",
        "analytics_included",
    }
    if (
        not required_transaction_columns <= transaction_columns
        or "institution_id" not in account_columns
    ):
        raise RuntimeError("financial reader requires the current migrated schema")
    attributes_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transaction_source_attributes'"
    ).fetchone()
    if attributes_table is None:
        raise RuntimeError("financial reader provenance table is unavailable")


def _flow_row(row: dict[str, object], zone: ZoneInfo) -> FlowRow:
    account_amount = row.get("account_amount")
    account_currency = row.get("account_currency")
    if account_amount is not None and account_currency is not None:
        raw_amount, raw_currency = account_amount, account_currency
    else:
        raw_amount, raw_currency = row.get("amount"), row.get("currency")
    # Direction is persisted independently. Some legacy/source rows store the
    # sign in amount as well, while cashflow semantics use a non-negative
    # magnitude plus the explicit direction.
    amount = abs(Decimal(str(raw_amount)))
    currency = str(raw_currency)
    direction_value = str(row.get("direction", ""))
    direction = (
        Direction(direction_value)
        if direction_value in {Direction.IN.value, Direction.OUT.value}
        else Direction.UNKNOWN
    )
    status_value = str(row.get("status", "")).casefold()
    status = {
        "ok": Status.BOOKED,
        # Historical importers persist this only for an explicitly recognized
        # source status; an absent or unrecognized source status stays unknown.
        "booked": Status.BOOKED,
        "failed": Status.FAILED,
        "pending": Status.PENDING,
    }.get(status_value, Status.UNKNOWN)
    identity_uncertain = _database_bool(row.get("identity_uncertain"), default=False)
    analytics_included = _optional_database_bool(row.get("analytics_included"))
    attributes = _source_attributes(row.get("source_attributes_json"))
    occurred_at = row["occurred_at"]
    if not isinstance(occurred_at, datetime):
        raise ValueError("invalid timestamp")
    fact = Fact(
        id=str(row["id"]),
        account_id=str(row["account_id"]),
        provider=str(row.get("institution_id") or "unknown"),
        occurred_at=occurred_at,
        amount=amount,
        currency=currency,
        direction=direction,
        status=status,
        description=str(row.get("description") or ""),
        persisted_category=(
            str(row["category"]) if isinstance(row.get("category"), str) else None
        ),
        user_category=(
            str(attributes["user_category"])
            if isinstance(attributes.get("user_category"), str)
            else None
        ),
        operation_type=(
            str(row["operation_type"])
            if isinstance(row.get("operation_type"), str)
            else None
        ),
        source_status=(
            str(attributes["source_status"])
            if isinstance(attributes.get("source_status"), str)
            else None
        ),
        bank_category=(
            str(attributes["default_category"])
            if isinstance(attributes.get("default_category"), str)
            else ""
        ),
        # Source timestamp precision is not persisted, so never use it to
        # automatically propose a transfer match.
        time_precise=False,
        identity_uncertain=identity_uncertain,
        analytics_included=analytics_included,
    )
    mcc = attributes.get("mcc")
    return FlowRow(
        fact=fact,
        reporting_date=occurred_at.astimezone(zone).date(),
        mcc=str(mcc) if isinstance(mcc, str) else None,
    )


def _source_attributes(raw: object) -> dict[str, object]:
    if not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _database_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if value in (0, 1):
        return bool(value)
    raise ValueError("invalid database boolean")


def _optional_database_bool(value: object) -> bool | None:
    return None if value is None else _database_bool(value, default=False)


def _parse_timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _utc_bounds(query: FlowQuery) -> tuple[datetime, datetime]:
    zone = ZoneInfo(query.timezone)
    start = datetime.combine(query.start, time.min, tzinfo=zone).astimezone(UTC)
    end = datetime.combine(query.end, time.min, tzinfo=zone).astimezone(UTC)
    return start, end


def _empty_memory() -> _MemorySnapshot:
    return _MemorySnapshot((), {}, {}, (), False)

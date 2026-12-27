"""Dry-run, account resolution and transactional historical statement import."""

import hashlib
import json
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from easy_finance.models import Transaction
from easy_finance.services.importer import (
    StatementBalanceSnapshot,
    StatementImportError,
    StatementOperation,
    StatementProvider,
    read_statement_balance_snapshots,
    read_statement_file,
)
from easy_finance.services.reconciliation import (
    ReconciliationPlan,
    ReconciliationState,
    _core_key,
    _source_key,
    plan_reconciliation,
)
from easy_finance.storage.repository import SQLiteRepository

IMPORTER_VERSION = "2"
_SUCCESS_STATUSES = {
    "ok",
    "success",
    "successful",
    "booked",
    "completed",
    "ок",
    "успешно",
    "проведен",
    "проведено",
}


class HistoricalImportError(ValueError):
    """Raised when safe historical import cannot proceed."""


@dataclass(frozen=True, slots=True)
class HistoricalImportReport:
    import_id: str
    source_kind: str
    counts: dict[str, int]
    successful_rows: int
    unsuccessful_rows: int
    analytics_included: int
    analytics_excluded: int
    analytics_unknown: int
    currency_count: int
    source_account_count: int
    period_start: datetime | None
    period_end: datetime | None
    can_apply: bool
    technical_status: str = "ready"
    source_completeness_status: str = "unknown"
    bank_reconciliation_status: str = "not_provided"
    economic_classification_status: str = "unclassified"
    balance_snapshot_status: str = "not_applicable"
    balance_snapshots_count: int = 0
    inserted_rows: int = 0
    matched_rows: int = 0
    enriched_rows: int = 0
    already_imported: bool = False
    backup_path: Path | None = None

    def safe_dict(self) -> dict[str, object]:
        return {
            "import_id": self.import_id,
            "source_kind": self.source_kind,
            "counts": self.counts,
            "successful_rows": self.successful_rows,
            "unsuccessful_rows": self.unsuccessful_rows,
            "analytics_included": self.analytics_included,
            "analytics_excluded": self.analytics_excluded,
            "analytics_unknown": self.analytics_unknown,
            "currency_count": self.currency_count,
            "source_account_count": self.source_account_count,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
            "can_apply": self.can_apply,
            "technical_status": self.technical_status,
            "source_completeness_status": self.source_completeness_status,
            "bank_reconciliation_status": self.bank_reconciliation_status,
            "economic_classification_status": self.economic_classification_status,
            "balance_snapshot_status": self.balance_snapshot_status,
            "balance_snapshots_count": self.balance_snapshots_count,
            "inserted_rows": self.inserted_rows,
            "matched_rows": self.matched_rows,
            "enriched_rows": self.enriched_rows,
            "already_imported": self.already_imported,
            "backup_created": self.backup_path is not None,
        }


@dataclass(frozen=True, slots=True)
class ConflictField:
    field: str
    source_value: str | None
    local_value: str | None

    def safe_dict(self) -> dict[str, str | None]:
        return {"field": self.field, "source": self.source_value, "local": self.local_value}


@dataclass(frozen=True, slots=True)
class HistoricalConflictDetail:
    source_row: int
    occurred_at: str
    account_name: str | None
    amount: str
    currency: str
    direction: str
    reason: str
    probable_cause: str
    recommendation: str
    candidates: tuple[dict[str, object], ...]

    def safe_dict(self) -> dict[str, object]:
        return {
            "source_row": self.source_row,
            "occurred_at": self.occurred_at,
            "account_name": self.account_name,
            "amount": self.amount,
            "currency": self.currency,
            "direction": self.direction,
            "reason": self.reason,
            "probable_cause": self.probable_cause,
            "recommendation": self.recommendation,
            "candidates": list(self.candidates),
        }


def _normalize(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _account_mapping_key(name: str | None, provider: StatementProvider) -> str:
    return f"{provider.value}:{_normalize(name)}"


def _card_suffix(value: str | None) -> str | None:
    if not value:
        return None
    digits = "".join(character for character in value if character.isdigit())
    return digits[-4:] if digits else None


def _resolve_accounts(
    operations: list[StatementOperation],
    accounts: list[dict[str, object]],
    *,
    explicit_mapping: Mapping[str, str] | None,
    fallback_account_id: str | None,
) -> dict[str, str]:
    mapping = {
        _normalize(name): account_id for name, account_id in (explicit_mapping or {}).items()
    }
    registered_ids = {
        str(account["id"])
        for account in accounts
        if isinstance(account.get("id"), str)
    }
    by_name: dict[str, list[dict[str, object]]] = {}
    for account in accounts:
        name = account.get("name")
        if isinstance(name, str):
            by_name.setdefault(_normalize(name), []).append(account)

    source_name_providers: dict[str, set[StatementProvider]] = defaultdict(set)
    for row in operations:
        if row.account_name:
            source_name_providers[_normalize(row.account_name)].add(row.source_provider)
    for source_name, providers in source_name_providers.items():
        if len(providers) > 1:
            mapping.pop(source_name, None)
    source_keys = {
        _account_mapping_key(row.account_name, row.source_provider)
        for row in operations
        if row.account_name
    }
    for key in source_keys:
        provider_value, name_key = key.split(":", maxsplit=1)
        provider = StatementProvider(provider_value)
        explicit_id = mapping.get(key)
        if explicit_id is None and len(source_name_providers[name_key]) == 1:
            explicit_id = mapping.get(name_key)
        if explicit_id is not None:
            if explicit_id not in registered_ids:
                mapping.pop(key, None)
                mapping.pop(name_key, None)
                continue
            mapping[key] = explicit_id
            continue
        source_rows = [
            row
            for row in operations
            if _account_mapping_key(row.account_name, row.source_provider) == key
        ]
        source_currencies = {
            (row.account_currency or row.transaction.currency).upper() for row in source_rows
        }
        source_identifiers = {
            suffix
            for row in source_rows
            for suffix in (_card_suffix(row.account_number_masked),)
            if suffix is not None
        }
        candidates = [
            account
            for account in by_name.get(name_key, [])
            if isinstance(account.get("id"), str)
            and provider is not StatementProvider.GENERIC
            and _normalize(str(account.get("institution_id", "unknown"))) == provider.value
            and str(account.get("currency", "")).upper() in source_currencies
            and (
                not source_identifiers
                or _card_suffix(str(account.get("account_number_masked") or "")) is None
                or _card_suffix(str(account.get("account_number_masked") or ""))
                in source_identifiers
            )
        ]
        if len(candidates) == 1:
            account_id = candidates[0]["id"]
            assert isinstance(account_id, str)
            mapping[key] = account_id

    if fallback_account_id in registered_ids:
        for row in operations:
            if row.account_name is None:
                mapping.setdefault(
                    _account_mapping_key(None, row.source_provider), fallback_account_id
                )
    return mapping


def _read_mapped_balance_snapshots(
    statement: Path,
    operations: list[StatementOperation],
    accounts: list[dict[str, object]],
    mapping: Mapping[str, str],
    *,
    timezone_name: str,
) -> tuple[list[StatementBalanceSnapshot], str]:
    if statement.suffix.casefold() != ".pdf" or not operations or any(
        operation.source_provider is not StatementProvider.SBER for operation in operations
    ):
        return [], "not_applicable"
    mapped_ids = {
        mapping[key]
        for operation in operations
        if (key := _account_mapping_key(operation.account_name, operation.source_provider))
        in mapping
    }
    if not mapped_ids:
        return [], "account_unresolved"
    try:
        parsed = read_statement_balance_snapshots(
            statement, account_id="unresolved", timezone_name=timezone_name
        )
    except StatementImportError:
        return [], "unavailable"

    accounts_by_id = {
        str(row.get("id")): row for row in accounts if isinstance(row.get("id"), str)
    }
    resolved: list[StatementBalanceSnapshot] = []
    for item in parsed:
        source_suffix = _card_suffix(item.source_account_number_masked)
        candidates = []
        for account_id in mapped_ids:
            account = accounts_by_id.get(account_id)
            if account is None:
                continue
            institution = str(account.get("institution_id") or "unknown")
            account_suffix = _card_suffix(str(account.get("account_number_masked") or ""))
            if (
                institution == StatementProvider.SBER.value
                and str(account.get("currency") or "").upper() == item.snapshot.currency.upper()
                and source_suffix is not None
                and account_suffix == source_suffix
            ):
                candidates.append(account_id)
        if len(candidates) != 1:
            return [], "account_unresolved"
        resolved.append(
            StatementBalanceSnapshot(
                snapshot=item.snapshot.model_copy(update={"account_id": candidates[0]}),
                source_provider=item.source_provider,
                source_account_number_masked=item.source_account_number_masked,
                source_origin=item.source_origin,
            )
        )
    return resolved, "available"


def _fingerprint(transaction: Transaction, attributes: Mapping[str, object]) -> str:
    payload = {
        "account_id": transaction.account_id,
        "bank_operation_id": transaction.bank_operation_id,
        "occurred_at": transaction.occurred_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "amount": str(Decimal(transaction.amount)),
        "currency": transaction.currency.upper(),
        "direction": transaction.direction.value,
        "status": transaction.status.casefold(),
        "description": _normalize(transaction.description),
    }
    encoded = json.dumps(
        {"transaction_identity": payload, "source_attributes": attributes},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _transaction_identity_fingerprint(transaction: Transaction, occurrence: int = 0) -> str:
    """Fingerprint transaction semantics independently of source row and provenance."""
    identity = {
        "account_id": transaction.account_id,
        "bank_operation_id": transaction.bank_operation_id,
        "occurred_at": transaction.occurred_at.astimezone(UTC).isoformat(timespec="microseconds"),
        "amount": str(Decimal(transaction.amount)),
        "currency": transaction.currency.upper(),
        "direction": transaction.direction.value,
        "status": transaction.status.casefold(),
        "description": _normalize(transaction.description),
    }
    payload: object = identity
    if occurrence:
        payload = {"transaction": identity, "occurrence": occurrence}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _load_plan(
    statement: Path,
    database: Path,
    *,
    timezone_name: str,
    account_mapping: Mapping[str, str] | None,
    fallback_account_id: str | None,
    preserve_uncertain_source_rows: frozenset[int] = frozenset(),
) -> tuple[
    list[StatementOperation],
    ReconciliationPlan,
    HistoricalImportReport,
    str,
    list[dict[str, object]],
    list[Transaction],
    list[dict[str, object]],
    list[StatementBalanceSnapshot],
]:
    operations = read_statement_file(statement, timezone_name=timezone_name)
    if database.exists():
        repository = SQLiteRepository(database, read_only=True)
        accounts, local_transactions, state_fingerprint, persisted_transactions = (
            repository.reconciliation_snapshot()
        )
    else:
        accounts = []
        local_transactions = []
        persisted_transactions = []
        state_fingerprint = SQLiteRepository.empty_reconciliation_fingerprint()
    mapping = _resolve_accounts(
        operations,
        accounts,
        explicit_mapping=account_mapping,
        fallback_account_id=fallback_account_id,
    )
    balance_snapshots, balance_snapshot_status = _read_mapped_balance_snapshots(
        statement,
        operations,
        accounts,
        mapping,
        timezone_name=timezone_name,
    )
    plan = plan_reconciliation(
        operations,
        local_transactions,
        mapping,
        preserve_uncertain_source_rows=preserve_uncertain_source_rows,
    )
    selected_uncertain_rows = {
        row.source_row for row in plan.rows if row.identity_uncertain
    }
    if preserve_uncertain_source_rows and selected_uncertain_rows != set(
        preserve_uncertain_source_rows
    ):
        raise HistoricalImportError(
            "uncertain duplicate resolution does not match one complete eligible source group"
        )
    import_id = hashlib.sha256(statement.read_bytes()).hexdigest()
    counts = plan.counts
    counts["identity_uncertain"] = len(selected_uncertain_rows)
    counts["balance_snapshots"] = len(balance_snapshots)
    counts["total"] = len(operations)
    statuses = [row.transaction.status.casefold() for row in operations]
    successful = sum(status in _SUCCESS_STATUSES for status in statuses)
    analytics = [row.analytics_included for row in operations]
    dates = [row.transaction.occurred_at for row in operations]
    if dates:
        start, end = min(dates), max(dates)
        mapped_account_ids = set(mapping.values())
        candidate_local_ids: set[str] = set()
        local_ids_by_core: dict[tuple[object, ...], set[str]] = defaultdict(set)
        for transaction in local_transactions:
            local_ids_by_core[_core_key(transaction, transaction.account_id)].add(transaction.id)
        for operation in operations:
            account_id = mapping.get(
                _account_mapping_key(operation.account_name, operation.source_provider)
            )
            if account_id is None:
                continue
            mapped = operation.transaction.model_copy(update={"account_id": account_id})
            candidate_local_ids.update(local_ids_by_core.get(_core_key(mapped, account_id), set()))
        local_period = [
            transaction
            for transaction in local_transactions
            if transaction.account_id in mapped_account_ids
            and start <= transaction.occurred_at <= end
        ]
        counts["local_total"] = len(local_period)
        counts["local_only"] = sum(
            transaction.id not in candidate_local_ids for transaction in local_period
        )
    else:
        counts["local_total"] = 0
        counts["local_only"] = 0
    report = HistoricalImportReport(
        import_id=import_id,
        source_kind=statement.suffix.casefold().lstrip("."),
        counts=counts,
        successful_rows=successful,
        unsuccessful_rows=len(operations) - successful,
        analytics_included=sum(value is True for value in analytics),
        analytics_excluded=sum(value is False for value in analytics),
        analytics_unknown=sum(value is None for value in analytics),
        currency_count=len({row.transaction.currency for row in operations}),
        source_account_count=len(
            {_normalize(row.account_name) for row in operations if row.account_name}
        ),
        period_start=min(dates) if dates else None,
        period_end=max(dates) if dates else None,
        can_apply=plan.can_apply,
        technical_status="ready" if plan.can_apply else "blocked",
        balance_snapshot_status=balance_snapshot_status,
        balance_snapshots_count=len(balance_snapshots),
    )
    return (
        operations,
        plan,
        report,
        state_fingerprint,
        accounts,
        local_transactions,
        persisted_transactions,
        balance_snapshots,
    )


def _report_for_existing_import(
    statement: Path, previous: Mapping[str, object]
) -> HistoricalImportReport:
    def count(name: str, default: int = 0) -> int:
        value = previous.get(name, default)
        if not isinstance(value, int):
            raise ValueError(f"invalid stored import count: {name}")
        return value

    operations = read_statement_file(statement)
    counts = {
        "total": count("rows_total"),
        "new": count("rows_new"),
        "matched": count("rows_matched"),
        "ambiguous": count("rows_ambiguous"),
        "conflict": count("rows_conflict"),
        "identity_uncertain": count("identity_uncertain_count"),
        "balance_snapshots": count("balance_snapshot_count"),
    }
    statuses = [row.transaction.status.casefold() for row in operations]
    dates = [row.transaction.occurred_at for row in operations]
    analytics = [row.analytics_included for row in operations]
    return HistoricalImportReport(
        import_id=str(previous["import_id"]),
        source_kind=str(previous["source_kind"]),
        counts=counts,
        successful_rows=sum(status in _SUCCESS_STATUSES for status in statuses),
        unsuccessful_rows=sum(status not in _SUCCESS_STATUSES for status in statuses),
        analytics_included=sum(value is True for value in analytics),
        analytics_excluded=sum(value is False for value in analytics),
        analytics_unknown=sum(value is None for value in analytics),
        currency_count=len({row.transaction.currency for row in operations}),
        source_account_count=len(
            {_normalize(row.account_name) for row in operations if row.account_name}
        ),
        period_start=min(dates) if dates else None,
        period_end=max(dates) if dates else None,
        can_apply=True,
        technical_status=str(previous.get("technical_status", "applied")),
        source_completeness_status=str(previous.get("source_completeness_status", "unknown")),
        bank_reconciliation_status=str(previous.get("bank_reconciliation_status", "not_provided")),
        economic_classification_status=str(
            previous.get("economic_classification_status", "unclassified")
        ),
        balance_snapshot_status=str(previous.get("balance_snapshot_status", "not_applicable")),
        balance_snapshots_count=count("balance_snapshot_count"),
        inserted_rows=count("rows_new"),
        matched_rows=count("rows_matched"),
        already_imported=True,
    )


def preview_statement_import(
    statement: Path,
    database: Path,
    *,
    timezone_name: str = "Europe/Moscow",
    account_mapping: Mapping[str, str] | None = None,
    fallback_account_id: str | None = "tbank-default",
    preserve_uncertain_source_rows: frozenset[int] = frozenset(),
) -> HistoricalImportReport:
    """Build a read-only import and reconciliation report."""
    try:
        return _load_plan(
            statement,
            database,
            timezone_name=timezone_name,
            account_mapping=account_mapping,
            fallback_account_id=fallback_account_id,
            preserve_uncertain_source_rows=preserve_uncertain_source_rows,
        )[2]
    except (OSError, ValueError) as error:
        if isinstance(error, HistoricalImportError):
            raise
        raise HistoricalImportError(str(error)) from None


def diagnose_statement_conflicts(
    statement: Path,
    database: Path,
    *,
    timezone_name: str = "Europe/Moscow",
    account_mapping: Mapping[str, str] | None = None,
    fallback_account_id: str | None = "tbank-default",
) -> list[HistoricalConflictDetail]:
    """Return local-only, row-level conflict details without changing either file."""
    try:
        operations, plan, _, _, accounts, local_transactions, local_rows, _ = _load_plan(
            statement,
            database,
            timezone_name=timezone_name,
            account_mapping=account_mapping,
            fallback_account_id=fallback_account_id,
        )
        mapping = _resolve_accounts(
            operations,
            accounts,
            explicit_mapping=account_mapping,
            fallback_account_id=fallback_account_id,
        )
    except (OSError, ValueError) as error:
        if isinstance(error, HistoricalImportError):
            raise
        raise HistoricalImportError(str(error)) from None

    persisted_by_id = {str(item["id"]): item for item in local_rows}
    account_names = {
        str(account["id"]): str(account["name"])
        for account in accounts
        if isinstance(account.get("id"), str) and isinstance(account.get("name"), str)
    }
    result: list[HistoricalConflictDetail] = []
    for row in plan.rows:
        if row.state not in {ReconciliationState.CONFLICT, ReconciliationState.AMBIGUOUS}:
            continue
        operation = row.operation
        mapped_id = mapping.get(
            _account_mapping_key(operation.account_name, operation.source_provider)
        )
        mapped = (
            operation.transaction.model_copy(update={"account_id": mapped_id})
            if mapped_id is not None
            else None
        )
        candidates = [
            local
            for local in local_transactions
            if mapped is not None
            and _core_key(local, str(mapped_id)) == _core_key(mapped, str(mapped_id))
        ]
        candidate_details: list[dict[str, object]] = []
        for candidate in candidates:
            persisted = persisted_by_id.get(candidate.id, {})
            source_fields: dict[str, str | None] = {
                "description": operation.transaction.description,
                "status": operation.source_status,
                "account_amount": (
                    str(operation.account_amount) if operation.account_amount is not None else None
                ),
                "account_currency": operation.account_currency,
                "bank_category": operation.default_category,
                "user_category": operation.user_category,
            }
            local_fields: dict[str, str | None] = {
                "description": candidate.description,
                "status": candidate.status,
                "account_amount": (
                    str(persisted.get("account_amount"))
                    if persisted.get("account_amount") is not None
                    else None
                ),
                "account_currency": (
                    str(persisted.get("account_currency"))
                    if persisted.get("account_currency") is not None
                    else None
                ),
                "bank_category": candidate.category.name if candidate.category else None,
                "user_category": candidate.category.name if candidate.category else None,
            }
            fields = [
                ConflictField(name, source_fields[name], local_fields[name]).safe_dict()
                for name in source_fields
                if source_fields[name] != local_fields[name]
            ]
            candidate_details.append(
                {
                    "account_name": account_names.get(candidate.account_id, candidate.account_id),
                    "transaction_id": candidate.id,
                    "occurred_at": candidate.occurred_at.isoformat(),
                    "amount": str(candidate.amount),
                    "currency": candidate.currency,
                    "direction": candidate.direction.value,
                    "fields": fields,
                }
            )

        if row.reason == "account_unmapped":
            cause = "Счёт выгрузки не сопоставлен локальному счёту."
            recommendation = (
                "Проверить организацию, валюту и последние цифры карты, затем задать "
                "явное сопоставление через --account-map."
            )
        elif len(candidates) > 1:
            cause = "Основные признаки соответствуют нескольким локальным операциям."
            recommendation = "Сверить каждого кандидата по первичной выписке банка."
        elif candidates:
            cause = (
                "Основные признаки совпали, но дополнительные поля расходятся; "
                "это может быть изменённая запись или другая однотипная операция."
            )
            recommendation = (
                "Сверить дату, счёт, сумму, описание, статус, сумму в валюте счёта и категории "
                "с официальной выпиской; не применять импорт до ручного решения."
            )
        else:
            cause = "Надёжный локальный кандидат не найден."
            recommendation = "Проверить account-map и исходную операцию в приложении банка."
        result.append(
            HistoricalConflictDetail(
                source_row=operation.source_row,
                occurred_at=operation.transaction.occurred_at.isoformat(),
                account_name=operation.account_name,
                amount=str(operation.transaction.amount),
                currency=operation.transaction.currency,
                direction=operation.transaction.direction.value,
                reason=row.reason,
                probable_cause=cause,
                recommendation=recommendation,
                candidates=tuple(candidate_details),
            )
        )
    return result


def apply_statement_import(
    statement: Path,
    database: Path,
    *,
    timezone_name: str = "Europe/Moscow",
    account_mapping: Mapping[str, str] | None = None,
    fallback_account_id: str | None = "tbank-default",
    preserve_uncertain_source_rows: frozenset[int] = frozenset(),
) -> HistoricalImportReport:
    """Back up and atomically apply a conflict-free historical import."""
    try:
        if database.exists():
            import_id = hashlib.sha256(statement.read_bytes()).hexdigest()
            previous = SQLiteRepository(database, read_only=True).historical_import(import_id)
            if previous is not None:
                return _report_for_existing_import(statement, previous)
        operations, plan, report, state_fingerprint, accounts, _, _, balance_snapshots = (
            _load_plan(
                statement,
                database,
                timezone_name=timezone_name,
                account_mapping=account_mapping,
                fallback_account_id=fallback_account_id,
                preserve_uncertain_source_rows=preserve_uncertain_source_rows,
            )
        )
    except (OSError, ValueError) as error:
        if isinstance(error, HistoricalImportError):
            raise
        raise HistoricalImportError(str(error)) from None
    if not plan.can_apply:
        raise HistoricalImportError("unresolved account or transaction matches block import")

    now = datetime.now(UTC)
    backup_path: Path | None = None
    if database.exists():
        backup_dir = database.parent / "backups"
        backup_path = backup_dir / (
            f"finance-{now.strftime('%Y%m%dT%H%M%S%fZ')}-{report.import_id[:12]}.sqlite3"
        )
        SQLiteRepository.create_consistent_backup(database, backup_path)
        repository = SQLiteRepository(database)
    else:
        repository = SQLiteRepository(database)
        backup_dir = database.parent / "backups"
        backup_path = backup_dir / (
            f"finance-{now.strftime('%Y%m%dT%H%M%S%fZ')}-{report.import_id[:12]}.sqlite3"
        )
        SQLiteRepository.create_consistent_backup(database, backup_path)

    rows: list[dict[str, object]] = []
    mapping = _resolve_accounts(
        operations,
        accounts,
        explicit_mapping=account_mapping,
        fallback_account_id=fallback_account_id,
    )
    occurrences: dict[int, int] = {}
    rows_by_source_key: dict[tuple[object, ...], list[StatementOperation]] = defaultdict(list)
    uncertain_rows = {row.source_row for row in plan.rows if row.identity_uncertain}
    for operation in operations:
        account_id = mapping.get(
            _account_mapping_key(operation.account_name, operation.source_provider)
        )
        if account_id is not None:
            rows_by_source_key[_source_key(operation, account_id)].append(operation)
    for group in rows_by_source_key.values():
        if all(operation.source_row in uncertain_rows for operation in group):
            ordered_group = sorted(
                group,
                key=lambda operation: (
                    operation.posting_date.isoformat() if operation.posting_date else "",
                    operation.source_row,
                ),
            )
        else:
            ordered_group = sorted(group, key=lambda operation: operation.source_row)
        for occurrence, operation in enumerate(ordered_group):
            occurrences[operation.source_row] = occurrence
    for row in plan.rows:
        if row.transaction is None:
            raise HistoricalImportError("reconciliation plan is incomplete")
        attributes = row.operation.safe_attributes()
        if row.identity_uncertain:
            attributes["identity_uncertain"] = True
            attributes["identity_resolution"] = "preserve_as_separate_uncertain"
        rows.append(
            {
                "state": "new" if row.state is ReconciliationState.NEW else "matched",
                "local_transaction_id": row.local_transaction_id,
                "transaction": row.transaction,
                "attributes": attributes,
                "source_fingerprint": _fingerprint(row.transaction, attributes),
                "identity_fingerprint": _transaction_identity_fingerprint(
                    row.transaction, occurrences.get(row.source_row, 0)
                ),
                "identity_ordinal": occurrences.get(row.source_row, 0),
            }
        )

    snapshot_rows = [
        {
            "id": "hbal_" + hashlib.sha256(
                f"{report.import_id}|{snapshot.snapshot.account_id}|{snapshot.source_origin}".encode()
            ).hexdigest()[:40],
            "account_id": snapshot.snapshot.account_id,
            "amount": str(snapshot.snapshot.amount),
            "currency": snapshot.snapshot.currency,
            "as_of": snapshot.snapshot.as_of.astimezone(UTC).isoformat(),
            "source_provider": snapshot.source_provider.value,
            "source_origin": snapshot.source_origin,
        }
        for snapshot in balance_snapshots
    ]
    try:
        result = repository.apply_historical_import(
            import_id=report.import_id,
            source_kind=report.source_kind,
            imported_at=now,
            rows=rows,
            counts=report.counts,
            importer_version=IMPORTER_VERSION,
            expected_state_fingerprint=state_fingerprint,
            balance_snapshots=snapshot_rows,
            balance_snapshot_status=report.balance_snapshot_status,
        )
    except sqlite3.IntegrityError as error:
        if str(error) == "database changed since reconciliation preview":
            raise HistoricalImportError(
                "database changed since reconciliation preview; rebuild dry-run"
            ) from None
        raise HistoricalImportError("database import transaction failed") from error
    except Exception as error:
        raise HistoricalImportError("database import transaction failed") from error
    return replace(
        report,
        inserted_rows=int(result["inserted"]),
        matched_rows=int(result["matched"]),
        enriched_rows=int(result["enriched"]),
        already_imported=bool(result["already_imported"]),
        technical_status="applied",
        source_completeness_status=str(result["source_completeness_status"]),
        bank_reconciliation_status=str(result["bank_reconciliation_status"]),
        economic_classification_status=str(result["economic_classification_status"]),
        balance_snapshot_status=str(result["balance_snapshot_status"]),
        balance_snapshots_count=int(result["balance_snapshots"]),
        backup_path=None if result["already_imported"] else backup_path,
    )

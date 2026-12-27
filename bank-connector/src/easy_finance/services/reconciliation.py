"""Deterministic, conservative matching for bank statement rows."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from enum import StrEnum

from easy_finance.models import Transaction
from easy_finance.services.importer import StatementOperation


class ReconciliationState(StrEnum):
    NEW = "new"
    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class ReconciliationRow:
    source_row: int
    state: ReconciliationState
    reason: str
    local_transaction_id: str | None
    transaction: Transaction | None
    operation: StatementOperation
    identity_uncertain: bool = False


@dataclass(frozen=True, slots=True)
class ReconciliationPlan:
    rows: tuple[ReconciliationRow, ...]

    @property
    def counts(self) -> dict[str, int]:
        return {state.value: sum(row.state is state for row in self.rows)
                for state in ReconciliationState}

    @property
    def can_apply(self) -> bool:
        return all(
            row.state in {ReconciliationState.NEW, ReconciliationState.MATCHED}
            for row in self.rows
        )


def _normalize_text(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _core_key(transaction: Transaction, account_id: str) -> tuple[object, ...]:
    return (
        account_id,
        transaction.occurred_at.astimezone(UTC).isoformat(timespec="microseconds"),
        abs(transaction.amount),
        transaction.currency.upper(),
        transaction.direction.value,
    )


def _source_key(operation: StatementOperation, account_id: str) -> tuple[object, ...]:
    return (
        *_core_key(operation.transaction, account_id),
        _normalize_text(operation.transaction.description),
        operation.transaction.bank_operation_id,
    )


def _semantic_attributes(operation: StatementOperation) -> tuple[tuple[str, str], ...]:
    attributes = operation.safe_attributes()
    return tuple(
        sorted(
            (key, repr(value))
            for key, value in attributes.items()
            if key not in {"source_row", "source_origin"}
        )
    )


def plan_reconciliation(
    operations: list[StatementOperation],
    local_transactions: list[Transaction],
    account_mapping: Mapping[str, str],
    *,
    preserve_uncertain_source_rows: frozenset[int] = frozenset(),
) -> ReconciliationPlan:
    """Plan statement-to-local matches; never matches by date and amount alone."""
    normalized_mapping = {_normalize_text(key): value for key, value in account_mapping.items()}
    local_by_core: dict[tuple[object, ...], list[Transaction]] = defaultdict(list)
    for transaction in local_transactions:
        local_by_core[_core_key(transaction, transaction.account_id)].append(transaction)

    resolved: list[tuple[StatementOperation, str | None]] = []
    source_groups: dict[tuple[object, ...], list[StatementOperation]] = defaultdict(list)
    for operation in operations:
        account_name = _normalize_text(operation.account_name)
        account_id = normalized_mapping.get(
            f"{operation.source_provider.value}:{account_name}"
        ) or normalized_mapping.get(account_name)
        resolved.append((operation, account_id))
        if account_id is not None:
            source_groups[_source_key(operation, account_id)].append(operation)

    result: list[ReconciliationRow] = []
    duplicate_group_rows: dict[int, tuple[bool, Transaction | None, bool]] = {}
    for (operation, account_id) in resolved:
        if account_id is None:
            continue
        group = source_groups[_source_key(operation, account_id)]
        if len(group) < 2:
            continue
        attributes = [_semantic_attributes(item) for item in group]
        row_ids = {item.source_row for item in group}
        exact_repeats = len(set(attributes)) == 1
        posting_date_only = (
            preserve_uncertain_source_rows == row_ids
            and all(item.transaction.bank_operation_id is None for item in group)
            and all(item.posting_date is not None for item in group)
            and len({item.posting_date for item in group}) == len(group)
            and len({tuple((key, value) for key, value in attrs if key != "posting_date")
                     for attrs in attributes}) == 1
        )
        if (
            operation.transaction.bank_operation_id is not None
            or not exact_repeats and not posting_date_only
        ):
            for item in group:
                duplicate_group_rows[item.source_row] = (False, None, False)
            continue
        mapped = operation.transaction.model_copy(update={"account_id": account_id})
        description = _normalize_text(mapped.description)
        candidates = [
            candidate
            for candidate in local_by_core.get(_core_key(mapped, account_id), [])
            if _normalize_text(candidate.description) == description
            and (
                candidate.bank_operation_id is None
                or mapped.bank_operation_id is None
                or candidate.bank_operation_id == mapped.bank_operation_id
            )
        ]
        if len(candidates) > len(group):
            for item in group:
                duplicate_group_rows[item.source_row] = (False, None, False)
            continue
        if posting_date_only and candidates:
            for item in group:
                duplicate_group_rows[item.source_row] = (False, None, False)
            continue
        ordered_group = sorted(
            group,
            key=lambda item: (
                item.posting_date.isoformat() if posting_date_only and item.posting_date else "",
                item.source_row,
            ),
        )
        ordered_candidates = sorted(candidates, key=lambda item: item.id)
        for index, item in enumerate(ordered_group):
            duplicate_group_rows[item.source_row] = (
                True,
                ordered_candidates[index] if index < len(ordered_candidates) else None,
                posting_date_only,
            )

    for operation, account_id in resolved:
        if account_id is None:
            result.append(ReconciliationRow(
                operation.source_row, ReconciliationState.CONFLICT, "account_unmapped",
                None, None, operation,
            ))
            continue
        mapped = operation.transaction.model_copy(update={"account_id": account_id})
        source_key = _source_key(operation, account_id)
        if source_key in source_groups and len(source_groups[source_key]) > 1:
            group_rows = duplicate_group_rows.get(operation.source_row)
            if group_rows is None or not group_rows[0]:
                result.append(ReconciliationRow(
                    operation.source_row, ReconciliationState.AMBIGUOUS,
                    "duplicate_source_identity", None, mapped, operation,
                ))
                continue
            _, assigned_candidate, identity_uncertain = group_rows
            if assigned_candidate is not None:
                result.append(ReconciliationRow(
                    operation.source_row, ReconciliationState.MATCHED,
                    "status_changed"
                    if assigned_candidate.status.casefold() != mapped.status.casefold()
                    else "duplicate_identity_multiset_match",
                    assigned_candidate.id, mapped, operation,
                ))
            else:
                result.append(ReconciliationRow(
                    operation.source_row, ReconciliationState.NEW,
                    "repeated_source_operation_uncertain" if identity_uncertain
                    else "repeated_source_operation",
                    None, mapped, operation, identity_uncertain,
                ))
            continue

        candidates = local_by_core.get(_core_key(mapped, account_id), [])
        description = _normalize_text(mapped.description)
        exact = [
            candidate for candidate in candidates
            if _normalize_text(candidate.description) == description
            and (
                candidate.bank_operation_id is None
                or mapped.bank_operation_id is None
                or candidate.bank_operation_id == mapped.bank_operation_id
            )
        ]
        if len(exact) == 1 and (description or mapped.bank_operation_id):
            candidate = exact[0]
            result.append(ReconciliationRow(
                operation.source_row, ReconciliationState.MATCHED,
                "status_changed" if candidate.status.casefold() != mapped.status.casefold()
                else "unique_normalized_match",
                candidate.id, mapped, operation,
            ))
        elif len(exact) > 1:
            result.append(ReconciliationRow(
                operation.source_row, ReconciliationState.AMBIGUOUS, "multiple_local_matches",
                None, mapped, operation,
            ))
        elif candidates:
            result.append(ReconciliationRow(
                operation.source_row, ReconciliationState.CONFLICT,
                "insufficient_identity_evidence" if not description else "identity_conflict",
                None, mapped, operation,
            ))
        else:
            result.append(ReconciliationRow(
                operation.source_row, ReconciliationState.NEW, "no_local_match",
                None, mapped, operation,
            ))
    matched_ids: Counter[str] = Counter(
        row.local_transaction_id
        for row in result
        if row.state is ReconciliationState.MATCHED and row.local_transaction_id is not None
    )
    result = [
        ReconciliationRow(
            row.source_row,
            ReconciliationState.AMBIGUOUS,
            "multiple_source_rows_match_same_local",
            None,
            row.transaction,
            row.operation,
        )
        if row.state is ReconciliationState.MATCHED
        and row.local_transaction_id is not None
        and matched_ids[row.local_transaction_id] > 1
        else row
        for row in result
    ]
    return ReconciliationPlan(tuple(result))

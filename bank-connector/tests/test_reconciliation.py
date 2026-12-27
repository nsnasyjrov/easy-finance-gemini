from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from easy_finance.models import Direction, Transaction
from easy_finance.services.importer import StatementOperation
from easy_finance.services.reconciliation import (
    ReconciliationState,
    plan_reconciliation,
)


def _row(*, description: str = "Merchant purchase", row: int = 2) -> StatementOperation:
    return StatementOperation(
        transaction=Transaction(
            account_id="acct-1",
            occurred_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            amount=Decimal("-25.00"),
            currency="RUB",
            direction=Direction.OUT,
            description=description,
            status="OK",
        ),
        account_name="acct",
        source_row=row,
    )


def _local(*, description: str = "Merchant purchase", tx_id: str = "existing-1") -> Transaction:
    return Transaction(
        id=tx_id,
        account_id="acct-1",
        occurred_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
        amount=Decimal("-25.00"),
        currency="RUB",
        direction=Direction.OUT,
        description=description,
        status="booked",
    )


def test_reconciliation_preserves_local_id_on_exact_match() -> None:
    plan = plan_reconciliation([_row()], [_local()], {"acct": "acct-1"})

    assert plan.rows[0].state is ReconciliationState.MATCHED
    assert plan.rows[0].local_transaction_id == "existing-1"


def test_reconciliation_normalizes_description_before_unique_match() -> None:
    plan = plan_reconciliation(
        [_row(description="  MERCHANT   purchase ")], [_local()], {"acct": "acct-1"}
    )

    assert plan.rows[0].state is ReconciliationState.MATCHED


def test_reconciliation_matches_signed_export_amount_to_directional_live_amount() -> None:
    local = _local().model_copy(update={"amount": Decimal("25.00")})

    plan = plan_reconciliation([_row()], [local], {"acct": "acct-1"})

    assert plan.rows[0].state is ReconciliationState.MATCHED


def test_reconciliation_does_not_match_conflicting_bank_operation_ids() -> None:
    source = replace(
        _row(),
        transaction=_row().transaction.model_copy(update={"bank_operation_id": "source-id"}),
    )
    local = _local().model_copy(update={"bank_operation_id": "different-id"})

    plan = plan_reconciliation([source], [local], {"acct": "acct-1"})

    assert plan.rows[0].state is ReconciliationState.CONFLICT
    assert plan.rows[0].reason == "identity_conflict"


def test_reconciliation_does_not_merge_date_and_amount_only() -> None:
    plan = plan_reconciliation(
        [_row(description="Different merchant")], [_local()], {"acct": "acct-1"}
    )

    assert plan.rows[0].state is ReconciliationState.CONFLICT
    assert plan.rows[0].local_transaction_id is None


def test_reconciliation_marks_duplicate_candidates_ambiguous() -> None:
    plan = plan_reconciliation([_row()], [_local(), _local(tx_id="existing-2")], {"acct": "acct-1"})

    assert plan.rows[0].state is ReconciliationState.AMBIGUOUS


def test_reconciliation_requires_explicit_account_mapping() -> None:
    plan = plan_reconciliation([_row()], [], {})

    assert plan.rows[0].state is ReconciliationState.CONFLICT
    assert plan.rows[0].reason == "account_unmapped"


def test_reconciliation_preserves_identical_repeated_source_rows() -> None:
    plan = plan_reconciliation([_row(row=2), _row(row=3)], [], {"acct": "acct-1"})

    assert all(row.state is ReconciliationState.NEW for row in plan.rows)
    assert all(row.reason == "repeated_source_operation" for row in plan.rows)


def test_repeated_bank_operation_id_remains_ambiguous() -> None:
    operation = _row().transaction.model_copy(update={"bank_operation_id": "bank-id"})
    plan = plan_reconciliation(
        [
            replace(_row(row=2), transaction=operation),
            replace(_row(row=3), transaction=operation),
        ],
        [],
        {"acct": "acct-1"},
    )

    assert all(row.state is ReconciliationState.AMBIGUOUS for row in plan.rows)


def test_reconciliation_rejects_rows_that_would_reuse_one_local_id() -> None:
    first = replace(
        _row(row=2),
        user_category="Food",
        transaction=_row().transaction.model_copy(update={"bank_operation_id": "bank-1"}),
    )
    second = replace(
        _row(row=3),
        user_category="Travel",
        transaction=_row().transaction.model_copy(update={"bank_operation_id": "bank-2"}),
    )

    plan = plan_reconciliation([first, second], [_local()], {"acct": "acct-1"})

    assert all(row.state is ReconciliationState.AMBIGUOUS for row in plan.rows)
    assert all(row.reason == "multiple_source_rows_match_same_local" for row in plan.rows)


def test_reconciliation_rejects_new_rows_with_same_core_and_description() -> None:
    first = replace(_row(row=2), user_category="Food")
    second = replace(_row(row=3), user_category="Travel")

    plan = plan_reconciliation([first, second], [], {"acct": "acct-1"})

    assert all(row.state is ReconciliationState.AMBIGUOUS for row in plan.rows)
    assert all(row.reason == "duplicate_source_identity" for row in plan.rows)


def test_posting_date_only_difference_can_be_preserved_with_uncertainty() -> None:
    first = replace(_row(row=729), posting_date=datetime(2026, 12, 2, tzinfo=UTC))
    second = replace(_row(row=731), posting_date=datetime(2026, 12, 3, tzinfo=UTC))

    blocked = plan_reconciliation([first, second], [], {"acct": "acct-1"})
    resolved = plan_reconciliation(
        [first, second], [], {"acct": "acct-1"},
        preserve_uncertain_source_rows=frozenset({729, 731}),
    )

    assert all(row.state is ReconciliationState.AMBIGUOUS for row in blocked.rows)
    assert all(row.state is ReconciliationState.NEW for row in resolved.rows)
    assert all(row.identity_uncertain for row in resolved.rows)
    assert all(row.reason == "repeated_source_operation_uncertain" for row in resolved.rows)


def test_posting_date_resolution_requires_entire_group_and_no_local_candidates() -> None:
    first = replace(_row(row=729), posting_date=datetime(2026, 12, 2, tzinfo=UTC))
    second = replace(_row(row=731), posting_date=datetime(2026, 12, 3, tzinfo=UTC))

    partial = plan_reconciliation(
        [first, second], [], {"acct": "acct-1"},
        preserve_uncertain_source_rows=frozenset({729}),
    )
    with_local = plan_reconciliation(
        [first, second], [_local()], {"acct": "acct-1"},
        preserve_uncertain_source_rows=frozenset({729, 731}),
    )

    assert all(row.state is ReconciliationState.AMBIGUOUS for row in partial.rows)
    assert all(row.state is ReconciliationState.AMBIGUOUS for row in with_local.rows)

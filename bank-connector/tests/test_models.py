from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from easy_finance.models import (
    BalanceSnapshot,
    BankAccount,
    Direction,
    SessionStatus,
    Transaction,
    TransactionCategory,
)


def test_transaction_keeps_exact_decimal_money_and_typed_fields() -> None:
    transaction = Transaction(
        account_id="acct-1",
        occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
        amount="-120.05",
        currency="RUB",
        direction=Direction.OUT,
        description="Groceries",
        category=TransactionCategory(name="Food"),
        imported_at=datetime(2026, 11, 2, tzinfo=UTC),
    )

    assert transaction.amount == Decimal("-120.05")
    assert transaction.direction is Direction.OUT
    assert transaction.is_internal_transfer is False


def test_money_rejects_float_values() -> None:
    with pytest.raises(ValidationError):
        BalanceSnapshot(account_id="acct-1", amount=12.34, currency="RUB")


def test_account_masks_display_identifier() -> None:
    account = BankAccount(
        id="acct-1",
        connection_id="conn-1",
        name="Current",
        account_type="debit",
        currency="RUB",
        bank_account_number="00000000000000000001",
    )

    assert account.masked_account_number == "••••0001"


def test_account_mask_field_never_retains_full_number() -> None:
    account = BankAccount(
        id="acct-2",
        connection_id="conn-1",
        name="Current",
        account_type="debit",
        currency="RUB",
        account_number_masked="00000000000000000001",
    )

    assert account.masked_account_number == "••••0001"


def test_session_status_unknown_is_distinct_from_missing() -> None:
    assert SessionStatus.UNKNOWN.value == "unknown"
    assert SessionStatus.MISSING.value == "missing"

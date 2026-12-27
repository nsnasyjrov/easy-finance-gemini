from datetime import UTC, datetime
from decimal import Decimal

from easy_finance.models import Direction, Transaction
from easy_finance.storage.repository import SQLiteRepository


def test_transaction_import_is_idempotent_by_operation_id(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "finance.sqlite3")
    transaction = Transaction(
        bank_operation_id="bank-1",
        account_id="acct-1",
        occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
        amount=Decimal("-20.00"),
        currency="RUB",
        direction=Direction.OUT,
        description="Coffee",
    )

    assert repository.save_transactions([transaction]) == 1
    assert repository.save_transactions([transaction]) == 0
    assert len(repository.list_transactions()) == 1
    assert repository.list_transactions()[0].bank_operation_id == "bank-1"


def test_transactions_without_bank_ids_deduplicate_on_stable_content(tmp_path) -> None:
    repository = SQLiteRepository(tmp_path / "finance.sqlite3")
    row = Transaction(
        account_id="acct-1",
        occurred_at=datetime(2026, 11, 1, tzinfo=UTC),
        amount=Decimal("-20.00"),
        currency="RUB",
        direction=Direction.OUT,
        description="Coffee",
    )

    assert repository.save_transactions([row]) == 1
    assert repository.save_transactions([row.model_copy(update={"id": "second-id"})]) == 0

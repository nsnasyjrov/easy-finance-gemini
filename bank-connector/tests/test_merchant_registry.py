from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from easy_finance.financial_domain.engine import Direction, Fact, Status
from easy_finance.financial_domain.merchant_registry import MerchantObservation, build_registry


def base() -> Fact:
    return Fact(
        "a",
        "account-a",
        "bank-a",
        datetime(2024, 1, 1, tzinfo=UTC),
        Decimal("10.01"),
        "RUB",
        Direction.OUT,
        Status.BOOKED,
        "Synthetic Store",
        "category-a",
    )


def test_exact_groups_and_mixed_evidence() -> None:
    first = base()
    second = replace(first, id="b", description=" synthetic  store ", bank_category="category-b")
    (profile,) = build_registry(
        [MerchantObservation(first, "1234"), MerchantObservation(second, "5678")]
    )
    assert profile.count == 2
    assert profile.amount == Decimal("20.02")
    assert profile.mixed_evidence
    assert profile.mcc_counts == (("1234", 1), ("5678", 1))


def test_provider_currency_and_distinct_name_not_merged() -> None:
    first = base()
    variants = [
        first,
        replace(first, id="b", provider="bank-b"),
        replace(first, id="c", currency="CNY"),
        replace(first, id="d", description="Synthetic Stora"),
    ]
    assert len(build_registry(MerchantObservation(f, None) for f in variants)) == 4


@pytest.mark.parametrize(
    "changes",
    [
        {"status": Status.UNKNOWN},
        {"status": Status.FAILED},
        {"direction": Direction.IN},
        {"amount": Decimal(0)},
        {"description": " "},
    ],
)
def test_excluded(changes: dict[str, object]) -> None:
    fact = replace(base(), **changes)  # type: ignore[arg-type]
    assert build_registry([MerchantObservation(fact, None)]) == ()


def test_duplicate_rejected() -> None:
    item = MerchantObservation(base(), None)
    with pytest.raises(ValueError):
        build_registry([item, item])

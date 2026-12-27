"""Synthetic-only tests for pure financial interpretation."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from easy_finance.financial_domain.engine import (
    Category,
    Direction,
    Fact,
    Kind,
    Rule,
    Status,
    classify,
    confirm_transfer_pairs,
    match_transfers,
    summarize,
)


def fact(**changes: object) -> Fact:
    base = Fact(
        "synthetic-1",
        "account-a",
        "tbank",
        datetime(2024, 1, 1, tzinfo=UTC),
        Decimal("100.01"),
        "RUB",
        Direction.OUT,
        Status.BOOKED,
        "Synthetic merchant",
        "Супермаркеты",
    )
    return replace(base, **changes)  # type: ignore[arg-type]


@pytest.mark.parametrize("status", [Status.UNKNOWN, Status.FAILED, Status.PENDING])
def test_unbooked_never_counts(status: Status) -> None:
    event = classify(fact(status=status, hint=Kind.PURCHASE))
    assert event.kind == Kind.NOT_BOOKED
    assert summarize([event])[0].purchase_expense == 0


def test_direction_not_signed_amount() -> None:
    with pytest.raises(ValueError):
        fact(amount=Decimal("-1"))
    with pytest.raises(ValueError):
        fact(amount=1.0)
    with pytest.raises(ValueError):
        fact(currency="")
    with pytest.raises(ValueError):
        fact(occurred_at=datetime(2024, 1, 1))


def test_purchase_and_unknown_inflow() -> None:
    assert classify(fact()).category == Category.GROCERIES
    assert classify(fact(direction=Direction.IN)).kind == Kind.UNRESOLVED
    assert classify(fact(direction=Direction.UNKNOWN)).kind == Kind.UNRESOLVED
    assert classify(fact(provider="unknown")).kind == Kind.UNRESOLVED


def test_zero_and_credit_limit() -> None:
    assert classify(fact(amount=Decimal(0))).kind == Kind.TECHNICAL
    event = classify(fact(hint=Kind.TECHNICAL, direction=Direction.IN))
    assert summarize([event])[0].income == 0


def test_rule_normalization_and_conflicts() -> None:
    rule = Rule(
        "test-rule",
        " SYNTHETIC   MERCHANT ",
        Direction.OUT,
        Kind.PURCHASE,
        Category.TELECOM,
        "tbank",
    )
    assert classify(fact(), [rule]).category == Category.TELECOM
    assert classify(fact(provider="alfa"), [rule]).kind == Kind.UNRESOLVED
    other = replace(rule, id="other", category=Category.HEALTH)
    assert classify(fact(), [rule, other]).kind == Kind.UNRESOLVED
    assert classify(fact(hint=Kind.FEE), [rule]).kind == Kind.FEE


@pytest.mark.parametrize("kind", [Kind.SALARY, Kind.REFUND, Kind.DEBT_DRAW])
def test_wrong_direction_hint_rejected(kind: Kind) -> None:
    assert classify(fact(hint=kind)).kind == Kind.UNRESOLVED


def test_transfer_pair_unique_and_no_double_count() -> None:
    outgoing = classify(fact(bank_category="Переводы"))
    incoming = classify(
        fact(
            id="synthetic-2",
            provider="sber",
            account_id="account-b",
            direction=Direction.IN,
            bank_category="Перевод СБП",
        )
    )
    owners = frozenset({"account-a", "account-b"})
    paired = match_transfers([outgoing, incoming], owned_accounts=owners)
    assert all(event.kind == Kind.TRANSFER_CANDIDATE for event in paired)
    assert paired[0].paired_id == incoming.fact.id
    assert summarize(paired)[0].unresolved_out == Decimal("100.01")
    with pytest.raises(ValueError):
        confirm_transfer_pairs(paired, [(outgoing.fact.id, "missing")])
    confirmed = confirm_transfer_pairs(paired, [(outgoing.fact.id, incoming.fact.id)])
    assert all(event.kind == Kind.INTERNAL_TRANSFER for event in confirmed)
    summary = summarize(confirmed)[0]
    assert summary.income == summary.purchase_expense == summary.unresolved_out == 0
    assert all(
        event.kind == Kind.TRANSFER
        for event in match_transfers([outgoing, incoming], owned_accounts=frozenset())
    )
    ambiguous = replace(incoming, fact=replace(incoming.fact, id="synthetic-3"))
    assert all(
        event.kind == Kind.TRANSFER
        for event in match_transfers([outgoing, incoming, ambiguous], owned_accounts=owners)
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"time_precise": False},
        {"currency": "CNY"},
        {"amount": Decimal("99")},
        {"occurred_at": datetime(2024, 1, 1, tzinfo=UTC) + timedelta(minutes=6)},
        {"account_id": "account-a"},
    ],
)
def test_transfer_exclusions(changes: dict[str, object]) -> None:
    outgoing = classify(fact(bank_category="Переводы"))
    incoming = classify(
        replace(
            fact(
                id="synthetic-2",
                account_id="account-b",
                direction=Direction.IN,
                bank_category="Переводы",
            ),
            **changes,  # type: ignore[arg-type]
        )
    )
    assert all(
        event.kind == Kind.TRANSFER
        for event in match_transfers(
            [outgoing, incoming],
            owned_accounts=frozenset({"account-a", "account-b"}),
        )
    )


def test_currency_summary_and_refund_not_income() -> None:
    events = [
        classify(fact()),
        classify(fact(id="synthetic-2", hint=Kind.FEE)),
        classify(fact(id="synthetic-3", direction=Direction.IN, hint=Kind.REFUND)),
        classify(fact(id="synthetic-4", direction=Direction.IN, hint=Kind.SALARY)),
        classify(fact(id="synthetic-5", currency="CNY")),
        classify(fact(id="synthetic-6", hint=Kind.DEBT_PRINCIPAL)),
    ]
    cny, rub = summarize(events)
    assert cny.currency == "CNY" and cny.purchase_expense == Decimal("100.01")
    assert rub.purchase_expense == rub.financial_expense == Decimal("100.01")
    assert rub.refunds_unallocated == rub.income == Decimal("100.01")
    assert rub.counts[Kind.DEBT_PRINCIPAL] == 1
    with pytest.raises(ValueError):
        summarize([events[0], events[0]])


def test_family_support_separate_from_salary_and_loans() -> None:
    events = [
        classify(fact(hint=Kind.FAMILY_SUPPORT, direction=Direction.IN)),
        classify(fact(id="synthetic-2", hint=Kind.PERSONAL_LOAN_RECEIVED, direction=Direction.IN)),
        classify(fact(id="synthetic-3", hint=Kind.PERSONAL_LOAN_REPAID)),
        classify(fact(id="synthetic-4", hint=Kind.PERSONAL_LOAN_ISSUED)),
        classify(fact(id="synthetic-5", hint=Kind.PERSONAL_LOAN_COLLECTED, direction=Direction.IN)),
    ]
    summary = summarize(events)[0]
    assert summary.income == Decimal("100.01")
    assert summary.income_by_kind[Kind.FAMILY_SUPPORT] == Decimal("100.01")
    assert summary.income_by_kind[Kind.SALARY] == 0
    assert summary.purchase_expense == summary.financial_expense == 0
    assert len(summary.personal_loan_flows) == 4
    assert set(summary.personal_loan_flows.values()) == {Decimal("100.01")}


@pytest.mark.parametrize(
    "kind,direction",
    [
        (Kind.FAMILY_SUPPORT, Direction.OUT),
        (Kind.PERSONAL_LOAN_RECEIVED, Direction.OUT),
        (Kind.PERSONAL_LOAN_REPAID, Direction.IN),
        (Kind.PERSONAL_LOAN_ISSUED, Direction.IN),
        (Kind.PERSONAL_LOAN_COLLECTED, Direction.OUT),
    ],
)
def test_personal_finance_direction_validation(kind: Kind, direction: Direction) -> None:
    assert classify(fact(hint=kind, direction=direction)).kind == Kind.UNRESOLVED

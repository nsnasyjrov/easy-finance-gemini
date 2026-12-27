from dataclasses import dataclass, replace
from decimal import Decimal as D

import pytest

from easy_finance.financial_domain.coverage import audit


@dataclass(frozen=True)
class Fact:
    id: str
    amount: D = D("100")
    currency: str = "RUB"
    direction: str = "out"
    status: str = "booked"
    provider: str = "bank-a"
    account_id: str = "a"
    identity_uncertain: bool = False
    analytics_included: bool | None = None


@dataclass(frozen=True)
class Event:
    fact: Fact
    kind: str = "purchase"
    paired_id: str | None = None
    evidence: str = ""


def event(key, kind="purchase", **fields):
    return Event(Fact(key, **fields), kind)


def test_partition_and_currency_totals():
    rows = [
        event("p"),
        event("s", "salary", direction="in"),
        event("f", "fee"),
        event("d", "debt_principal"),
        event("r", "refund", direction="in"),
        event("x", status="failed"),
        event("u", "unresolved", direction="unknown"),
        event("usd", currency="USD"),
        event("z", amount=D(0)),
    ]
    report = audit(rows, expected_ids=[r.fact.id for r in rows])
    assert len(report.decisions) == sum(b.count for b in report.buckets) == len(rows)
    assert sum((b.amount for b in report.buckets if b.currency == "RUB"), D(0)) == D("700")
    assert report.amount("RUB", "out", "purchase", "financial_expense") == D("200")
    assert report.amount("USD", "out", "purchase") == D("100")
    assert report.review_count == 2 and report.inventory_matches


def test_missing_extra_and_unknown_inventory():
    rows = [event("a"), event("b")]
    r = audit(rows, expected_ids=["a", "missing"])
    assert r.missing_ids == ("missing",) and r.unexpected_ids == ("b",)
    assert r.amount("RUB", "out", "purchase") == D("100")
    assert r.amount("RUB", "out", "unexpected_input") == D("100")
    assert r.requires_review
    assert audit(rows).requires_review
    assert not audit([], expected_ids=[]).requires_review


@pytest.mark.parametrize(
    "status,reason",
    [
        ("failed", "failed"),
        ("pending", "pending"),
        ("unknown", "unknown_status"),
        ("new", "unknown_status"),
    ],
)
def test_status_precedence(status, reason):
    r = audit([event("a", "salary", direction="in", status=status)], expected_ids=["a"])
    assert r.decisions[0].reason == reason
    assert r.amount("RUB", "in", "income") == 0


def test_invalid_direction_and_future_kind():
    rows = [
        event("a", "salary"),
        event("b", "fee", direction="in"),
        event("c", "new_kind"),
        event("d", direction="bad"),
    ]
    r = audit(rows, expected_ids=[x.fact.id for x in rows])
    assert r.review_count == 4
    assert r.decisions[-1].direction == "unknown"


def test_identity_uncertain_row_is_reviewed_and_not_counted_as_purchase():
    rows = [event("certain"), event("uncertain", identity_uncertain=True)]
    report = audit(rows, expected_ids=["certain", "uncertain"])
    assert report.decisions[1].reason == "identity_uncertain"
    assert report.amount("RUB", "out", "purchase") == D("100")
    assert report.review_count == 1 and report.requires_review


def test_identity_uncertainty_remains_visible_with_unknown_bank_status():
    report = audit(
        [event("uncertain", "purchase", status="unknown", identity_uncertain=True)],
        expected_ids=["uncertain"],
    )
    assert report.decisions[0].reason == "identity_uncertain"
    assert report.decisions[0].status == "unknown"
    assert report.review_count == 1 and report.requires_review


def test_explicit_analytics_exclusion_is_not_counted_as_purchase():
    report = audit(
        [event("included"), event("excluded", analytics_included=False)],
        expected_ids=["included", "excluded"],
    )
    excluded = next(row for row in report.decisions if row.event_id == "excluded")
    assert excluded.reason == "excluded_by_analytics"
    assert report.amount("RUB", "out", "purchase") == D("100")
    assert report.inventory_matches and not report.requires_review


def test_confirmed_transfer_and_missing_peer():
    a = Event(Fact("a"), "internal_transfer", "b", "confirmed_transfer_pair")
    b = Event(
        Fact("b", direction="in", provider="bank-b"),
        "internal_transfer",
        "a",
        "confirmed_transfer_pair",
    )
    assert not audit([a, b], expected_ids=["a", "b"]).requires_review
    assert audit([a], expected_ids=["a"]).decisions[0].reason == "invalid_transfer"
    assert audit([a, b], expected_ids=["a"]).decisions[0].reason == "invalid_transfer"
    for peer in (
        replace(b, fact=replace(b.fact, amount=D("99"))),
        replace(b, evidence=""),
        replace(b, fact=replace(b.fact, status="failed")),
    ):
        assert audit([a, peer], expected_ids=["a", "b"]).decisions[0].reason == "invalid_transfer"


def test_technical_cash_and_debt_distinct():
    rows = [
        event("a", "technical"),
        replace(event("b", "technical"), evidence="adapter_semantics"),
        event("c", "cash_movement"),
        event("d", "personal_loan_received", direction="in"),
        event("e", "investment"),
    ]
    r = audit(rows, expected_ids=[x.fact.id for x in rows])
    assert [x.reason for x in r.decisions] == [
        "invalid_classification",
        "technical_nonzero",
        "cash_unallocated",
        "debt_movement",
        "capital_movement",
    ]
    assert r.review_count == 2


def test_duplicates_and_invalid_amount():
    a = event("a")
    for rows, ids in (
        ([a, a], None),
        ([a], ["a", "a"]),
        ([event("a", amount=D("NaN"))], None),
        ([event("a", currency="rub")], None),
    ):
        with pytest.raises(ValueError):
            audit(rows, expected_ids=ids)
    with pytest.raises(ValueError):
        audit([a]).amount("RUB", "out")

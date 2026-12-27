"""Observed income is not a promise of future income."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum

from ._validation import ZERO, currency, identity, money


class IncomeKind(StrEnum):
    SALARY = "salary"
    BONUS = "bonus"
    FAMILY_SUPPORT = "family_support"
    OTHER = "other_income"
    CASHBACK = "cashback"
    INTEREST = "interest_income"


@dataclass(frozen=True, slots=True)
class IncomeReceipt:
    event_id: str
    source_id: str
    received_on: date
    currency: str
    amount: Decimal
    kind: IncomeKind

    def __post_init__(self) -> None:
        identity(self.event_id)
        identity(self.source_id)
        currency(self.currency)
        money(self.amount)
        if not isinstance(self.kind, IncomeKind):
            raise ValueError("typed income kind required")


@dataclass(frozen=True, slots=True)
class IncomeCommitment:
    source_id: str
    currency: str
    monthly_net: Decimal
    effective_from: date
    effective_until: date | None
    evidence_ref: str

    def __post_init__(self) -> None:
        identity(self.source_id)
        identity(self.evidence_ref)
        currency(self.currency)
        money(self.monthly_net)
        if self.effective_until is not None and self.effective_until < self.effective_from:
            raise ValueError("invalid commitment period")


def income_totals(
    receipts: Iterable[IncomeReceipt], start: date, end: date
) -> dict[tuple[str, IncomeKind], Decimal]:
    if start >= end:
        raise ValueError("expected half-open period")
    seen: set[str] = set()
    totals: dict[tuple[str, IncomeKind], Decimal] = defaultdict(lambda: ZERO)
    for row in receipts:
        if row.event_id in seen:
            raise ValueError("duplicate receipt")
        seen.add(row.event_id)
        if start <= row.received_on < end:
            totals[(row.currency, row.kind)] += row.amount
    return dict(totals)


def committed_monthly(commitments: Iterable[IncomeCommitment], as_of: date) -> dict[str, Decimal]:
    """Explicit net commitments only; overlap is ambiguous, not additive."""
    seen: set[str] = set()
    totals: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for row in commitments:
        if row.effective_from <= as_of and (
            row.effective_until is None or as_of <= row.effective_until
        ):
            if row.source_id in seen:
                raise ValueError("overlapping income commitments")
            seen.add(row.source_id)
            totals[row.currency] += row.monthly_net
    return dict(totals)


def monthly_history(
    receipts: Iterable[IncomeReceipt], start: date, end: date
) -> dict[tuple[str, str, date], Decimal]:
    """Observed source/month totals; missing months do not imply zero income."""
    if start >= end:
        raise ValueError("expected half-open period")
    seen: set[str] = set()
    result: dict[tuple[str, str, date], Decimal] = defaultdict(lambda: ZERO)
    for row in receipts:
        if row.event_id in seen:
            raise ValueError("duplicate receipt")
        seen.add(row.event_id)
        if start <= row.received_on < end:
            result[(row.source_id, row.currency, row.received_on.replace(day=1))] += row.amount
    return dict(result)

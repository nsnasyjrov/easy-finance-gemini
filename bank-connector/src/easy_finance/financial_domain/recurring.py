"""Monthly payment candidates; recurrence does not establish a legal obligation."""

from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ._validation import currency, identity, money


@dataclass(frozen=True, slots=True)
class PaymentObservation:
    event_id: str
    merchant_id: str
    currency: str
    paid_on: date
    amount: Decimal

    def __post_init__(self) -> None:
        identity(self.event_id)
        identity(self.merchant_id)
        currency(self.currency)
        if money(self.amount) == 0:
            raise ValueError("positive payment required")


@dataclass(frozen=True, slots=True)
class MonthlyCandidate:
    merchant_id: str
    currency: str
    amount: Decimal
    evidence_ids: tuple[str, ...]
    next_estimate: date


def monthly_candidates(
    rows: Iterable[PaymentObservation], as_of: date
) -> tuple[MonthlyCandidate, ...]:
    groups: dict[tuple[str, str, Decimal], list[PaymentObservation]] = defaultdict(list)
    seen: set[str] = set()
    for row in rows:
        if row.event_id in seen:
            raise ValueError("duplicate payment")
        seen.add(row.event_id)
        if row.paid_on <= as_of:
            groups[(row.merchant_id, row.currency, row.amount)].append(row)
    result: list[MonthlyCandidate] = []
    for (merchant, code, amount), group in sorted(groups.items()):
        group.sort(key=lambda x: x.paid_on)
        months = [x.paid_on.year * 12 + x.paid_on.month - 1 for x in group]
        if len(group) < 3 or any(b - a != 1 for a, b in zip(months, months[1:], strict=False)):
            continue
        anchor = max(x.paid_on.day for x in group)
        if any(
            abs(x.paid_on.day - min(anchor, monthrange(x.paid_on.year, x.paid_on.month)[1])) > 2
            for x in group
        ):
            continue
        year, month = divmod(months[-1] + 1, 12)
        due = date(year, month + 1, min(anchor, monthrange(year, month + 1)[1]))
        if due >= as_of:
            result.append(
                MonthlyCandidate(merchant, code, amount, tuple(x.event_id for x in group), due)
            )
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ConfirmedDue:
    id: str
    currency: str
    amount: Decimal
    due_on: date
    evidence_ref: str

    def __post_init__(self) -> None:
        identity(self.id)
        identity(self.evidence_ref)
        currency(self.currency)
        money(self.amount)


def upcoming_dues(rows: Iterable[ConfirmedDue], start: date, end: date) -> tuple[ConfirmedDue, ...]:
    """Caller supplies confirmed unpaid obligations, not inferred candidates."""
    if start >= end:
        raise ValueError("expected half-open period")
    seen: set[str] = set()
    result: list[ConfirmedDue] = []
    for row in rows:
        if row.id in seen:
            raise ValueError("duplicate obligation")
        seen.add(row.id)
        if start <= row.due_on < end:
            result.append(row)
    return tuple(sorted(result, key=lambda x: (x.due_on, x.id)))

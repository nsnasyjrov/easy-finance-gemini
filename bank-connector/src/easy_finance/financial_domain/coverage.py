"""Auditable coverage of a caller-scoped set of canonical economic events."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol


class FactView(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def provider(self) -> str: ...
    @property
    def account_id(self) -> str: ...
    @property
    def amount(self) -> Decimal: ...
    @property
    def currency(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def direction(self) -> str: ...
    @property
    def identity_uncertain(self) -> bool: ...
    @property
    def analytics_included(self) -> bool | None: ...


class EventView(Protocol):
    @property
    def fact(self) -> FactView: ...
    @property
    def kind(self) -> str: ...
    @property
    def paired_id(self) -> str | None: ...
    @property
    def evidence(self) -> str: ...


_INCOME = frozenset(
    {"salary", "bonus", "family_support", "other_income", "cashback", "interest_income"}
)
_DEBT_IN = frozenset({"debt_draw", "personal_loan_received", "personal_loan_collected"})
_DEBT_OUT = frozenset({"debt_principal", "personal_loan_repaid", "personal_loan_issued"})
_REVIEW = frozenset(
    {
        "refund_unallocated",
        "cash_unallocated",
        "unresolved_transfer",
        "invalid_transfer",
        "unresolved",
        "invalid_classification",
        "unknown_status",
        "unexpected_input",
        "identity_uncertain",
    }
)


@dataclass(frozen=True, slots=True)
class Decision:
    event_id: str
    currency: str
    direction: str
    amount: Decimal
    status: str
    kind: str
    reason: str


@dataclass(frozen=True, slots=True)
class Bucket:
    currency: str
    direction: str
    reason: str
    count: int
    amount: Decimal


@dataclass(frozen=True, slots=True)
class Coverage:
    decisions: tuple[Decision, ...]
    buckets: tuple[Bucket, ...]
    missing_ids: tuple[str, ...]
    unexpected_ids: tuple[str, ...]
    inventory_supplied: bool

    @property
    def review_count(self) -> int:
        return sum(row.count for row in self.buckets if row.reason in _REVIEW)

    @property
    def inventory_matches(self) -> bool:
        return self.inventory_supplied and not self.missing_ids and not self.unexpected_ids

    @property
    def requires_review(self) -> bool:
        return not self.inventory_matches or self.review_count > 0

    def amount(self, currency: str, direction: str, *reasons: str) -> Decimal:
        """Observed amounts, not necessarily booked cash flow; pass reasons explicitly."""
        if not reasons:
            raise ValueError("explicit dispositions required")
        return sum(
            (
                row.amount
                for row in self.buckets
                if row.currency == currency and row.direction == direction and row.reason in reasons
            ),
            Decimal(0),
        )


def _valid_pair(event: EventView, events: dict[str, EventView]) -> bool:
    fact = event.fact
    other = events.get(event.paired_id or "")
    if other is None or other.kind != "internal_transfer" or other.paired_id != fact.id:
        return False
    peer = other.fact
    return (
        event.evidence == other.evidence == "confirmed_transfer_pair"
        and peer.id != fact.id
        and fact.status == peer.status == "booked"
        and not fact.identity_uncertain
        and not peer.identity_uncertain
        and fact.analytics_included is not False
        and peer.analytics_included is not False
        and fact.amount > 0
        and peer.amount > 0
        and {fact.direction, peer.direction} == {"in", "out"}
        and (fact.provider, fact.account_id) != (peer.provider, peer.account_id)
        and fact.currency == peer.currency
        and fact.amount == peer.amount
    )


def _reason(event: EventView, events: dict[str, EventView]) -> str:
    f, kind = event.fact, event.kind
    if f.identity_uncertain:
        return "identity_uncertain"
    if f.status in {"failed", "pending"}:
        return f.status
    if f.status != "booked":
        return "unknown_status"
    if f.analytics_included is False:
        return "excluded_by_analytics"
    if f.amount == 0:
        return "technical_zero"
    if f.direction not in {"in", "out"}:
        return "unresolved"
    if kind in _INCOME:
        return "income" if f.direction == "in" else "invalid_classification"
    if kind == "purchase":
        return "purchase" if f.direction == "out" else "invalid_classification"
    if kind in {"fee", "interest_expense"}:
        return "financial_expense" if f.direction == "out" else "invalid_classification"
    if kind == "refund":
        return "refund_unallocated" if f.direction == "in" else "invalid_classification"
    if kind in _DEBT_IN or kind in _DEBT_OUT:
        valid = f.direction == ("in" if kind in _DEBT_IN else "out")
        return "debt_movement" if valid else "invalid_classification"
    if kind in {"savings", "investment"}:
        return "capital_movement"
    if kind == "cash_movement":
        return "cash_unallocated"
    if kind in {"unresolved_transfer", "transfer_candidate"}:
        return "unresolved_transfer"
    if kind == "internal_transfer":
        return "internal_transfer" if _valid_pair(event, events) else "invalid_transfer"
    if kind == "technical":
        return (
            "technical_nonzero"
            if event.evidence == "adapter_semantics"
            else "invalid_classification"
        )
    return "unresolved"


def audit(events: Iterable[EventView], *, expected_ids: Iterable[str] | None = None) -> Coverage:
    """Partition each input row once; optional independent inventory checks omissions.

    No claim of bank/account/period completeness follows from matching IDs alone.
    Caller scopes events to a period and supplies canonical booked status and
    confirmed classifications. Unavailable transfer counterparts remain reviewable.
    """
    by_id: dict[str, EventView] = {}
    for event in events:
        f = event.fact
        if not f.id or f.id in by_id:
            raise ValueError("missing or duplicate canonical event ID")
        if not isinstance(f.amount, Decimal) or not f.amount.is_finite() or f.amount < 0:
            raise ValueError("finite nonnegative Decimal required")
        if (
            len(f.currency) != 3
            or not f.currency.isascii()
            or not f.currency.isalpha()
            or not f.currency.isupper()
        ):
            raise ValueError("explicit currency required")
        by_id[f.id] = event
    expected: set[str] = set()
    if expected_ids is not None:
        for key in expected_ids:
            if not key or key in expected:
                raise ValueError("invalid or duplicate inventory ID")
            expected.add(key)
    missing = expected - by_id.keys() if expected_ids is not None else set()
    unexpected = by_id.keys() - expected if expected_ids is not None else set()
    scoped = {key: event for key, event in by_id.items() if key not in unexpected}
    decisions: list[Decision] = []
    grouped: dict[tuple[str, str, str], list[Decision]] = defaultdict(list)
    for key, event in sorted(by_id.items()):
        f = event.fact
        reason = "unexpected_input" if key in unexpected else _reason(event, scoped)
        direction = f.direction if f.direction in {"in", "out"} else "unknown"
        row = Decision(key, f.currency, direction, f.amount, f.status, event.kind, reason)
        decisions.append(row)
        grouped[(row.currency, row.direction, row.reason)].append(row)
    buckets = tuple(
        Bucket(*key, len(rows), sum((row.amount for row in rows), Decimal(0)))
        for key, rows in sorted(grouped.items())
    )
    return Coverage(
        tuple(decisions),
        buckets,
        tuple(sorted(missing)),
        tuple(sorted(unexpected)),
        expected_ids is not None,
    )

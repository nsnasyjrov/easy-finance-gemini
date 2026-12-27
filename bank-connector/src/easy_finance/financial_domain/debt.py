"""Pure debt analytics; adapters must establish contract and event identity."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

ZERO = Decimal(0)


def _money(*values: Decimal | None) -> None:
    for value in values:
        if value is not None and (
            not isinstance(value, Decimal) or not value.is_finite() or value < ZERO
        ):
            raise ValueError("expected finite nonnegative Decimal")


@dataclass(frozen=True)
class Allocation:
    total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None

    def __post_init__(self) -> None:
        _money(self.total, self.principal, self.interest, self.other)

    @property
    def residual(self) -> Decimal:
        return self.total - sum(
            (x for x in (self.principal, self.interest, self.other) if x is not None), ZERO
        )

    @property
    def reconciled(self) -> bool:
        return None not in (self.principal, self.interest, self.other) and self.residual == ZERO


@dataclass(frozen=True)
class DebtSnapshot:
    contract_id: str
    currency: str
    effective_date: date
    observed_date: date
    source_ref: str
    balance: Allocation
    overdue: Decimal | None = None
    credit_limit: Decimal | None = None
    closed: bool = False

    def __post_init__(self) -> None:
        _money(self.overdue, self.credit_limit)
        if (
            not self.contract_id
            or not self.source_ref
            or len(self.currency) != 3
            or not self.currency.isascii()
            or not self.currency.isalpha()
            or not self.currency.isupper()
        ):
            raise ValueError("contract, provenance and explicit currency required")
        if self.effective_date > self.observed_date:
            raise ValueError("future effective date")

    @property
    def utilization(self) -> Decimal | None:
        if (
            self.credit_limit is None
            or self.credit_limit == ZERO
            or self.balance.principal is None
            or not self.balance.reconciled
        ):
            return None
        return self.balance.principal / self.credit_limit


@dataclass(frozen=True)
class DebtView:
    selected: tuple[DebtSnapshot, ...]
    conflicts: tuple[str, ...]
    totals: tuple[tuple[str, Decimal], ...]
    incomplete_contracts: tuple[str, ...]


def debt_view(snapshots: Iterable[DebtSnapshot], as_of: date) -> DebtView:
    """One latest observation per canonical contract; totals are partial on conflict."""
    groups: dict[str, list[DebtSnapshot]] = {}
    for snapshot in snapshots:
        if snapshot.observed_date <= as_of:
            groups.setdefault(snapshot.contract_id, []).append(snapshot)
    selected: list[DebtSnapshot] = []
    conflicts: list[str] = []
    incomplete: list[str] = []
    totals: dict[str, Decimal] = {}
    for key, group in sorted(groups.items()):
        latest = max(s.effective_date for s in group)
        candidates = [s for s in group if s.effective_date == latest]
        if (
            len({s.currency for s in group}) != 1
            or len({(s.balance, s.overdue, s.credit_limit, s.closed) for s in candidates}) != 1
        ):
            conflicts.append(key)
            continue
        s = min(candidates, key=lambda x: (x.source_ref, x.observed_date))
        selected.append(s)
        if (
            not s.balance.reconciled
            or s.overdue is None
            or (s.overdue is not None and s.overdue > s.balance.total)
            or (s.closed and s.balance.total != ZERO)
        ):
            incomplete.append(key)
        totals[s.currency] = totals.get(s.currency, ZERO) + s.balance.total
    return DebtView(
        tuple(selected), tuple(conflicts), tuple(sorted(totals.items())), tuple(incomplete)
    )


@dataclass(frozen=True)
class DebtPayment:
    event_id: str
    contract_id: str
    currency: str
    paid_on: date
    allocation: Allocation


def reconcile_payments(
    payments: Iterable[DebtPayment],
    contract_id: str,
    currency: str,
    start: date,
    end: date,
    reported: Allocation,
) -> "PaymentReconciliation":
    """Return detailed minus reported differences; caller confirms equal coverage.

    Missing components propagate; other is not automatically a fee or interest.
    Repeated canonical IDs are rejected, not silently summed or deduplicated.
    """
    if start > end:
        raise ValueError("invalid period")
    seen: set[str] = set()
    amounts = [ZERO, ZERO, ZERO, ZERO]
    complete = [True, True, True, True]
    unreconciled = 0
    for payment in payments:
        if (
            payment.contract_id != contract_id
            or payment.currency != currency
            or not start <= payment.paid_on <= end
        ):
            raise ValueError("payment outside reconciliation scope")
        if not payment.event_id or payment.event_id in seen:
            raise ValueError("missing or duplicate canonical payment ID")
        seen.add(payment.event_id)
        a = payment.allocation
        unreconciled += int(not a.reconciled)
        for i, value in enumerate((a.total, a.principal, a.interest, a.other)):
            if value is None:
                complete[i] = False
            else:
                amounts[i] += value
    # Signed differences are not valid monetary allocations.
    return PaymentReconciliation(
        amounts[0] - reported.total,
        amounts[1] - reported.principal if complete[1] and reported.principal is not None else None,
        amounts[2] - reported.interest if complete[2] and reported.interest is not None else None,
        amounts[3] - reported.other if complete[3] and reported.other is not None else None,
        unreconciled,
        reported.reconciled,
    )


@dataclass(frozen=True)
class PaymentReconciliation:
    total_difference: Decimal
    principal_difference: Decimal | None
    interest_difference: Decimal | None
    other_difference: Decimal | None
    unreconciled_rows: int
    reported_reconciled: bool

    @property
    def reconciled(self) -> bool:
        return (
            self.reported_reconciled
            and self.unreconciled_rows == 0
            and all(
                x == ZERO
                for x in (
                    self.total_difference,
                    self.principal_difference,
                    self.interest_difference,
                    self.other_difference,
                )
            )
        )

"""Illustrative fixed-rate monthly scenarios; not contractual payoff quotes."""

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum

from ._validation import ZERO, currency, identity, money


class Strategy(StrEnum):
    AVALANCHE = "avalanche"
    SNOWBALL = "snowball"


@dataclass(frozen=True, slots=True)
class ScenarioDebt:
    id: str
    currency: str
    principal: Decimal
    annual_rate: Decimal
    minimum: Decimal

    def __post_init__(self) -> None:
        identity(self.id)
        currency(self.currency)
        for value in (self.principal, self.annual_rate, self.minimum):
            money(value)
        if self.principal == ZERO or self.minimum == ZERO:
            raise ValueError("positive balance and minimum required")


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    months: int
    interest: Decimal
    paid: Decimal
    remaining: Decimal
    settled: bool


def simulate(
    debts: Iterable[ScenarioDebt],
    monthly_budget: Decimal,
    strategy: Strategy,
    *,
    quantum: Decimal,
    max_months: int = 360,
) -> ScenarioResult:
    money(monthly_budget)
    money(quantum)
    exponent = quantum.as_tuple().exponent
    if not isinstance(exponent, int):
        raise ValueError("decimal minor unit must be finite")
    if (
        not isinstance(strategy, Strategy)
        or not 1 <= max_months <= 1200
        or quantum <= ZERO
        or quantum != Decimal(1).scaleb(exponent)
    ):
        raise ValueError("typed strategy, decimal minor unit and bounded horizon required")
    rows = tuple(debts)
    if not rows or len({x.currency for x in rows}) != 1 or len({x.id for x in rows}) != len(rows):
        raise ValueError("unique debts in one currency required")
    if any(
        v != v.quantize(quantum)
        for v in (monthly_budget, *(v for row in rows for v in (row.principal, row.minimum)))
    ):
        raise ValueError("amount exceeds currency precision")
    balances = {row.id: row.principal for row in rows}
    interest = paid = ZERO
    for month in range(1, max_months + 1):
        for row in rows:
            charge = (balances[row.id] * row.annual_rate / Decimal(12)).quantize(
                quantum, rounding=ROUND_HALF_UP
            )
            balances[row.id] += charge
            interest += charge
        required = {row.id: min(row.minimum, balances[row.id]) for row in rows}
        minimum_total = sum(required.values(), ZERO)
        if minimum_total > monthly_budget:
            raise ValueError("monthly budget below modeled minimums")
        extra = monthly_budget - minimum_total
        for key, payment in required.items():
            balances[key] -= payment
            paid += payment
        ranked = sorted(
            rows,
            key=lambda r: (
                (-r.annual_rate, r.id) if strategy == Strategy.AVALANCHE else (balances[r.id], r.id)
            ),
        )
        for row in ranked:
            payment = min(extra, balances[row.id])
            balances[row.id] -= payment
            paid += payment
            extra -= payment
        remaining = sum(balances.values(), ZERO)
        if remaining == ZERO:
            return ScenarioResult(month, interest, paid, ZERO, True)
    return ScenarioResult(max_months, interest, paid, remaining, False)

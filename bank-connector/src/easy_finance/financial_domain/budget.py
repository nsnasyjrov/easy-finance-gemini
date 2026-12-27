"""Comparable-period metrics, never promote incomplete observations to forecasts."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ._validation import ZERO, currency, money


@dataclass(frozen=True, slots=True)
class Period:
    start: date
    end: date
    currency: str
    income: Decimal
    expense: Decimal
    complete: bool

    def __post_init__(self) -> None:
        currency(self.currency)
        money(self.income)
        money(self.expense)
        if self.start >= self.end or type(self.complete) is not bool:
            raise ValueError("invalid half-open coverage period")

    @property
    def surplus(self) -> Decimal:
        return self.income - self.expense

    @property
    def savings_rate(self) -> Decimal | None:
        if not self.complete or self.income == ZERO:
            return None
        return self.surplus / self.income


def expense_change(current: Period, prior: Period) -> Decimal | None:
    if (
        current.currency != prior.currency
        or current.end - current.start != prior.end - prior.start
        or prior.end > current.start
    ):
        raise ValueError("nonoverlapping comparable same-currency periods required")
    if not current.complete or not prior.complete or prior.expense == ZERO:
        return None
    return (current.expense - prior.expense) / prior.expense


def month_projection(period: Period) -> Decimal | None:
    """Straight-line gross economic expense projection, not a prediction model."""
    if period.start.day != 1:
        raise ValueError("month-start observation required")
    month_end = (period.start.replace(day=28) + timedelta(days=4)).replace(day=1)
    if period.end > month_end:
        raise ValueError("period exceeds calendar month")
    if not period.complete:
        return None
    return (
        period.expense
        * Decimal((month_end - period.start).days)
        / Decimal((period.end - period.start).days)
    )


def budget_remaining(limit: Decimal, period: Period) -> Decimal | None:
    money(limit)
    return limit - period.expense if period.complete else None


@dataclass(frozen=True, slots=True)
class GrowthObservation:
    income_change: Decimal | None
    expense_change: Decimal | None


def growth_observation(current: Period, prior: Period) -> GrowthObservation:
    """A comparable-period observation, not a lifestyle inflation trend."""
    expense = expense_change(current, prior)
    income = None
    if current.complete and prior.complete and prior.income > ZERO:
        income = (current.income - prior.income) / prior.income
    return GrowthObservation(income, expense)

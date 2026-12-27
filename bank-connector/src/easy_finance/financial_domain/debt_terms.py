"""Append-only, evidence-backed contract terms separate from balance snapshots."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from ._validation import identity


class DebtTerm(StrEnum):
    NOMINAL_ANNUAL_RATE = "nominal_annual_rate"
    EFFECTIVE_COST = "effective_cost"


@dataclass(frozen=True, slots=True)
class DebtTermObservation:
    contract_id: str
    term: DebtTerm
    value: Decimal
    effective_on: date
    observed_on: date
    evidence_ref: str
    confirmed: bool

    def __post_init__(self) -> None:
        identity(self.contract_id)
        identity(self.evidence_ref)
        if not isinstance(self.term, DebtTerm):
            raise ValueError("typed debt term required")
        if (
            not isinstance(self.value, Decimal)
            or not self.value.is_finite()
            or self.value < 0
        ):
            raise ValueError("debt term must be a finite nonnegative Decimal fraction")
        if (
            not isinstance(self.effective_on, date)
            or isinstance(self.effective_on, datetime)
            or not isinstance(self.observed_on, date)
            or isinstance(self.observed_on, datetime)
            or self.effective_on > self.observed_on
        ):
            raise ValueError("debt term effective and observed dates are invalid")
        if type(self.confirmed) is not bool:
            raise ValueError("explicit debt term confirmation required")


@dataclass(frozen=True, slots=True)
class DebtTermSelection:
    term: DebtTerm
    value: Decimal | None
    effective_on: date | None
    observed_on: date | None
    evidence_refs: tuple[str, ...]
    conflict: bool


class DebtTermsHistory:
    """Select only confirmed terms; retain identical evidence and expose conflicts."""

    def __init__(self, observations: Iterable[DebtTermObservation]) -> None:
        rows = tuple(observations)
        if len(set(rows)) != len(rows):
            raise ValueError("duplicate debt term observation")
        self._observations = tuple(
            sorted(
                rows,
                key=lambda row: (
                    row.contract_id,
                    row.term.value,
                    row.effective_on,
                    row.observed_on,
                    row.evidence_ref,
                ),
            )
        )

    @property
    def observations(self) -> tuple[DebtTermObservation, ...]:
        return self._observations

    def select(self, contract_id: str, term: DebtTerm, as_of: date) -> DebtTermSelection:
        if not isinstance(as_of, date) or isinstance(as_of, datetime):
            raise ValueError("term selection requires an observation date")
        rows = tuple(
            row for row in self._observations
            if row.contract_id == contract_id
            and row.term is term
            and row.confirmed
            and row.observed_on <= as_of
        )
        if not rows:
            return DebtTermSelection(term, None, None, None, (), False)
        latest_effective = max(row.effective_on for row in rows)
        latest = tuple(row for row in rows if row.effective_on == latest_effective)
        values = {row.value for row in latest}
        refs = tuple(sorted({row.evidence_ref for row in latest}))
        if len(values) > 1:
            return DebtTermSelection(
                term, None, latest_effective, max(row.observed_on for row in latest), refs, True
            )
        return DebtTermSelection(
            term,
            next(iter(values)),
            latest_effective,
            max(row.observed_on for row in latest),
            refs,
            False,
        )

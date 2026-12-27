"""Read-only financial query façade; adapters and access gates belong to the host."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from . import budget, debt_strategy, financial_memory, orchestrator, recurring
from .memory_store import MemoryReader
from .orchestrator import (
    CapitalBatch,
    CapitalQuery,
    CapitalReport,
    FlowBatch,
    FlowQuery,
    FlowReport,
)


@dataclass(frozen=True, slots=True)
class DueBatch:
    query: FlowQuery
    rows: tuple[recurring.ConfirmedDue, ...]
    complete: bool
    receipt_ref: str

    def __post_init__(self) -> None:
        if type(self.complete) is not bool or not self.receipt_ref.strip():
            raise ValueError("explicit due coverage required")


class FinancialReader(Protocol):
    def load_flows(self, queries: tuple[FlowQuery, ...]) -> tuple[FlowBatch, ...]:
        """Return independently covered batches from one consistent read snapshot."""
        ...

    def load_capital(self, query: CapitalQuery) -> CapitalBatch: ...

    def load_dues(self, query: FlowQuery) -> DueBatch:
        """Only confirmed unpaid obligations; coverage is host responsibility."""
        ...


class FinancialIntelligence:
    def __init__(self, reader: FinancialReader, memory: MemoryReader) -> None:
        self._reader = reader
        self._memory = memory

    def _flows(self, queries: tuple[FlowQuery, ...]) -> tuple[FlowReport, ...]:
        batches = self._reader.load_flows(queries)
        if tuple(batch.query for batch in batches) != queries:
            raise ValueError("reader returned different query scope")
        return tuple(orchestrator.analyze_flows(batch) for batch in batches)

    def overview(self, query: FlowQuery) -> FlowReport:
        return self._flows((query,))[0]

    def compare(
        self, current: FlowQuery, prior: FlowQuery
    ) -> dict[str, budget.GrowthObservation | None]:
        if (
            current.timezone != prior.timezone
            or current.end - current.start != prior.end - prior.start
            or prior.end > current.start
        ):
            raise ValueError("nonoverlapping comparable periods required")
        a, b = self._flows((current, prior))
        latest = {row.currency: row for row in a.periods}
        previous = {row.currency: row for row in b.periods}
        return {
            code: budget.growth_observation(latest[code], previous[code])
            if code in latest and code in previous
            else None
            for code in sorted(latest.keys() | previous.keys())
        }

    def capital(self, query: CapitalQuery) -> CapitalReport:
        batch = self._reader.load_capital(query)
        if batch.query != query:
            raise ValueError("reader returned different capital scope")
        return orchestrator.analyze_capital(batch)

    def confirmed_dues(self, query: FlowQuery) -> DueBatch:
        batch = self._reader.load_dues(query)
        if batch.query != query or any(
            not query.start <= row.due_on < query.end for row in batch.rows
        ):
            raise ValueError("reader returned different due scope")
        return DueBatch(
            query,
            recurring.upcoming_dues(batch.rows, query.start, query.end),
            batch.complete,
            batch.receipt_ref,
        )

    def memory_at(
        self, as_of: datetime
    ) -> dict[tuple[financial_memory.MemoryKind, str], financial_memory.MemoryEntry]:
        return financial_memory.memory_at(self._memory.entries(), as_of)

    def debt_scenarios(
        self,
        debts: tuple[debt_strategy.ScenarioDebt, ...],
        monthly_budget: Decimal,
        *,
        quantum: Decimal,
        max_months: int = 360,
    ) -> dict[debt_strategy.Strategy, debt_strategy.ScenarioResult]:
        """Explicit scenario inputs, not inferred rates or actual bank payoff quotes."""
        return {
            strategy: debt_strategy.simulate(
                debts, monthly_budget, strategy, quantum=quantum, max_months=max_months
            )
            for strategy in debt_strategy.Strategy
        }


def overview_payload(report: FlowReport) -> dict[str, object]:
    """Bounded aggregate wire format; no raw merchant names or transaction text."""
    return {
        "schema_version": 1,
        "start": report.query.start.isoformat(),
        "end_exclusive": report.query.end.isoformat(),
        "timezone": report.query.timezone,
        "complete": report.complete,
        "receipt_ref": report.receipt_ref,
        "issues": list(report.issues),
        "coverage": {
            "observed": len(report.audit.decisions),
            "inventory_matches": report.audit.inventory_matches,
            "missing": len(report.audit.missing_ids),
            "unexpected": len(report.audit.unexpected_ids),
            "review": report.audit.review_count,
            "buckets": [
                {
                    "currency": row.currency,
                    "direction": row.direction,
                    "reason": row.reason,
                    "count": row.count,
                    "observed_amount": str(row.amount),
                }
                for row in report.audit.buckets
            ],
        },
        "currencies": [
            {
                "currency": p.currency,
                "income": str(p.income),
                "gross_economic_expense": str(p.expense),
                "complete": p.complete,
                "economic_surplus": str(p.surplus) if p.complete else None,
                "savings_rate": str(p.savings_rate) if p.savings_rate is not None else None,
                "month_projection": _projection(p),
            }
            for p in report.periods
        ],
        "income_by_kind": [
            {"currency": code, "kind": kind.value, "amount": str(value)}
            for (code, kind), value in sorted(report.income_by_kind.items())
        ],
        "categories": [
            {"currency": code, "category": category.value, "amount": str(value)}
            for (code, category), value in sorted(report.categories.items())
        ],
        "confirmed_monthly_net_commitments": [
            {"currency": code, "amount": str(value)}
            for code, value in sorted(report.committed.items())
        ],
        "missing_income_source_count": len(report.missing_income_sources),
        "transfer_candidates": len(report.transfer_candidates),
        "confirmed_pairs": len(report.confirmed_pairs),
        "recurring_candidates": len(report.recurring_candidates),
    }


def _projection(period: budget.Period) -> str | None:
    if period.start.day != 1:
        return None
    try:
        value = budget.month_projection(period)
    except ValueError:
        return None
    return str(value) if value is not None else None


def capital_payload(report: CapitalReport) -> dict[str, object]:
    """Do not publish partial net worth as a complete amount."""
    return {
        "schema_version": 1,
        "as_of": report.query.as_of.isoformat(),
        "receipt_ref": report.receipt_ref,
        "complete": report.complete,
        "issues": list(report.issues),
        "missing_positions": len(report.capital.missing),
        "conflicting_positions": len(report.capital.conflicts),
        "stale_positions": len(report.capital.stale),
        "missing_contracts": len(report.missing_contracts),
        "incomplete_contracts": len(report.debts.incomplete_contracts),
        "currencies": [
            {
                "currency": code,
                "observed_assets": str(value.assets),
                "observed_liabilities": str(value.liabilities),
                "observed_reserve": str(value.reserve),
                "net_worth": str(value.net) if report.complete else None,
            }
            for code, value in sorted(report.capital.totals.items())
        ],
    }

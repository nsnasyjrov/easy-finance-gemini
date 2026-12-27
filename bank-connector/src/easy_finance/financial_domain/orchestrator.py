"""Pure orchestration of verified inputs; source acquisition stays outside the domain."""

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import budget, coverage, debt, income, net_worth, recurring, transfer_review
from ._validation import ZERO, currency, identity
from .debt_registry import DebtRegistry, DebtType
from .engine import Category, Direction, Event, Fact, Kind, Rule, Status, classify
from .merchant_registry import MerchantObservation, MerchantProfile, build_registry
from .transfer_review import AccountRef, Candidate, ConfirmedPair, TransferLeg


@dataclass(frozen=True, slots=True)
class FlowQuery:
    start: date
    end: date
    timezone: str

    def __post_init__(self) -> None:
        if self.start >= self.end:
            raise ValueError("expected half-open reporting period")
        ZoneInfo(self.timezone)


@dataclass(frozen=True, slots=True)
class FlowRow:
    fact: Fact
    reporting_date: date
    income_source: str | None = None
    merchant_id: str | None = None
    mcc: str | None = None
    time_bounds: tuple[datetime, datetime] | None = None

    def __post_init__(self) -> None:
        for key in (self.income_source, self.merchant_id):
            if key is not None:
                identity(key)


@dataclass(frozen=True, slots=True)
class FlowBatch:
    query: FlowQuery
    rows: tuple[FlowRow, ...]
    expected_ids: tuple[str, ...] | None
    currencies: frozenset[str]
    source_complete: bool
    receipt_ref: str
    owned_accounts: frozenset[AccountRef] = frozenset()
    rules: tuple[Rule, ...] = ()
    confirmations: tuple[ConfirmedPair, ...] = ()
    commitments: tuple[income.IncomeCommitment, ...] = ()
    corrections: Mapping[str, tuple[Category, str]] | None = None
    income_sources: Mapping[str, str] | None = None
    confirmed_memory_pairs: tuple[ConfirmedPair, ...] = ()
    memory_available: bool = True
    known_operation_ids: frozenset[str] | None = None

    def __post_init__(self) -> None:
        identity(self.receipt_ref)
        for code in self.currencies:
            currency(code)
        if type(self.source_complete) is not bool:
            raise ValueError("explicit source coverage required")
        if self.source_complete and (self.expected_ids is None or not self.currencies):
            raise ValueError("complete source needs independent inventory and currencies")


@dataclass(frozen=True, slots=True)
class FlowReport:
    query: FlowQuery
    receipt_ref: str
    audit: coverage.Coverage
    periods: tuple[budget.Period, ...]
    income_by_kind: dict[tuple[str, income.IncomeKind], Decimal]
    income_history: dict[tuple[str, str, date], Decimal]
    committed: dict[str, Decimal]
    categories: dict[tuple[str, Category], Decimal]
    merchants: tuple[MerchantProfile, ...]
    recurring_candidates: tuple[recurring.MonthlyCandidate, ...]
    transfer_candidates: tuple[Candidate, ...]
    confirmed_pairs: tuple[ConfirmedPair, ...]
    missing_income_sources: tuple[str, ...]
    issues: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.issues and not self.audit.requires_review


def _leg(row: FlowRow) -> TransferLeg | None:
    f = row.fact
    if (
        f.status != Status.BOOKED
        or f.identity_uncertain
        or f.amount <= ZERO
        or f.direction == Direction.UNKNOWN
    ):
        return None
    if row.time_bounds is None:
        if not f.time_precise:
            return None
        lower = upper = f.occurred_at
    else:
        lower, upper = row.time_bounds
        if lower.utcoffset() is None or upper.utcoffset() is None:
            raise ValueError("aware transfer time bounds required")
        if not lower.timestamp() <= f.occurred_at.timestamp() <= upper.timestamp():
            raise ValueError("transfer bounds do not contain source timestamp")
        if not f.time_precise and lower.timestamp() == upper.timestamp():
            raise ValueError("imprecise source cannot become exact transfer evidence")
    return TransferLeg(
        f.id,
        AccountRef(f.provider, f.account_id),
        f.amount,
        f.currency,
        f.direction == Direction.OUT,
        lower,
        upper,
    )


def analyze_flows(batch: FlowBatch) -> FlowReport:
    """Use coverage decisions as the only monetary inclusion authority.

    Rows and independent inventory are scoped by the reader to the same local
    reporting period. Both transfer legs must be present in that scope.
    Missing income source identities affect source history, not income totals.
    """
    rows: dict[str, FlowRow] = {}
    events: dict[str, Event] = {}
    inventory = None if batch.expected_ids is None else frozenset(batch.expected_ids)
    zone = ZoneInfo(batch.query.timezone)
    for row in batch.rows:
        key = row.fact.id
        if key in rows or not batch.query.start <= row.reporting_date < batch.query.end:
            raise ValueError("duplicate or out-of-period canonical row")
        if (
            row.fact.time_precise
            and row.fact.occurred_at.astimezone(zone).date() != row.reporting_date
        ):
            raise ValueError("precise timestamp disagrees with reporting date")
        rows[key] = row
        event = classify(row.fact, batch.rules)
        correction = (batch.corrections or {}).get(key)
        if correction is not None:
            category, revision = correction
            if event.kind == Kind.PURCHASE:
                event = replace(
                    event, category=category, evidence="confirmed_correction:" + revision
                )
            elif (
                event.kind == Kind.UNRESOLVED
                and row.fact.status == Status.BOOKED
                and row.fact.direction == Direction.OUT
                and row.fact.amount > ZERO
                and not row.fact.identity_uncertain
                and row.fact.analytics_included is not False
            ):
                event = replace(
                    event,
                    kind=Kind.PURCHASE,
                    category=category,
                    evidence="confirmed_correction:" + revision,
                )
        events[key] = event
    legs = []
    for key, event in events.items():
        if event.kind == Kind.TRANSFER and (inventory is None or key in inventory):
            leg = _leg(rows[key])
            if leg is not None:
                legs.append(leg)
    options = transfer_review.candidates(legs, batch.owned_accounts)
    confirmed = transfer_review.validate_confirmations(options, batch.confirmations)
    memory_confirmed, invalid_memory_pairs = _validate_memory_pairs(
        batch, rows, events
    )
    confirmed = tuple(sorted(
        (*confirmed, *memory_confirmed),
        key=lambda pair: (pair.outgoing_id, pair.incoming_id),
    ))
    for pair in confirmed:
        for key, peer in (
            (pair.outgoing_id, pair.incoming_id),
            (pair.incoming_id, pair.outgoing_id),
        ):
            events[key] = replace(
                events[key],
                kind=Kind.INTERNAL_TRANSFER,
                paired_id=peer,
                evidence="confirmed_transfer_pair",
            )
    audit = coverage.audit(events.values(), expected_ids=batch.expected_ids)
    observed_currencies = {row.currency for row in audit.decisions}
    issues = []
    if not batch.source_complete:
        issues.append("source_incomplete")
    if not batch.memory_available:
        issues.append("financial_memory_unavailable")
    if invalid_memory_pairs:
        issues.append("financial_memory_conflict")
    if any(
        txn_id in events and events[txn_id].kind != Kind.PURCHASE
        for txn_id in (batch.corrections or {})
    ):
        issues.append("financial_memory_conflict")
    if observed_currencies - batch.currencies:
        issues.append("currency_inventory_mismatch")
    complete = not issues and not audit.requires_review
    totals: dict[tuple[str, income.IncomeKind], Decimal] = defaultdict(lambda: ZERO)
    categories: dict[tuple[str, Category], Decimal] = defaultdict(lambda: ZERO)
    receipts = []
    payments = []
    merchant_observations = []
    missing_sources = []
    for decision in audit.decisions:
        row = rows[decision.event_id]
        event = events[decision.event_id]
        if decision.reason == "income":
            kind = income.IncomeKind(event.kind.value)
            totals[(decision.currency, kind)] += decision.amount
            if row.income_source is None:
                matched = next(
                    (
                        rule for rule in batch.rules
                        if event.evidence == "confirmed_rule:" + rule.id
                    ),
                    None,
                )
                source = (batch.income_sources or {}).get(decision.event_id) or (
                    matched.income_source if matched is not None else None
                )
                if source is None:
                    missing_sources.append(decision.event_id)
                else:
                    receipts.append(
                        income.IncomeReceipt(
                            decision.event_id, source, row.reporting_date,
                            decision.currency, decision.amount, kind,
                        )
                    )
            else:
                receipts.append(
                    income.IncomeReceipt(
                        decision.event_id,
                        row.income_source,
                        row.reporting_date,
                        decision.currency,
                        decision.amount,
                        kind,
                    )
                )
        elif decision.reason == "purchase":
            categories[(decision.currency, event.category or Category.OTHER)] += decision.amount
            merchant_observations.append(MerchantObservation(row.fact, row.mcc))
            if row.merchant_id is not None:
                payments.append(
                    recurring.PaymentObservation(
                        decision.event_id,
                        row.merchant_id,
                        decision.currency,
                        row.reporting_date,
                        decision.amount,
                    )
                )
    periods = tuple(
        budget.Period(
            batch.query.start,
            batch.query.end,
            code,
            audit.amount(code, "in", "income"),
            audit.amount(code, "out", "purchase", "financial_expense"),
            complete,
        )
        for code in sorted(batch.currencies | observed_currencies)
    )
    return FlowReport(
        batch.query,
        batch.receipt_ref,
        audit,
        periods,
        dict(totals),
        income.monthly_history(receipts, batch.query.start, batch.query.end),
        income.committed_monthly(batch.commitments, batch.query.end - timedelta(days=1)),
        dict(categories),
        build_registry(merchant_observations),
        recurring.monthly_candidates(payments, batch.query.end - timedelta(days=1)),
        options,
        confirmed,
        tuple(missing_sources),
        tuple(issues),
    )


def _validate_memory_pairs(
    batch: FlowBatch, rows: dict[str, FlowRow], events: dict[str, Event]
) -> tuple[tuple[ConfirmedPair, ...], bool]:
    expected = set(batch.expected_ids) if batch.expected_ids is not None else set(rows)
    known = batch.known_operation_ids
    if known is None:
        known = frozenset(expected | set(rows))
    standard_ids = {
        txn_id
        for pair in batch.confirmations
        for txn_id in (pair.outgoing_id, pair.incoming_id)
    }
    owned_refs = {(account.provider, account.account_id) for account in batch.owned_accounts}
    invalid = False
    scoped: list[ConfirmedPair] = []
    for pair in batch.confirmed_memory_pairs:
        pair_ids = {pair.outgoing_id, pair.incoming_id}
        if pair.outgoing_id == pair.incoming_id or not pair.evidence_ref.strip():
            invalid = True
            continue
        if batch.expected_ids is not None:
            in_scope = pair_ids & expected
            if not in_scope and pair_ids <= known:
                continue
            if in_scope and any(txn_id in known and txn_id not in expected for txn_id in pair_ids):
                continue
            if not pair_ids <= known:
                invalid = True
                continue
        scoped.append(pair)

    references: dict[str, int] = defaultdict(int)
    for pair in batch.confirmed_memory_pairs:
        for txn_id in (pair.outgoing_id, pair.incoming_id):
            references[txn_id] += 1
    conflicting_ids = {
        txn_id for txn_id, count in references.items()
        if count > 1 or txn_id in standard_ids
    }

    result = []
    for pair in scoped:
        outgoing = rows.get(pair.outgoing_id)
        incoming = rows.get(pair.incoming_id)
        out_event = events.get(pair.outgoing_id)
        in_event = events.get(pair.incoming_id)
        if (
            outgoing is None or incoming is None or out_event is None or in_event is None
            or pair.outgoing_id in conflicting_ids or pair.incoming_id in conflicting_ids
            or out_event.kind not in {Kind.TRANSFER, Kind.UNRESOLVED}
            or in_event.kind not in {Kind.TRANSFER, Kind.UNRESOLVED}
            or outgoing.fact.status != Status.BOOKED or incoming.fact.status != Status.BOOKED
            or outgoing.fact.identity_uncertain or incoming.fact.identity_uncertain
            or outgoing.fact.analytics_included is False
            or incoming.fact.analytics_included is False
            or outgoing.fact.direction != Direction.OUT or incoming.fact.direction != Direction.IN
            or outgoing.fact.amount <= ZERO or outgoing.fact.amount != incoming.fact.amount
            or outgoing.fact.currency != incoming.fact.currency
            or (outgoing.fact.provider, outgoing.fact.account_id) not in owned_refs
            or (incoming.fact.provider, incoming.fact.account_id) not in owned_refs
            or (outgoing.fact.provider, outgoing.fact.account_id)
            == (incoming.fact.provider, incoming.fact.account_id)
        ):
            invalid = True
            continue
        result.append(pair)
    if any(
        pair.outgoing_id in conflicting_ids or pair.incoming_id in conflicting_ids
        for pair in scoped
    ):
        invalid = True
    return tuple(result), invalid


@dataclass(frozen=True, slots=True)
class CapitalQuery:
    as_of: date
    max_age: timedelta

    def __post_init__(self) -> None:
        if self.max_age < timedelta(0):
            raise ValueError("invalid freshness window")


@dataclass(frozen=True, slots=True)
class CapitalBatch:
    query: CapitalQuery
    assets: tuple[net_worth.Position, ...]
    expected_asset_ids: frozenset[str]
    registry: DebtRegistry
    snapshots: tuple[debt.DebtSnapshot, ...]
    inventory_complete: bool
    receipt_ref: str

    def __post_init__(self) -> None:
        identity(self.receipt_ref)
        if type(self.inventory_complete) is not bool:
            raise ValueError("explicit inventory coverage required")


@dataclass(frozen=True, slots=True)
class CapitalReport:
    query: CapitalQuery
    receipt_ref: str
    capital: net_worth.CapitalView
    debts: debt.DebtView
    missing_contracts: tuple[str, ...]
    issues: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return self.capital.complete and not self.missing_contracts and not self.issues

    def reserve_months(self, code: str, monthly_essential: Decimal) -> Decimal | None:
        return (
            net_worth.reserve_months(self.capital, code, monthly_essential)
            if self.complete
            else None
        )


def analyze_capital(batch: CapitalBatch) -> CapitalReport:
    """Only registered, reconciled, fresh debt observations become liabilities."""
    contracts = {item.id: item for item in batch.registry.contracts}
    for snapshot in batch.snapshots:
        contract = contracts.get(snapshot.contract_id)
        if contract is None or snapshot.currency != contract.currency:
            raise ValueError("unknown contract or inconsistent debt currency")
        if snapshot.credit_limit is not None and contract.kind != DebtType.REVOLVING:
            raise ValueError("revolving limit on non-revolving contract")
    for asset in batch.assets:
        if asset.kind == net_worth.PositionKind.LIABILITY or asset.id.startswith("debt:"):
            raise ValueError("assets must not contain liabilities or reserved debt IDs")
    if any(key.startswith("debt:") for key in batch.expected_asset_ids):
        raise ValueError("reserved debt ID in asset inventory")
    debts = debt.debt_view(batch.snapshots, batch.query.as_of)
    unavailable = set(debts.conflicts) | set(debts.incomplete_contracts)
    positions = list(batch.assets)
    for snapshot in debts.selected:
        if snapshot.contract_id not in unavailable:
            positions.append(
                net_worth.Position(
                    "debt:" + snapshot.contract_id,
                    snapshot.currency,
                    net_worth.PositionKind.LIABILITY,
                    snapshot.balance.total,
                    snapshot.effective_date,
                    snapshot.observed_date,
                    snapshot.source_ref,
                )
            )
    expected = batch.expected_asset_ids | frozenset("debt:" + key for key in contracts)
    result = net_worth.capital_view(positions, batch.query.as_of, batch.query.max_age, expected)
    missing = tuple(sorted(contracts.keys() - {row.contract_id for row in debts.selected}))
    issues = []
    if not batch.inventory_complete:
        issues.append("source_inventory_incomplete")
    if unavailable:
        issues.append("debt_observations_unreconciled")
    if issues or missing:
        result = replace(result, inventory_supplied=False)
    return CapitalReport(batch.query, batch.receipt_ref, result, debts, missing, tuple(issues))

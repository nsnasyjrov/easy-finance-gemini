"""Synthetic end-to-end checks using the actual financial domain classes."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from easy_finance.financial_domain import coverage, debt, income, net_worth, recurring
from easy_finance.financial_domain.debt_registry import (
    ConfirmedAlias,
    Contract,
    ContractAlias,
    DebtRegistry,
    DebtType,
)
from easy_finance.financial_domain.debt_strategy import ScenarioDebt, Strategy
from easy_finance.financial_domain.engine import Category, Direction, Event, Fact, Kind, Status
from easy_finance.financial_domain.financial_memory import MemoryEntry, MemoryKind
from easy_finance.financial_domain.intelligence import (
    DueBatch,
    FinancialIntelligence,
    capital_payload,
    overview_payload,
)
from easy_finance.financial_domain.memory_store import SqliteMemoryStore, classification_rules
from easy_finance.financial_domain.orchestrator import (
    CapitalBatch,
    CapitalQuery,
    FlowBatch,
    FlowQuery,
    FlowRow,
    analyze_capital,
    analyze_flows,
)
from easy_finance.financial_domain.transfer_review import AccountRef, ConfirmedPair

START = date(2025, 3, 1)
DAY = date(2025, 3, 10)
END = date(2025, 3, 11)
T = datetime(2025, 3, 10, 12, tzinfo=UTC)
QUERY = FlowQuery(START, END, "Europe/Moscow")
CAPITAL = CapitalQuery(DAY, timedelta(days=2))
A = AccountRef("tbank", "a")
B = AccountRef("alfa", "a")
OWNED = frozenset({A, B})


def row(
    key,
    amount="100",
    kind=None,
    direction=Direction.OUT,
    account=A,
    code="RUB",
    status=Status.BOOKED,
    **kwargs,
):
    fact = Fact(
        key,
        account.account_id,
        account.provider,
        T,
        D(amount),
        code,
        direction,
        status,
        description="synthetic shop",
        hint=kind,
    )
    return FlowRow(fact, DAY, **kwargs)


def batch(rows, **kwargs):
    defaults = dict(
        query=QUERY,
        rows=tuple(rows),
        expected_ids=tuple(r.fact.id for r in rows),
        currencies=frozenset({"RUB"}),
        source_complete=True,
        receipt_ref="synthetic-receipt",
        owned_accounts=OWNED,
    )
    return FlowBatch(**(defaults | kwargs))


def transfer_rows():
    return (
        row("out", kind=Kind.TRANSFER),
        row("in", kind=Kind.TRANSFER, direction=Direction.IN, account=B),
    )


def test_confirmed_transfer_chain_uses_coverage_totals():
    rows = (
        row("salary", "1000", Kind.SALARY, Direction.IN, income_source="job"),
        row("bonus", "200", Kind.BONUS, Direction.IN),
        row("purchase", "300", Kind.PURCHASE, merchant_id="shop", mcc="1234"),
        row("fee", "20", Kind.FEE),
        row("principal", "50", Kind.DEBT_PRINCIPAL),
        row("draw", "70", Kind.DEBT_DRAW, Direction.IN),
        row("saving", "40", Kind.SAVINGS),
        row("failed", "500", Kind.PURCHASE, status=Status.FAILED),
        *transfer_rows(),
    )
    result = analyze_flows(batch(rows, confirmations=(ConfirmedPair("out", "in", "review"),)))
    assert result.complete and result.periods[0].income == D("1200")
    assert result.periods[0].expense == D("320")
    assert result.periods[0].savings_rate == D("880") / D("1200")
    assert result.missing_income_sources == ("bonus",)
    assert result.income_by_kind[("RUB", income.IncomeKind.BONUS)] == D("200")
    assert sum(result.categories.values()) == D("300")
    assert len(result.merchants) == 1 and result.merchants[0].amount == D("300")
    assert result.audit.amount("RUB", "out", "internal_transfer") == D("100")
    assert len(result.audit.decisions) == len(rows)
    payload = overview_payload(result)
    assert payload["complete"] and payload["currencies"][0]["gross_economic_expense"] == "320"
    assert "synthetic shop" not in json.dumps(payload)


def test_unconfirmed_transfer_refund_and_unknown_status_block_forecast():
    rows = (
        *transfer_rows(),
        row("refund", kind=Kind.REFUND, direction=Direction.IN),
        row("unknown", kind=Kind.SALARY, direction=Direction.IN, status=Status.UNKNOWN),
    )
    report = analyze_flows(batch(rows))
    assert not report.complete and report.audit.review_count == 4
    assert len(report.transfer_candidates) == 1 and not report.confirmed_pairs
    assert report.periods[0].income == report.periods[0].expense == 0
    assert overview_payload(report)["currencies"][0]["economic_surplus"] is None
    assert overview_payload(report)["currencies"][0]["month_projection"] is None


def test_missing_extra_and_unknown_currency_are_visible():
    rows = (row("good", kind=Kind.PURCHASE), row("extra", kind=Kind.PURCHASE, code="USD"))
    result = analyze_flows(batch(rows, expected_ids=("good", "missing")))
    assert result.audit.missing_ids == ("missing",) and result.audit.unexpected_ids == ("extra",)
    assert result.issues == ("currency_inventory_mismatch",)
    assert {p.currency: p.expense for p in result.periods} == {"RUB": D(100), "USD": D(0)}
    assert not result.complete and len(result.merchants) == 1
    assert not analyze_flows(batch((rows[0],), source_complete=False)).complete
    assert analyze_flows(batch(())).complete
    with pytest.raises(ValueError):
        batch((), expected_ids=None)
    with pytest.raises(ValueError):
        analyze_flows(batch((rows[0], rows[0])))


def test_identity_uncertainty_is_visible_and_excluded_from_economic_outputs():
    uncertain = row("uncertain", "500", Kind.PURCHASE, merchant_id="shop", mcc="1234")
    uncertain = replace(uncertain, fact=replace(uncertain.fact, identity_uncertain=True))
    report = analyze_flows(
        batch((row("certain", "100", Kind.PURCHASE, merchant_id="shop"), uncertain))
    )
    assert not report.complete
    assert report.audit.amount("RUB", "out", "purchase") == D("100")
    assert report.audit.decisions[1].reason == "identity_uncertain"
    assert sum(item.amount for item in report.merchants) == D("100")
    payload = overview_payload(report)
    assert payload["currencies"][0]["gross_economic_expense"] == "100"
    assert payload["currencies"][0]["economic_surplus"] is None


def test_identity_uncertain_transfer_cannot_be_confirmed_or_matched():
    outgoing, incoming = transfer_rows()
    outgoing = replace(outgoing, fact=replace(outgoing.fact, identity_uncertain=True))
    report = analyze_flows(batch((outgoing, incoming)))
    assert not report.complete
    assert not report.transfer_candidates and not report.confirmed_pairs
    assert report.audit.review_count == 2


def test_unexpected_peer_cannot_justify_confirmation():
    with pytest.raises(ValueError):
        analyze_flows(
            batch(
                transfer_rows(),
                expected_ids=("out",),
                confirmations=(ConfirmedPair("out", "in", "review"),),
            )
        )


def test_imprecise_transfer_has_explicit_interval_and_review():
    left, right = transfer_rows()
    right = replace(right, fact=replace(right.fact, time_precise=False))
    assert not analyze_flows(batch((left, right))).transfer_candidates
    right = replace(right, time_bounds=(T - timedelta(hours=12), T + timedelta(hours=11)))
    report = analyze_flows(batch((left, right)))
    assert len(report.transfer_candidates) == 1 and not report.transfer_candidates[0].exact_time
    assert analyze_flows(
        batch((left, right), confirmations=(ConfirmedPair("out", "in", "review"),))
    ).complete
    with pytest.raises(ValueError):
        analyze_flows(batch((left, replace(right, time_bounds=(T, T)))))


def test_ambiguous_pairs_can_be_reviewed_but_not_reused():
    left, right = transfer_rows()
    extra = replace(right, fact=replace(right.fact, id="in2"))
    rows = (left, right, extra)
    result = analyze_flows(batch(rows, confirmations=(ConfirmedPair("out", "in", "review"),)))
    assert len(result.transfer_candidates) == 2 and result.audit.review_count == 1
    assert all(not option.mutually_unique for option in result.transfer_candidates)
    with pytest.raises(ValueError):
        analyze_flows(
            batch(
                rows,
                confirmations=(ConfirmedPair("out", "in", "r"), ConfirmedPair("out", "in2", "r")),
            )
        )


def test_recurrence_is_not_confirmed_obligation():
    q = FlowQuery(date(2025, 1, 1), date(2025, 4, 1), QUERY.timezone)
    rows = []
    for i, (month, day) in enumerate(((1, 31), (2, 28), (3, 31))):
        original = row(str(i), "10", Kind.PURCHASE, merchant_id="shop")
        rows.append(
            replace(
                original,
                reporting_date=date(2025, month, day),
                fact=replace(original.fact, occurred_at=datetime(2025, month, day, 12, tzinfo=UTC)),
            )
        )
    report = analyze_flows(batch(rows, query=q))
    assert report.complete and report.recurring_candidates[0].next_estimate == date(2025, 4, 30)
    assert not analyze_flows(
        batch(tuple(replace(r, merchant_id=None) for r in rows), query=q)
    ).recurring_candidates


def capital_batch(**kwargs):
    contract = Contract("loan", "lender", "RUB", DebtType.REVOLVING)
    registry = DebtRegistry(
        [contract],
        [
            ConfirmedAlias(ContractAlias("bank", "x"), "loan", "review"),
            ConfirmedAlias(ContractAlias("bureau", "y"), "loan", "review"),
        ],
    )
    key = registry.resolve(ContractAlias("bank", "x")).id
    snapshot = debt.DebtSnapshot(
        key,
        "RUB",
        DAY,
        DAY,
        "bank",
        debt.Allocation(D("200"), D("190"), D("10"), D(0)),
        D(0),
        D("500"),
    )
    reserve = net_worth.Position(
        "cash", "RUB", net_worth.PositionKind.RESERVE, D("600"), DAY, DAY, "bank"
    )
    defaults = dict(
        query=CAPITAL,
        assets=(reserve,),
        expected_asset_ids=frozenset({"cash"}),
        registry=registry,
        snapshots=(snapshot, replace(snapshot, source_ref="bureau")),
        inventory_complete=True,
        receipt_ref="synthetic-capital",
    )
    return CapitalBatch(**(defaults | kwargs))


def test_registry_debt_and_capital_count_same_contract_once():
    result = analyze_capital(capital_batch())
    assert result.complete and len(result.debts.selected) == 1
    assert result.capital.totals["RUB"].net == D("400")
    assert result.reserve_months("RUB", D("200")) == D(3)
    assert capital_payload(result)["currencies"][0]["net_worth"] == "400"


def test_missing_or_unreconciled_debt_never_produces_complete_capital():
    b = capital_batch()
    for snapshots in (
        (),
        (replace(b.snapshots[0], balance=debt.Allocation(D(200), None, None, None)),),
        (replace(b.snapshots[0], effective_date=START),),
    ):
        report = analyze_capital(replace(b, snapshots=snapshots))
        assert not report.complete and report.reserve_months("RUB", D(100)) is None
        assert capital_payload(report)["currencies"][0]["net_worth"] is None
    assert not analyze_capital(replace(b, inventory_complete=False)).complete
    with pytest.raises(ValueError):
        analyze_capital(replace(b, snapshots=(replace(b.snapshots[0], currency="USD"),)))


def rule_entry():
    return MemoryEntry(
        "rule1",
        "classification:shop",
        MemoryKind.RULE,
        (
            '{"description":"synthetic shop","direction":"out",'
            '"kind":"purchase","category":"groceries","provider":"tbank"}'
        ),
        T,
        "user-review",
    )


def test_memory_persistence_rule_application_and_tombstone(tmp_path):
    path = tmp_path / "memory.sqlite"
    with sqlite3.connect(path) as con:
        store = SqliteMemoryStore(con)
        store.initialize()
        entry = rule_entry()
        assert store.append(entry) and not store.append(entry)
        revised = replace(
            entry, id="rule2", value=None, confirmed_at=T + timedelta(days=1), supersedes=entry.id
        )
        assert store.append(revised)
        with pytest.raises(ValueError):
            store.append(replace(revised, id="fork", confirmed_at=T + timedelta(days=2)))
        with pytest.raises(ValueError):
            store.append(replace(entry, value="different"))
        assert len(store.entries()) == 2
    with sqlite3.connect(path) as con:
        store = SqliteMemoryStore(con)
        r = row("p")
        before = analyze_flows(batch((r,), rules=classification_rules(store.entries(), T)))
        assert before.complete and before.categories[("RUB", "groceries")] == D(100)
        after = analyze_flows(
            batch((r,), rules=classification_rules(store.entries(), T + timedelta(days=1)))
        )
        assert not after.complete and after.periods[0].expense == 0


def test_memory_explicit_initialization_and_transaction_ownership():
    con = sqlite3.connect(":memory:", autocommit=True)
    store = SqliteMemoryStore(con)
    with pytest.raises(sqlite3.OperationalError):
        store.entries()
    store.initialize()
    assert store.append(rule_entry()) and not con.in_transaction
    con.execute("BEGIN")
    with pytest.raises(RuntimeError):
        store.append(rule_entry())
    assert con.in_transaction
    con.execute("ROLLBACK")
    con.close()


def test_memory_rejects_unknown_rule_schema():
    entry = replace(
        rule_entry(), value='{"description":"x","direction":"out","kind":"internal_transfer"}'
    )
    with pytest.raises(ValueError):
        classification_rules((entry,), T)


def test_operation_correction_overrides_general_rule_but_not_confirmed_semantics():
    rule = rule_entry()
    rules = classification_rules((rule,), T)
    purchase = row("purchase", kind=None)
    corrected = analyze_flows(batch(
        (purchase,),
        rules=rules,
        corrections={"purchase": (Category.GIFTS, "correction-1")},
    ))
    assert corrected.categories[("RUB", Category.GIFTS)] == D(100)
    assert not corrected.categories.get(("RUB", Category.GROCERIES))

    salary = row("salary", "100", Kind.SALARY, direction=Direction.IN)
    conflict = analyze_flows(batch(
        (salary,), corrections={"salary": (Category.GIFTS, "correction-2")}
    ))
    assert conflict.income_by_kind[("RUB", income.IncomeKind.SALARY)] == D(100)
    assert "financial_memory_conflict" in conflict.issues
    assert not conflict.categories


def test_operation_correction_can_confirm_an_unresolved_booked_expense():
    unresolved = row("unresolved-expense", kind=None, direction=Direction.OUT)
    unresolved = replace(
        unresolved,
        fact=replace(
            unresolved.fact,
            persisted_category="bank-category",
            user_category="imported-user-category",
            operation_type="debit",
        ),
    )
    original_fact = unresolved.fact
    report = analyze_flows(
        batch((unresolved,), corrections={"unresolved-expense": (Category.GROCERIES, "rev")})
    )

    assert report.audit.amount("RUB", "out", "purchase") == D("100")
    assert report.categories == {("RUB", Category.GROCERIES): D("100")}
    assert not report.issues
    assert unresolved.fact == original_fact


@pytest.mark.parametrize("kind", [Kind.TRANSFER, Kind.DEBT_PRINCIPAL, Kind.REFUND, Kind.TECHNICAL])
def test_operation_correction_cannot_override_reliable_non_purchase_semantics(kind):
    direction = Direction.IN if kind == Kind.REFUND else Direction.OUT
    operation = row("protected", kind=kind, direction=direction)
    report = analyze_flows(
        batch((operation,), corrections={"protected": (Category.GROCERIES, "rev")})
    )

    assert report.audit.amount("RUB", "out", "purchase") == 0
    assert "financial_memory_conflict" in report.issues


@pytest.mark.parametrize(
    "flag,value",
    [("identity_uncertain", True), ("analytics_included", False)],
)
@pytest.mark.parametrize("side", ["out", "in"])
def test_memory_transfer_pair_rejects_uncertain_or_excluded_either_side(flag, value, side):
    outgoing, incoming = transfer_rows()
    target = outgoing if side == "out" else incoming
    target = replace(target, fact=replace(target.fact, **{flag: value}))
    rows = (target, incoming) if side == "out" else (outgoing, target)
    report = analyze_flows(
        batch(rows, confirmed_memory_pairs=(ConfirmedPair("out", "in", "memory-rev"),))
    )

    assert not report.confirmed_pairs
    assert "financial_memory_conflict" in report.issues


def test_memory_transfer_pair_requires_both_accounts_to_be_user_owned():
    outgoing, incoming = transfer_rows()
    report = analyze_flows(
        batch(
            (outgoing, incoming),
            owned_accounts=frozenset({A}),
            confirmed_memory_pairs=(ConfirmedPair("out", "in", "memory-rev"),),
        )
    )
    assert not report.confirmed_pairs
    assert "financial_memory_conflict" in report.issues


def test_all_memory_pairs_in_a_conflicting_group_are_blocked():
    outgoing, incoming = transfer_rows()
    alternate = replace(incoming, fact=replace(incoming.fact, id="in2"))
    report = analyze_flows(
        batch(
            (outgoing, incoming, alternate),
            confirmed_memory_pairs=(
                ConfirmedPair("out", "in", "memory-1"),
                ConfirmedPair("out", "in2", "memory-2"),
            ),
        )
    )
    assert not report.confirmed_pairs
    assert "financial_memory_conflict" in report.issues
    assert report.audit.amount("RUB", "out", "internal_transfer") == 0


def test_memory_transfer_scope_ignores_out_of_scope_legs_but_flags_missing_references():
    outgoing, incoming = transfer_rows()
    pair = ConfirmedPair("out", "in", "memory-rev")

    one_sided = analyze_flows(
        batch(
            (outgoing,), expected_ids=("out",), known_operation_ids=frozenset({"out", "in"}),
            confirmed_memory_pairs=(pair,),
        )
    )
    assert "financial_memory_conflict" not in one_sided.issues
    assert not one_sided.confirmed_pairs

    both_outside = analyze_flows(
        batch(
            (), expected_ids=(), known_operation_ids=frozenset({"out", "in"}),
            confirmed_memory_pairs=(pair,),
        )
    )
    assert "financial_memory_conflict" not in both_outside.issues

    missing = analyze_flows(
        batch(
            (outgoing,), expected_ids=("out",), known_operation_ids=frozenset({"out"}),
            confirmed_memory_pairs=(pair,),
        )
    )
    assert "financial_memory_conflict" in missing.issues


def test_in_scope_pair_is_blocked_by_conflicting_historical_pair():
    outgoing, incoming = transfer_rows()
    second_incoming = replace(incoming, fact=replace(incoming.fact, id="in2"))
    report = analyze_flows(
        batch(
            (outgoing, second_incoming),
            expected_ids=("out", "in2"),
            known_operation_ids=frozenset({"out", "in", "in2"}),
            confirmed_memory_pairs=(
                ConfirmedPair("out", "in", "historical-revision"),
                ConfirmedPair("out", "in2", "current-revision"),
            ),
        )
    )
    assert not report.confirmed_pairs
    assert "financial_memory_conflict" in report.issues


@pytest.mark.parametrize(
    "flag,value,peer_reason",
    [("identity_uncertain", True, "identity_uncertain"),
     ("analytics_included", False, "excluded_by_analytics")],
)
def test_coverage_does_not_count_transfer_with_ineligible_peer(flag, value, peer_reason):
    outgoing, incoming = transfer_rows()
    incoming = replace(incoming, fact=replace(incoming.fact, **{flag: value}))
    events = (
        Event(
            outgoing.fact, Kind.INTERNAL_TRANSFER, evidence="confirmed_transfer_pair",
            paired_id="in",
        ),
        Event(
            incoming.fact, Kind.INTERNAL_TRANSFER, evidence="confirmed_transfer_pair",
            paired_id="out",
        ),
    )
    result = coverage.audit(events, expected_ids=("out", "in"))
    assert result.amount("RUB", "out", "internal_transfer") == 0
    assert {decision.reason for decision in result.decisions} >= {
        "invalid_transfer", peer_reason
    }


def test_memory_transfer_confirmation_cannot_double_confirm_existing_pair():
    rows = transfer_rows()
    report = analyze_flows(batch(
        rows,
        confirmations=(ConfirmedPair("out", "in", "existing-review"),),
        confirmed_memory_pairs=(ConfirmedPair("out", "in", "memory-revision"),),
    ))
    assert len(report.confirmed_pairs) == 1
    assert "financial_memory_conflict" in report.issues
    assert all(
        decision.reason == "internal_transfer" for decision in report.audit.decisions
    )


class Reader:
    def __init__(self, flows, capital):
        self.flows = flows
        self.capital_batch = capital

    def load_flows(self, queries):
        return tuple(self.flows[q] for q in queries)

    def load_capital(self, query):
        return self.capital_batch

    def load_dues(self, query):
        return DueBatch(
            query,
            (recurring.ConfirmedDue("due", "RUB", D(20), DAY, "confirmed"),),
            True,
            "due-receipt",
        )


def test_read_only_api_chain_and_compare():
    q2 = FlowQuery(date(2025, 2, 1), date(2025, 2, 11), QUERY.timezone)
    original = row("previous", "50", Kind.PURCHASE)
    prior = replace(
        original,
        reporting_date=q2.start,
        fact=replace(original.fact, occurred_at=datetime(2025, 2, 1, 12, tzinfo=UTC)),
    )
    now = batch(
        (
            row("salary", "1000", Kind.SALARY, Direction.IN, income_source="job"),
            row("purchase", "100", Kind.PURCHASE),
        ),
        commitments=(income.IncomeCommitment("job", "RUB", D(800), START, None, "confirmed"),),
    )
    reader = Reader({QUERY: now, q2: batch((prior,), query=q2)}, capital_batch())
    with sqlite3.connect(":memory:") as con:
        store = SqliteMemoryStore(con)
        store.initialize()
        store.append(rule_entry())
        api = FinancialIntelligence(reader, store)
        overview = api.overview(QUERY)
        assert api.compare(QUERY, q2)["RUB"].expense_change == D(1)
        assert api.capital(CAPITAL).complete
        assert api.confirmed_dues(QUERY).rows[0].amount == D(20)
        assert api.memory_at(T)[(MemoryKind.RULE, "classification:shop")].id == "rule1"
        assert overview.committed["RUB"] == D(800)
        results = api.debt_scenarios(
            (ScenarioDebt("loan", "RUB", D(190), D("0.12"), D(20)),), D(100), quantum=D(".01")
        )
        assert results[Strategy.AVALANCHE].settled
        assert len(store.entries()) == 1
        with pytest.raises(ValueError):
            api.compare(QUERY, QUERY)
        reader.flows[QUERY] = reader.flows[q2]
        with pytest.raises(ValueError):
            api.overview(QUERY)


def test_reporting_timezone_and_no_fabricated_date():
    original = row("p", kind=Kind.PURCHASE)
    shifted = replace(
        original, fact=replace(original.fact, occurred_at=datetime(2025, 3, 9, 22, tzinfo=UTC))
    )
    assert analyze_flows(batch((shifted,))).complete
    with pytest.raises(ValueError):
        analyze_flows(batch((shifted,), query=replace(QUERY, timezone="UTC")))
    with pytest.raises(ValueError):
        analyze_flows(batch((replace(original, reporting_date=END),)))


def test_memory_duplicate_json_key_rejected():
    entry = replace(
        rule_entry(),
        value='{"description":"x","description":"y","direction":"out","kind":"purchase"}',
    )
    with pytest.raises(ValueError):
        classification_rules((entry,), T)


def test_two_store_connections_reject_stale_revision(tmp_path):
    path = tmp_path / "memory.sqlite"
    con_a, con_b = sqlite3.connect(path), sqlite3.connect(path)
    try:
        a, b = SqliteMemoryStore(con_a), SqliteMemoryStore(con_b)
        a.initialize()
        original = rule_entry()
        a.append(original)
        newer = replace(
            original, id="v2", confirmed_at=T + timedelta(days=1), supersedes=original.id
        )
        b.append(newer)
        with pytest.raises(ValueError):
            a.append(replace(newer, id="v3", confirmed_at=T + timedelta(days=2)))
        assert len(a.entries()) == len(b.entries()) == 2
    finally:
        con_a.close()
        con_b.close()

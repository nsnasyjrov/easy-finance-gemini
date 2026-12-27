from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from easy_finance.financial_domain.budget import (
    Period,
    budget_remaining,
    expense_change,
    month_projection,
)
from easy_finance.financial_domain.debt_strategy import ScenarioDebt, Strategy, simulate
from easy_finance.financial_domain.financial_memory import MemoryEntry, MemoryKind, memory_at
from easy_finance.financial_domain.income import (
    IncomeCommitment,
    IncomeKind,
    IncomeReceipt,
    committed_monthly,
    income_totals,
)
from easy_finance.financial_domain.net_worth import (
    Position,
    PositionKind,
    capital_view,
    reserve_months,
)
from easy_finance.financial_domain.recurring import PaymentObservation, monthly_candidates

DAY = date(2025, 3, 10)
START = date(2025, 3, 1)
NOW = datetime(2025, 3, 10, tzinfo=UTC)
RECEIPT = IncomeReceipt("r", "job", DAY, "RUB", D("1000"), IncomeKind.SALARY)
COMMIT = IncomeCommitment("job", "RUB", D("800"), START, None, "confirmed")
RESERVE = Position("cash", "RUB", PositionKind.RESERVE, D("600"), DAY, DAY, "source")
DEBT = Position("debt", "RUB", PositionKind.LIABILITY, D("200"), DAY, DAY, "source")
PERIOD = Period(START, DAY, "RUB", D("1000"), D("300"), True)
MEM = MemoryEntry("v1", "policy", MemoryKind.RULE, "initial", NOW, "confirmed")
LOAN = ScenarioDebt("loan", "RUB", D("100"), D("0.12"), D("20"))


def test_income_receipts_and_commitments_independent():
    bonus = replace(RECEIPT, event_id="b", kind=IncomeKind.BONUS)
    totals = income_totals([RECEIPT, bonus], START, DAY + timedelta(days=1))
    assert totals == {("RUB", IncomeKind.SALARY): D("1000"), ("RUB", IncomeKind.BONUS): D("1000")}
    assert committed_monthly([COMMIT], DAY) == {"RUB": D("800")}
    assert income_totals([RECEIPT], START, DAY) == {}
    assert committed_monthly([COMMIT], START - timedelta(days=1)) == {}


def test_income_invalid_and_overlap():
    with pytest.raises(ValueError):
        income_totals([RECEIPT, RECEIPT], START, DAY)
    with pytest.raises(ValueError):
        committed_monthly([COMMIT, replace(COMMIT, monthly_net=D("900"))], DAY)
    with pytest.raises(ValueError):
        replace(RECEIPT, amount=D("NaN"))


def test_capital_and_reserve():
    other = replace(RESERVE, id="invest", kind=PositionKind.OTHER_ASSET, amount=D("500"))
    usd = replace(other, id="usd", currency="USD")
    view = capital_view(
        [RESERVE, DEBT, other, usd], DAY, timedelta(0), frozenset({"cash", "debt", "invest", "usd"})
    )
    assert view.complete and view.totals["RUB"].net == D("900")
    assert view.totals["USD"].net == D("500")
    assert reserve_months(view, "RUB", D("200")) == D(3)
    assert reserve_months(view, "RUB", D(0)) is None


def test_capital_stale_conflicting_and_missing():
    old = replace(DEBT, effective=START)
    view = capital_view(
        [RESERVE, replace(RESERVE, amount=D("5")), old],
        DAY,
        timedelta(1),
        frozenset({"cash", "debt", "missing"}),
    )
    assert (
        not view.complete
        and view.conflicts == ("cash",)
        and view.stale == ("debt",)
        and view.missing == ("missing",)
    )
    assert reserve_months(view, "RUB", D(10)) is None
    assert not capital_view([RESERVE], DAY, timedelta(1)).complete


def test_future_observation_not_visible():
    later = replace(RESERVE, effective=DAY, observed=DAY + timedelta(1), amount=D("999"))
    assert capital_view([RESERVE, later], DAY, timedelta(0), frozenset({"cash"})).totals[
        "RUB"
    ].reserve == D("600")


def test_memory_revision_and_tombstone():
    revised = replace(
        MEM, id="v2", value="updated", confirmed_at=NOW + timedelta(1), supersedes="v1"
    )
    removed = replace(
        revised, id="v3", value=None, confirmed_at=NOW + timedelta(2), supersedes="v2"
    )
    assert memory_at([removed, revised, MEM], NOW)[(MemoryKind.RULE, "policy")] == MEM
    assert (
        memory_at([removed, revised, MEM], NOW + timedelta(1))[(MemoryKind.RULE, "policy")]
        == revised
    )
    assert memory_at([removed, revised, MEM], NOW + timedelta(2)) == {}


def test_memory_fork_rejected():
    left = replace(MEM, id="v2", confirmed_at=NOW + timedelta(1), supersedes="v1")
    right = replace(left, id="v3", confirmed_at=NOW + timedelta(2))
    with pytest.raises(ValueError):
        memory_at([MEM, left, right], NOW + timedelta(3))


def test_recurring_month_end():
    rows = [
        PaymentObservation(str(i), "merchant", "RUB", paid, D("10"))
        for i, paid in enumerate([date(2025, 1, 31), date(2025, 2, 28), date(2025, 3, 31)])
    ]
    result = monthly_candidates(rows, date(2025, 4, 1))
    assert len(result) == 1 and result[0].next_estimate == date(2025, 4, 30)
    assert monthly_candidates(rows, date(2025, 5, 1)) == ()
    assert monthly_candidates(rows, date(2025, 3, 1)) == ()
    assert monthly_candidates(rows + [replace(rows[0], event_id="another")], date(2025, 4, 1)) == ()


def test_budget_comparable_and_projection():
    prior = replace(PERIOD, start=date(2025, 2, 1), end=date(2025, 2, 10), expense=D("200"))
    assert expense_change(PERIOD, prior) == D("0.5")
    assert PERIOD.savings_rate == D("0.7")
    assert budget_remaining(D("500"), PERIOD) == D("200")
    assert month_projection(PERIOD) == D("300") * D(31) / D(9)
    assert month_projection(replace(PERIOD, complete=False)) is None
    assert replace(PERIOD, income=D(0)).savings_rate is None
    with pytest.raises(ValueError):
        expense_change(PERIOD, replace(prior, end=date(2025, 3, 1)))


def test_debt_scenario_conservation():
    result = simulate([LOAN], D("30"), Strategy.AVALANCHE, quantum=D("0.01"))
    assert result.settled and result.months == 4
    assert result.paid == LOAN.principal + result.interest
    assert result.remaining == 0


def test_debt_strategy_comparison_and_insufficient_budget():
    rows = [LOAN, replace(LOAN, id="high", principal=D("400"), annual_rate=D("0.6"))]
    a = simulate(rows, D("80"), Strategy.AVALANCHE, quantum=D("0.01"))
    s = simulate(rows, D("80"), Strategy.SNOWBALL, quantum=D("0.01"))
    assert a.settled and s.settled and a.interest <= s.interest
    with pytest.raises(ValueError):
        simulate(rows, D("30"), Strategy.AVALANCHE, quantum=D("0.01"))
    partial = simulate(rows, D("80"), Strategy.AVALANCHE, quantum=D("0.01"), max_months=1)
    assert not partial.settled and partial.remaining == D("500") + partial.interest - partial.paid


def test_synthetic_planning_chain():
    observed = income_totals([RECEIPT], START, DAY + timedelta(1))[("RUB", IncomeKind.SALARY)]
    period = replace(PERIOD, income=observed, end=DAY + timedelta(1))
    view = capital_view([RESERVE, DEBT], DAY, timedelta(0), frozenset({"cash", "debt"}))
    essential = D("200")
    available = committed_monthly([COMMIT], DAY)["RUB"] - essential
    assert period.savings_rate == D("0.7") and view.totals["RUB"].net == D("400")
    assert reserve_months(view, "RUB", essential) == D(3)
    assert simulate([LOAN], available, Strategy.AVALANCHE, quantum=D("0.01")).settled


def test_history_growth_and_confirmed_dues():
    from easy_finance.financial_domain.budget import growth_observation
    from easy_finance.financial_domain.income import monthly_history
    from easy_finance.financial_domain.recurring import ConfirmedDue, upcoming_dues

    assert monthly_history([RECEIPT], START, DAY + timedelta(1)) == {
        ("job", "RUB", START): D("1000")
    }
    prior = replace(
        PERIOD, start=date(2025, 2, 1), end=date(2025, 2, 10), income=D("800"), expense=D("200")
    )
    growth = growth_observation(PERIOD, prior)
    assert growth.income_change == D("0.25") and growth.expense_change == D("0.5")
    due = ConfirmedDue("due", "RUB", D("10"), DAY, "confirmed")
    assert upcoming_dues([due], START, DAY) == ()
    assert upcoming_dues([due], START, DAY + timedelta(1)) == (due,)
    with pytest.raises(ValueError):
        upcoming_dues([due, due], START, DAY + timedelta(1))

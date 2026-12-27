from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

from easy_finance.financial_domain.debt import (
    Allocation,
    DebtPayment,
    DebtSnapshot,
    debt_view,
    reconcile_payments,
)

DAY = date(2025, 1, 2)
EARLIER = date(2025, 1, 1)
LATER = date(2025, 1, 3)
BALANCE = Allocation(D("120"), D("110"), D("10"), D("0"))
SNAPSHOT = DebtSnapshot("contract-a", "RUB", DAY, DAY, "source-a", BALANCE, D("0"), D("100"))
PAYMENT = DebtPayment("payment-a", "contract-a", "RUB", DAY, BALANCE)


def test_allocation_missing_and_mismatch():
    assert BALANCE.reconciled
    assert not Allocation(D("120"), D("110"), None, D("0")).reconciled
    assert Allocation(D("120"), D("130"), D("0"), D("0")).residual == D("-10")
    with pytest.raises(ValueError):
        Allocation(D("NaN"), None, None, None)


def test_latest_once_no_future_knowledge():
    older = replace(
        SNAPSHOT, effective_date=EARLIER, balance=Allocation(D("0"), D("0"), D("0"), D("0"))
    )
    future = replace(SNAPSHOT, observed_date=LATER, balance=Allocation(D("200"), None, None, None))
    view = debt_view([older, SNAPSHOT, replace(SNAPSHOT, source_ref="source-b"), future], DAY)
    assert view.totals == (("RUB", D("120")),)
    assert len(view.selected) == 1
    assert SNAPSHOT.utilization == D("1.1")


def test_same_day_disagreement_and_currency_conflict():
    for other in (
        replace(SNAPSHOT, balance=Allocation(D("200"), None, None, None)),
        replace(SNAPSHOT, currency="USD"),
    ):
        view = debt_view([SNAPSHOT, other], DAY)
        assert view.conflicts == ("contract-a",)
        assert view.totals == ()


def test_zero_open_and_missing_components():
    zero = replace(SNAPSHOT, balance=Allocation(D("0"), None, None, None), credit_limit=D("0"))
    view = debt_view([zero], DAY)
    assert view.totals == (("RUB", D("0")),)
    assert not view.selected[0].closed
    assert view.incomplete_contracts == ("contract-a",)
    assert zero.utilization is None


def test_currency_separation_and_closed_nonzero():
    other = replace(SNAPSHOT, contract_id="contract-b", currency="USD", closed=True)
    view = debt_view([SNAPSHOT, other], DAY)
    assert view.totals == (("RUB", D("120")), ("USD", D("120")))
    assert view.incomplete_contracts == ("contract-b",)


def test_payment_reconciliation_and_duplicate_guard():
    assert reconcile_payments([PAYMENT], "contract-a", "RUB", EARLIER, DAY, BALANCE).reconciled
    diff = reconcile_payments(
        [PAYMENT], "contract-a", "RUB", EARLIER, DAY, Allocation(D("0"), D("0"), D("0"), D("0"))
    )
    assert diff.total_difference == D("120")
    assert diff.interest_difference == D("10")
    assert not diff.reconciled
    with pytest.raises(ValueError):
        reconcile_payments([PAYMENT, PAYMENT], "contract-a", "RUB", EARLIER, DAY, BALANCE)


def test_missing_components_and_wrong_scope():
    missing = replace(PAYMENT, allocation=Allocation(D("120"), None, None, None))
    assert (
        reconcile_payments(
            [missing], "contract-a", "RUB", EARLIER, DAY, BALANCE
        ).principal_difference
        is None
    )
    with pytest.raises(ValueError):
        reconcile_payments([PAYMENT], "contract-a", "USD", EARLIER, DAY, BALANCE)


def test_offsetting_row_errors_do_not_pass():
    first = replace(PAYMENT, allocation=Allocation(D("60"), D("60"), D("10"), D("0")))
    second = replace(
        PAYMENT, event_id="payment-b", allocation=Allocation(D("60"), D("50"), D("0"), D("0"))
    )
    result = reconcile_payments([first, second], "contract-a", "RUB", EARLIER, DAY, BALANCE)
    assert (
        result.total_difference
        == result.principal_difference
        == result.interest_difference
        == D("0")
    )
    assert result.unreconciled_rows == 2
    assert not result.reconciled

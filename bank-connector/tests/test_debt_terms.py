from datetime import date
from decimal import Decimal as D

from easy_finance.financial_domain.debt_terms import (
    DebtTerm,
    DebtTermObservation,
    DebtTermsHistory,
)


def test_nominal_rate_and_effective_cost_are_separate_confirmed_histories():
    nominal = DebtTermObservation(
        "contract-1",
        DebtTerm.NOMINAL_ANNUAL_RATE,
        D("0.185"),
        date(2026, 10, 1),
        date(2026, 12, 1),
        "synthetic:nominal",
        True,
    )
    psk = DebtTermObservation(
        "contract-1",
        DebtTerm.EFFECTIVE_COST,
        D("0.247"),
        date(2026, 10, 2),
        date(2026, 12, 1),
        "synthetic:psk",
        True,
    )
    history = DebtTermsHistory((nominal, psk))

    assert history.select("contract-1", DebtTerm.NOMINAL_ANNUAL_RATE, date(2026, 12, 1)).value == D(
        "0.185"
    )
    assert history.select("contract-1", DebtTerm.EFFECTIVE_COST, date(2026, 12, 1)).value == D(
        "0.247"
    )
    assert len(history.observations) == 2


def test_same_term_and_effective_date_conflict_retains_both_evidence_refs():
    history = DebtTermsHistory(
        (
            DebtTermObservation(
                "contract-1",
                DebtTerm.NOMINAL_ANNUAL_RATE,
                D("0.18"),
                date(2026, 10, 1),
                date(2026, 12, 1),
                "synthetic:one",
                True,
            ),
            DebtTermObservation(
                "contract-1",
                DebtTerm.NOMINAL_ANNUAL_RATE,
                D("0.19"),
                date(2026, 10, 1),
                date(2026, 12, 2),
                "synthetic:two",
                True,
            ),
        )
    )

    selected = history.select("contract-1", DebtTerm.NOMINAL_ANNUAL_RATE, date(2026, 12, 2))
    assert selected.conflict
    assert selected.value is None
    assert selected.evidence_refs == ("synthetic:one", "synthetic:two")

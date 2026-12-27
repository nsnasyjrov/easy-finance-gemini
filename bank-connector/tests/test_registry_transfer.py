from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from easy_finance.financial_domain.debt_registry import (
    ConfirmedAlias,
    Contract,
    ContractAlias,
    DebtRegistry,
    DebtType,
)
from easy_finance.financial_domain.transfer_review import (
    AccountRef,
    ConfirmedPair,
    TransferLeg,
    candidates,
    validate_confirmations,
)

A = Contract("a", "lender", "RUB", DebtType.REVOLVING)
B = Contract("b", "lender", "RUB", DebtType.INSTALLMENT)
X = ContractAlias("bank", "123")
Y = ContractAlias("bureau", "123")
T = datetime(2025, 1, 1, 12, tzinfo=UTC)
LEFT = AccountRef("bank-a", "1")
RIGHT = AccountRef("bank-b", "1")
OWNED = frozenset({LEFT, RIGHT})
OUT = TransferLeg("out", LEFT, Decimal("100"), "RUB", True, T, T)
IN = TransferLeg("in", RIGHT, Decimal("100"), "RUB", False, T, T)


def test_scoped_alias_and_explicit_link():
    registry = DebtRegistry(
        [A, B], [ConfirmedAlias(X, "a", "review-1"), ConfirmedAlias(Y, "a", "review-2")]
    )
    assert registry.resolve(X) == registry.resolve(Y) == A
    assert registry.resolve(ContractAlias("other", "123")) is None
    assert registry.contracts == (A, B)
    assert {link.evidence_ref for link in registry.links} == {"review-1", "review-2"}


def test_same_external_id_different_sources_can_be_distinct():
    registry = DebtRegistry([A, B], [ConfirmedAlias(X, "a", "r"), ConfirmedAlias(Y, "b", "r")])
    assert registry.resolve(X) != registry.resolve(Y)


def test_alias_conflict_and_unknown_rejected():
    with pytest.raises(ValueError):
        DebtRegistry([A, B], [ConfirmedAlias(X, "a", "r"), ConfirmedAlias(X, "b", "r")])
    with pytest.raises(ValueError):
        DebtRegistry([A], [ConfirmedAlias(Y, "b", "r")])
    with pytest.raises(ValueError):
        DebtRegistry([A], [ConfirmedAlias(X, "a", " ")])
    with pytest.raises(ValueError):
        DebtRegistry([A, A], [])


def test_cross_bank_same_account_number():
    result = candidates([OUT, IN], OWNED)
    assert len(result) == 1 and result[0].mutually_unique and result[0].exact_time
    assert validate_confirmations(result, [ConfirmedPair("out", "in", "review")])
    assert validate_confirmations(result, []) == ()


def test_no_match_wrong_currency_owner_amount_or_account():
    for other in (
        replace(IN, currency="USD"),
        replace(IN, amount=Decimal("101")),
        replace(IN, account=LEFT),
        replace(IN, account=AccountRef("other", "1")),
    ):
        assert candidates([OUT, other], OWNED) == ()


def test_day_precision_and_ambiguity():
    day = replace(IN, earliest=T - timedelta(hours=12), latest=T + timedelta(hours=11, minutes=59))
    other = replace(IN, event_id="in2")
    result = candidates([OUT, day, other], OWNED)
    assert len(result) == 2 and not any(item.mutually_unique for item in result)
    assert not result[0].exact_time
    assert len(validate_confirmations(result, [ConfirmedPair("out", "in", "review")])) == 1
    with pytest.raises(ValueError):
        validate_confirmations(
            result, [ConfirmedPair("out", "in", "r"), ConfirmedPair("out", "in2", "r")]
        )


def test_time_window_and_duplicate_identity():
    late = replace(IN, earliest=T + timedelta(minutes=6), latest=T + timedelta(minutes=6))
    assert candidates([OUT, late], OWNED) == ()
    with pytest.raises(ValueError):
        candidates([OUT, OUT], OWNED)
    with pytest.raises(ValueError):
        candidates([OUT, IN], OWNED, timedelta(seconds=-1))


def test_invalid_confirmation_and_input():
    result = candidates([OUT, IN], OWNED)
    for pair in (ConfirmedPair("in", "out", "r"), ConfirmedPair("out", "in", "")):
        with pytest.raises(ValueError):
            validate_confirmations(result, [pair])
    with pytest.raises(ValueError):
        replace(OUT, amount=Decimal("NaN"))
    with pytest.raises(ValueError):
        replace(OUT, earliest=T.replace(tzinfo=None))


def test_dst_fold_uses_absolute_time():
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("America/New_York")
    early = datetime(2025, 11, 2, 1, 30, tzinfo=tz, fold=0)
    late = early.replace(fold=1)
    left = replace(OUT, earliest=early, latest=early)
    right = replace(IN, earliest=late, latest=late)
    assert candidates([left, right], OWNED) == ()

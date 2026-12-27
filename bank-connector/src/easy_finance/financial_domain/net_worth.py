"""Point-in-time capital with explicit completeness and liquidity."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum

from ._validation import ZERO, currency, identity, money


class PositionKind(StrEnum):
    RESERVE = "reserve"
    OTHER_ASSET = "other_asset"
    LIABILITY = "liability"


@dataclass(frozen=True, slots=True)
class Position:
    id: str
    currency: str
    kind: PositionKind
    amount: Decimal
    effective: date
    observed: date
    evidence_ref: str

    def __post_init__(self) -> None:
        identity(self.id)
        identity(self.evidence_ref)
        currency(self.currency)
        money(self.amount)
        if not isinstance(self.kind, PositionKind) or self.effective > self.observed:
            raise ValueError("invalid position evidence")


@dataclass(frozen=True, slots=True)
class Capital:
    assets: Decimal
    liabilities: Decimal
    reserve: Decimal

    @property
    def net(self) -> Decimal:
        return self.assets - self.liabilities


@dataclass(frozen=True, slots=True)
class CapitalView:
    totals: dict[str, Capital]
    missing: tuple[str, ...]
    conflicts: tuple[str, ...]
    stale: tuple[str, ...]
    inventory_supplied: bool

    @property
    def complete(self) -> bool:
        return self.inventory_supplied and not (self.missing or self.conflicts or self.stale)


def capital_view(
    rows: Iterable[Position],
    as_of: date,
    max_age: timedelta,
    expected_ids: frozenset[str] | None = None,
) -> CapitalView:
    if max_age < timedelta(0):
        raise ValueError("invalid freshness window")
    grouped: dict[str, list[Position]] = defaultdict(list)
    for row in rows:
        if row.observed <= as_of:
            grouped[row.id].append(row)
    missing = (expected_ids or frozenset()) - grouped.keys()
    conflicts: list[str] = []
    stale: list[str] = []
    totals: dict[str, Capital] = {}
    for key, group in sorted(grouped.items()):
        if expected_ids is not None and key not in expected_ids:
            conflicts.append(key)
            continue
        latest = max(row.effective for row in group)
        current = [row for row in group if row.effective == latest]
        if (
            len({(row.currency, row.kind) for row in group}) != 1
            or len({row.amount for row in current}) != 1
        ):
            conflicts.append(key)
            continue
        if as_of - latest > max_age:
            stale.append(key)
            continue
        row = current[0]
        total = totals.get(row.currency, Capital(ZERO, ZERO, ZERO))
        totals[row.currency] = Capital(
            total.assets + (row.amount if row.kind != PositionKind.LIABILITY else ZERO),
            total.liabilities + (row.amount if row.kind == PositionKind.LIABILITY else ZERO),
            total.reserve + (row.amount if row.kind == PositionKind.RESERVE else ZERO),
        )
    return CapitalView(
        totals, tuple(sorted(missing)), tuple(conflicts), tuple(stale), expected_ids is not None
    )


def reserve_months(view: CapitalView, code: str, monthly_essential: Decimal) -> Decimal | None:
    money(monthly_essential)
    currency(code)
    if not view.complete or monthly_essential == ZERO or code not in view.totals:
        return None
    return view.totals[code].reserve / monthly_essential

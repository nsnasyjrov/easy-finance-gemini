"""Read-only merchant evidence aggregation; never infers an economic event."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from easy_finance.financial_domain.engine import Direction, Fact, Status, normalize


@dataclass(frozen=True, slots=True)
class MerchantObservation:
    fact: Fact
    mcc: str | None


@dataclass(frozen=True, slots=True)
class MerchantProfile:
    provider: str
    description_key: str
    currency: str
    count: int
    amount: Decimal
    mcc_counts: tuple[tuple[str, int], ...]
    category_counts: tuple[tuple[str, int], ...]

    @property
    def mixed_evidence(self) -> bool:
        return len(self.mcc_counts) > 1 or len(self.category_counts) > 1


def build_registry(observations: Iterable[MerchantObservation]) -> tuple[MerchantProfile, ...]:
    """Group caller-selected merchant candidates, not confirmed purchases.

    Adapters must exclude counterparties, cash, fees, and other financial
    movements before calling. No aliases, fuzzy matches or cross-bank merges.
    Exact amounts are reported per currency; duplicates fail closed.
    """
    groups: dict[tuple[str, str, str], list[MerchantObservation]] = defaultdict(list)
    seen: set[str] = set()
    for observation in observations:
        fact = observation.fact
        if fact.id in seen:
            raise ValueError("duplicate observation identity")
        seen.add(fact.id)
        key = normalize(fact.description)
        if (
            fact.status != Status.BOOKED
            or fact.direction != Direction.OUT
            or fact.amount <= 0
            or not key
        ):
            continue
        groups[(fact.provider, key, fact.currency)].append(observation)
    profiles = []
    for (provider, key, currency), group in groups.items():
        profiles.append(
            MerchantProfile(
                provider=provider,
                description_key=key,
                currency=currency,
                count=len(group),
                amount=sum((item.fact.amount for item in group), Decimal(0)),
                mcc_counts=tuple(sorted(Counter(item.mcc or "unknown" for item in group).items())),
                category_counts=tuple(
                    sorted(
                        Counter(
                            normalize(item.fact.bank_category) or "unknown" for item in group
                        ).items()
                    )
                ),
            )
        )
    return tuple(
        sorted(
            profiles,
            key=lambda p: (-p.count, p.provider, p.description_key, p.currency),
        )
    )

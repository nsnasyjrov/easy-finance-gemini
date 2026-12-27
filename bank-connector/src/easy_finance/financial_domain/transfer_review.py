"""Cross-source transfer review. Candidates are not economic classifications."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class AccountRef:
    provider: str
    account_id: str

    def __post_init__(self) -> None:
        if not self.provider.strip() or not self.account_id.strip():
            raise ValueError("source-scoped account identity required")


@dataclass(frozen=True)
class TransferLeg:
    event_id: str
    account: AccountRef
    amount: Decimal
    currency: str
    outgoing: bool
    earliest: datetime
    latest: datetime

    def __post_init__(self) -> None:
        if not self.event_id.strip() or type(self.outgoing) is not bool:
            raise ValueError("explicit identity and direction required")
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite() or self.amount <= 0:
            raise ValueError("positive finite Decimal required")
        if (
            len(self.currency) != 3
            or not self.currency.isascii()
            or not self.currency.isalpha()
            or not self.currency.isupper()
        ):
            raise ValueError("explicit currency required")
        if self.earliest.utcoffset() is None or self.latest.utcoffset() is None:
            raise ValueError("valid aware time interval required")
        object.__setattr__(self, "earliest", self.earliest.astimezone(UTC))
        object.__setattr__(self, "latest", self.latest.astimezone(UTC))
        if self.earliest > self.latest:
            raise ValueError("reversed time interval")


@dataclass(frozen=True, order=True)
class Candidate:
    outgoing_id: str
    incoming_id: str
    exact_time: bool
    mutually_unique: bool


def candidates(
    legs: Iterable[TransferLeg], owned: frozenset[AccountRef], gap: timedelta = timedelta(minutes=5)
) -> tuple[Candidate, ...]:
    """Input is booked, positive, unresolved transfer legs only.

    Closed timestamp intervals represent source precision. Day-only observations
    may create review candidates but never become exact-time matches.
    """
    if gap < timedelta(0):
        raise ValueError("negative matching window")
    groups: dict[tuple[str, Decimal], list[TransferLeg]] = defaultdict(list)
    seen: set[str] = set()
    for leg in legs:
        if leg.event_id in seen:
            raise ValueError("duplicate canonical event identity")
        seen.add(leg.event_id)
        if leg.account in owned:
            groups[(leg.currency, leg.amount)].append(leg)
    edges: list[tuple[str, str, bool]] = []
    degrees: dict[str, int] = defaultdict(int)
    for group in groups.values():
        incoming = [leg for leg in group if not leg.outgoing]
        for left in (leg for leg in group if leg.outgoing):
            for right in incoming:
                if left.account == right.account:
                    continue
                distance = max(
                    timedelta(0), left.earliest - right.latest, right.earliest - left.latest
                )
                if distance <= gap:
                    exact = left.earliest == left.latest and right.earliest == right.latest
                    edges.append((left.event_id, right.event_id, exact))
                    degrees[left.event_id] += 1
                    degrees[right.event_id] += 1
    return tuple(
        sorted(Candidate(a, b, exact, degrees[a] == degrees[b] == 1) for a, b, exact in edges)
    )


@dataclass(frozen=True)
class ConfirmedPair:
    outgoing_id: str
    incoming_id: str
    evidence_ref: str


def validate_confirmations(
    options: Iterable[Candidate], confirmations: Iterable[ConfirmedPair]
) -> tuple[ConfirmedPair, ...]:
    """Validate explicitly reviewed pairs against a freshly computed candidate set."""
    available = {(item.outgoing_id, item.incoming_id) for item in options}
    used: set[str] = set()
    result: list[ConfirmedPair] = []
    for pair in confirmations:
        if (pair.outgoing_id, pair.incoming_id) not in available or not pair.evidence_ref.strip():
            raise ValueError("candidate and confirmation evidence required")
        if (
            pair.outgoing_id == pair.incoming_id
            or pair.outgoing_id in used
            or pair.incoming_id in used
        ):
            raise ValueError("transfer leg already used")
        used.update((pair.outgoing_id, pair.incoming_id))
        result.append(pair)
    return tuple(sorted(result, key=lambda pair: (pair.outgoing_id, pair.incoming_id)))

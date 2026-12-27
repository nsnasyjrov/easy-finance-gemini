"""Conservative, bank-neutral classification and transfer matching."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum


class Direction(StrEnum):
    IN = "in"
    OUT = "out"
    UNKNOWN = "unknown"


class Status(StrEnum):
    BOOKED = "booked"
    FAILED = "failed"
    PENDING = "pending"
    UNKNOWN = "unknown"


class Kind(StrEnum):
    PURCHASE = "purchase"
    SALARY = "salary"
    BONUS = "bonus"
    FAMILY_SUPPORT = "family_support"
    OTHER_INCOME = "other_income"
    CASHBACK = "cashback"
    INTEREST_INCOME = "interest_income"
    REFUND = "refund"
    TRANSFER = "unresolved_transfer"
    TRANSFER_CANDIDATE = "transfer_candidate"
    INTERNAL_TRANSFER = "internal_transfer"
    SAVINGS = "savings"
    INVESTMENT = "investment"
    DEBT_PRINCIPAL = "debt_principal"
    DEBT_DRAW = "debt_draw"
    PERSONAL_LOAN_RECEIVED = "personal_loan_received"
    PERSONAL_LOAN_REPAID = "personal_loan_repaid"
    PERSONAL_LOAN_ISSUED = "personal_loan_issued"
    PERSONAL_LOAN_COLLECTED = "personal_loan_collected"
    INTEREST_EXPENSE = "interest_expense"
    FEE = "fee"
    CASH = "cash_movement"
    TECHNICAL = "technical"
    UNRESOLVED = "unresolved"
    NOT_BOOKED = "not_booked"


class Category(StrEnum):
    GROCERIES = "groceries"
    FOOD_AWAY = "food_away"
    HOUSING = "housing"
    TRANSPORT = "transport"
    HEALTH = "health"
    EDUCATION = "education"
    TECH = "technology"
    CLOTHING = "clothing"
    SUBSCRIPTIONS = "subscriptions"
    ENTERTAINMENT = "entertainment"
    SPORT = "sport"
    TRAVEL = "travel"
    GIFTS = "gifts"
    TELECOM = "telecom"
    TAXES_FEES = "taxes_fees"
    OTHER = "other"


def normalize(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


@dataclass(frozen=True, slots=True)
class Fact:
    """Canonical amount is a nonnegative Decimal in the account currency.

    Adapter must supply account-currency amount and true direction, never infer
    a missing currency/status or fabricate time. Day-only facts use
    time_precise=False and cannot participate in automatic transfer matching.
    """

    id: str
    account_id: str
    provider: str
    occurred_at: datetime
    amount: Decimal
    currency: str
    direction: Direction
    status: Status
    description: str = ""
    bank_category: str = ""
    persisted_category: str | None = None
    user_category: str | None = None
    operation_type: str | None = None
    source_status: str | None = None
    time_precise: bool = True
    hint: Kind | None = None
    identity_uncertain: bool = False
    analytics_included: bool | None = None

    @property
    def default_category(self) -> str:
        """Allowlisted source default category (legacy field: bank_category)."""
        return self.bank_category

    def __post_init__(self) -> None:
        if not self.id or not self.account_id or not self.provider:
            raise ValueError("identity is required")
        if not isinstance(self.amount, Decimal) or not self.amount.is_finite():
            raise ValueError("amount must be a finite Decimal")
        if self.amount < 0:
            raise ValueError("amount must be nonnegative; direction is separate")
        if len(self.currency) != 3 or not self.currency.isascii():
            raise ValueError("explicit currency required")
        if not self.currency.isalpha() or self.currency != self.currency.upper():
            raise ValueError("currency must be an uppercase ISO-style code")
        if not isinstance(self.direction, Direction) or not isinstance(self.status, Status):
            raise ValueError("explicit typed direction and status required")
        if self.hint is not None and not isinstance(self.hint, Kind):
            raise ValueError("typed semantic hint required")
        for value in (
            self.persisted_category,
            self.user_category,
            self.operation_type,
            self.source_status,
        ):
            if value is not None and not isinstance(value, str):
                raise ValueError("classification source fields must be strings")
        if type(self.identity_uncertain) is not bool:
            raise ValueError("identity uncertainty must be explicit")
        if self.analytics_included is not None and type(self.analytics_included) is not bool:
            raise ValueError("analytics inclusion must be explicit")
        if self.occurred_at.utcoffset() is None:
            raise ValueError("timezone-aware timestamp required")


@dataclass(frozen=True, slots=True)
class Rule:
    """Explicit, confirmed exact-description rule; provider scope is optional."""

    id: str
    description: str
    direction: Direction
    kind: Kind
    category: Category | None = None
    provider: str | None = None
    income_source: str | None = None

    def matches(self, fact: Fact) -> bool:
        return bool(normalize(self.description)) and (
            normalize(self.description) == normalize(fact.description)
            and self.direction == fact.direction
            and (self.provider is None or self.provider == fact.provider)
        )


@dataclass(frozen=True, slots=True)
class Event:
    fact: Fact
    kind: Kind
    category: Category | None = None
    evidence: str = ""
    paired_id: str | None = None


_INCOME = frozenset(
    {
        Kind.SALARY,
        Kind.BONUS,
        Kind.FAMILY_SUPPORT,
        Kind.OTHER_INCOME,
        Kind.CASHBACK,
        Kind.INTEREST_INCOME,
    }
)
_OUT_ONLY = frozenset(
    {
        Kind.PURCHASE,
        Kind.FEE,
        Kind.INTEREST_EXPENSE,
        Kind.DEBT_PRINCIPAL,
        Kind.PERSONAL_LOAN_REPAID,
        Kind.PERSONAL_LOAN_ISSUED,
    }
)
_IN_ONLY = _INCOME | {
    Kind.REFUND,
    Kind.DEBT_DRAW,
    Kind.PERSONAL_LOAN_RECEIVED,
    Kind.PERSONAL_LOAN_COLLECTED,
}

# Category labels are source-scoped hints, never sufficient for income or debt.
_TBANK = {
    "супермаркеты": Category.GROCERIES,
    "фастфуд": Category.FOOD_AWAY,
    "рестораны": Category.FOOD_AWAY,
    "такси": Category.TRANSPORT,
    "транспорт": Category.TRANSPORT,
    "местный транспорт": Category.TRANSPORT,
    "самокаты": Category.TRANSPORT,
    "заправки": Category.TRANSPORT,
    "аптеки": Category.HEALTH,
    "медицина": Category.HEALTH,
    "мобильная связь": Category.TELECOM,
    "связь": Category.TELECOM,
    "интернет": Category.TELECOM,
    "образование": Category.EDUCATION,
    "одежда и обувь": Category.CLOTHING,
    "гаджеты и техника": Category.TECH,
    "спорттовары": Category.SPORT,
    "тренировки": Category.SPORT,
    "развлечения": Category.ENTERTAINMENT,
}
_ALPHA = {
    "продукты": Category.GROCERIES,
    "фастфуд": Category.FOOD_AWAY,
    "кафе и рестораны": Category.FOOD_AWAY,
    "транспорт": Category.TRANSPORT,
    "аптеки": Category.HEALTH,
    "медицинские услуги": Category.HEALTH,
    "связь, интернет и тв": Category.TELECOM,
    "одежда и обувь": Category.CLOTHING,
    "техника": Category.TECH,
    "азс": Category.TRANSPORT,
}
_SBER = {
    "супермаркеты": Category.GROCERIES,
    "рестораны и кафе": Category.FOOD_AWAY,
    "транспорт": Category.TRANSPORT,
}
_CATEGORIES: Mapping[str, Mapping[str, Category]] = {
    "tbank": _TBANK,
    "alfa": _ALPHA,
    "sber": _SBER,
}
_TRANSFER_LABELS = {
    "переводы",
    "перевод сбп",
    "перевод на карту",
    "перевод с карты",
    "перевод с карты другого банка",
    "пополнения",
    "эл. кошельки и переводы",
}


def _event(
    fact: Fact,
    kind: Kind,
    category: Category | None,
    evidence: str,
) -> Event:
    if (
        (kind in _IN_ONLY and fact.direction != Direction.IN)
        or (kind in _OUT_ONLY and fact.direction != Direction.OUT)
        or kind in {Kind.INTERNAL_TRANSFER, Kind.TRANSFER_CANDIDATE, Kind.NOT_BOOKED}
    ):
        return Event(fact, Kind.UNRESOLVED, evidence="invalid_semantic_hint")
    if kind == Kind.PURCHASE:
        category = category or Category.OTHER
    else:
        category = None
    return Event(fact, kind, category, evidence)


def classify(fact: Fact, rules: Sequence[Rule] = ()) -> Event:
    if fact.status != Status.BOOKED:
        return Event(fact, Kind.NOT_BOOKED, evidence="status_not_booked")
    if fact.amount == 0:
        return Event(fact, Kind.TECHNICAL, evidence="zero_amount")
    if fact.direction == Direction.UNKNOWN:
        return Event(fact, Kind.UNRESOLVED, evidence="unknown_direction")
    # Verified adapter semantics outrank merchant/category rules. No hints
    # should be created from unverified text or an analytics-inclusion flag.
    if fact.hint is not None:
        return _event(fact, fact.hint, None, "adapter_semantics")
    matching = [rule for rule in rules if rule.matches(fact)]
    if matching:
        if len({(rule.kind, rule.category) for rule in matching}) != 1:
            return Event(fact, Kind.UNRESOLVED, evidence="conflicting_rules")
        rule = min(matching, key=lambda item: item.id)
        return _event(fact, rule.kind, rule.category, "confirmed_rule:" + rule.id)
    label = normalize(fact.bank_category)
    if label in _TRANSFER_LABELS:
        return Event(fact, Kind.TRANSFER, evidence="transfer_label")
    if label in {"наличные", "выдача наличных"}:
        return Event(fact, Kind.CASH, evidence="cash_label")
    category = _CATEGORIES.get(fact.provider, {}).get(label)
    if category is not None and fact.direction == Direction.OUT:
        return Event(fact, Kind.PURCHASE, category, "source_category")
    return Event(fact, Kind.UNRESOLVED, evidence="insufficient_evidence")


def match_transfers(
    events: Sequence[Event],
    *,
    owned_accounts: frozenset[str],
    max_gap: timedelta = timedelta(minutes=5),
) -> tuple[Event, ...]:
    """Suggest pairs of transfer candidates, mutually unique on both sides.

    Both account IDs must be verified as owned. Exact same-currency amounts
    only; no inference for fees, FX, day-only timestamps or split transfers.
    """
    if max_gap < timedelta(0):
        raise ValueError("negative matching window")
    if len({event.fact.id for event in events}) != len(events):
        raise ValueError("duplicate event identity")
    by_amount: dict[tuple[str, Decimal], list[Event]] = defaultdict(list)
    for event in events:
        fact = event.fact
        if (
            event.kind == Kind.TRANSFER
            and fact.status == Status.BOOKED
            and fact.amount > 0
            and fact.time_precise
            and fact.account_id in owned_accounts
            and fact.direction in {Direction.IN, Direction.OUT}
        ):
            by_amount[(fact.currency, fact.amount)].append(event)
    candidates: dict[str, list[str]] = defaultdict(list)
    for group in by_amount.values():
        incoming = [event for event in group if event.fact.direction == Direction.IN]
        outgoing = [event for event in group if event.fact.direction == Direction.OUT]
        for left in outgoing:
            for right in incoming:
                if (
                    left.fact.account_id != right.fact.account_id
                    and abs(left.fact.occurred_at - right.fact.occurred_at) <= max_gap
                ):
                    candidates[left.fact.id].append(right.fact.id)
                    candidates[right.fact.id].append(left.fact.id)
    paired: dict[str, str] = {}
    for key, values in candidates.items():
        if len(values) == 1 and candidates[values[0]] == [key]:
            paired[key] = values[0]
    return tuple(
        replace(
            event,
            kind=Kind.TRANSFER_CANDIDATE,
            evidence="unique_transfer_candidate",
            paired_id=paired[event.fact.id],
        )
        if event.fact.id in paired
        else event
        for event in events
    )


def confirm_transfer_pairs(
    events: Sequence[Event],
    confirmed_pairs: Iterable[tuple[str, str]],
) -> tuple[Event, ...]:
    """Promote explicitly reviewed candidate pairs; never infer confirmation."""
    by_id = {event.fact.id: event for event in events}
    if len(by_id) != len(events):
        raise ValueError("duplicate event identity")
    confirmed: set[str] = set()
    for left_id, right_id in confirmed_pairs:
        left, right = by_id.get(left_id), by_id.get(right_id)
        if (
            left is None
            or right is None
            or left_id == right_id
            or left_id in confirmed
            or right_id in confirmed
            or left.kind != Kind.TRANSFER_CANDIDATE
            or right.kind != Kind.TRANSFER_CANDIDATE
            or left.paired_id != right_id
            or right.paired_id != left_id
        ):
            raise ValueError("not a unique reciprocal candidate pair")
        confirmed.update((left_id, right_id))
    return tuple(
        replace(event, kind=Kind.INTERNAL_TRANSFER, evidence="confirmed_transfer_pair")
        if event.fact.id in confirmed
        else event
        for event in events
    )


@dataclass(frozen=True, slots=True)
class CurrencySummary:
    currency: str
    purchase_expense: Decimal
    financial_expense: Decimal
    income: Decimal
    refunds_unallocated: Decimal
    unresolved_in: Decimal
    unresolved_out: Decimal
    counts: Mapping[Kind, int]
    income_by_kind: Mapping[Kind, Decimal]
    personal_loan_flows: Mapping[Kind, Decimal]


def _total(group: Sequence[Event], kinds: frozenset[Kind], direction: Direction) -> Decimal:
    return sum(
        (
            event.fact.amount
            for event in group
            if event.kind in kinds
            and event.fact.direction == direction
            and event.fact.status == Status.BOOKED
        ),
        Decimal(0),
    )


def summarize(events: Iterable[Event]) -> tuple[CurrencySummary, ...]:
    """Per-currency preliminary totals; refunds are not silently netted."""
    groups: dict[str, list[Event]] = defaultdict(list)
    ids: set[str] = set()
    for event in events:
        if event.fact.id in ids:
            raise ValueError("duplicate event identity")
        ids.add(event.fact.id)
        groups[event.fact.currency].append(event)
    result: list[CurrencySummary] = []
    for currency, group in sorted(groups.items()):
        unresolved = frozenset({Kind.UNRESOLVED, Kind.TRANSFER, Kind.TRANSFER_CANDIDATE})
        result.append(
            CurrencySummary(
                currency=currency,
                purchase_expense=_total(group, frozenset({Kind.PURCHASE}), Direction.OUT),
                financial_expense=_total(
                    group,
                    frozenset({Kind.FEE, Kind.INTEREST_EXPENSE}),
                    Direction.OUT,
                ),
                income=_total(group, _INCOME, Direction.IN),
                refunds_unallocated=_total(group, frozenset({Kind.REFUND}), Direction.IN),
                unresolved_in=_total(group, unresolved, Direction.IN),
                unresolved_out=_total(group, unresolved, Direction.OUT),
                counts=dict(Counter(event.kind for event in group)),
                income_by_kind={
                    kind: _total(group, frozenset({kind}), Direction.IN) for kind in sorted(_INCOME)
                },
                personal_loan_flows={
                    kind: _total(group, frozenset({kind}), direction)
                    for kind, direction in (
                        (Kind.PERSONAL_LOAN_RECEIVED, Direction.IN),
                        (Kind.PERSONAL_LOAN_REPAID, Direction.OUT),
                        (Kind.PERSONAL_LOAN_ISSUED, Direction.OUT),
                        (Kind.PERSONAL_LOAN_COLLECTED, Direction.IN),
                    )
                },
            )
        )
    return tuple(result)

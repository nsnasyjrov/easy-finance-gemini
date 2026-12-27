"""Append-only confirmed knowledge history, without storage side effects."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from ._validation import identity


class MemoryKind(StrEnum):
    RULE = "rule"
    CORRECTION = "correction"
    FACT = "fact"
    INCOME_SOURCE = "income_source"
    TRANSFER_CONFIRMATION = "transfer_confirmation"
    GOAL = "goal"
    PROFILE = "profile"
    DECISION = "decision"


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    id: str
    key: str
    kind: MemoryKind
    value: str | None
    confirmed_at: datetime
    evidence_ref: str
    supersedes: str | None = None

    def __post_init__(self) -> None:
        identity(self.id)
        identity(self.key)
        identity(self.evidence_ref)
        if not isinstance(self.kind, MemoryKind) or self.confirmed_at.utcoffset() is None:
            raise ValueError("typed kind and aware confirmation time required")


def memory_at(
    entries: Iterable[MemoryEntry], as_of: datetime
) -> dict[tuple[MemoryKind, str], MemoryEntry]:
    return {
        key: row for key, row in memory_heads(entries, as_of).items() if row.value is not None
    }


def memory_heads(
    entries: Iterable[MemoryEntry], as_of: datetime
) -> dict[tuple[MemoryKind, str], MemoryEntry]:
    """Return current revisions including tombstones for optimistic writes."""
    if as_of.utcoffset() is None:
        raise ValueError("aware as-of required")
    seen: set[str] = set()
    heads: dict[tuple[MemoryKind, str], MemoryEntry] = {}
    for row in sorted(entries, key=lambda x: (x.confirmed_at.timestamp(), x.id)):
        if row.id in seen:
            raise ValueError("duplicate memory ID")
        seen.add(row.id)
        if row.confirmed_at.timestamp() > as_of.timestamp():
            continue
        key = (row.kind, row.key)
        old = heads.get(key)
        if row.supersedes != (old.id if old else None):
            raise ValueError("broken or competing revision")
        if old is not None and row.confirmed_at.timestamp() <= old.confirmed_at.timestamp():
            raise ValueError("revision must follow prior confirmation")
        heads[key] = row
    return heads

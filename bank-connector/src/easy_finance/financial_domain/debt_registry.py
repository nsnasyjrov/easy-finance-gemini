"""Explicit contract identity; never merge obligations by amount or name."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


class DebtType(StrEnum):
    INSTALLMENT = "installment"
    REVOLVING = "revolving"
    PERSONAL = "personal"
    OTHER = "other"


@dataclass(frozen=True, order=True)
class ContractAlias:
    source: str
    external_id: str

    def __post_init__(self) -> None:
        if not self.source.strip() or not self.external_id.strip():
            raise ValueError("explicit source and external identity required")


@dataclass(frozen=True)
class Contract:
    id: str
    creditor_id: str
    currency: str
    kind: DebtType

    def __post_init__(self) -> None:
        if not self.id.strip() or not self.creditor_id.strip():
            raise ValueError("contract and creditor identity required")
        if (
            len(self.currency) != 3
            or not self.currency.isascii()
            or not self.currency.isalpha()
            or not self.currency.isupper()
        ):
            raise ValueError("explicit currency required")
        if not isinstance(self.kind, DebtType):
            raise ValueError("typed debt kind required")


@dataclass(frozen=True)
class ConfirmedAlias:
    alias: ContractAlias
    contract_id: str
    evidence_ref: str


class DebtRegistry:
    """Immutable-by-interface lookup built from confirmed source associations."""

    def __init__(self, contracts: Iterable[Contract], aliases: Iterable[ConfirmedAlias]) -> None:
        self._contracts: dict[str, Contract] = {}
        self._aliases: dict[ContractAlias, str] = {}
        for contract in contracts:
            if contract.id in self._contracts:
                raise ValueError("duplicate canonical contract")
            self._contracts[contract.id] = contract
        links: set[ConfirmedAlias] = set()
        for link in aliases:
            if link.contract_id not in self._contracts or not link.evidence_ref.strip():
                raise ValueError("unknown contract or missing confirmation evidence")
            previous = self._aliases.get(link.alias)
            if previous is not None and previous != link.contract_id:
                raise ValueError("conflicting contract alias")
            self._aliases[link.alias] = link.contract_id
            links.add(link)
        self._links = tuple(sorted(links, key=lambda x: (x.alias, x.contract_id, x.evidence_ref)))

    def resolve(self, alias: ContractAlias) -> Contract | None:
        key = self._aliases.get(alias)
        return self._contracts[key] if key is not None else None

    @property
    def links(self) -> tuple[ConfirmedAlias, ...]:
        return self._links

    @property
    def contracts(self) -> tuple[Contract, ...]:
        return tuple(self._contracts[key] for key in sorted(self._contracts))

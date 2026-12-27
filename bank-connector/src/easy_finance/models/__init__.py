"""Bank-neutral domain models."""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any
from uuid import uuid4

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator


def _decimal_from_safe_value(value: Any) -> Decimal:
    if isinstance(value, float):
        raise ValueError("money must not be supplied as float")
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("money must be finite")
    return amount


Money = Annotated[Decimal, BeforeValidator(_decimal_from_safe_value)]


class Direction(StrEnum):
    IN = "in"
    OUT = "out"
    UNKNOWN = "unknown"


class InstitutionId(StrEnum):
    UNKNOWN = "unknown"
    TBANK = "tbank"
    ALFA = "alfa"
    SBER = "sber"


class SessionStatus(StrEnum):
    AUTHENTICATED = "authenticated"
    EXPIRED = "expired"
    MISSING = "missing"
    UNKNOWN = "unknown"


class ConnectionStatus(StrEnum):
    CONNECTED = "connected"
    NEEDS_AUTH = "needs_auth"
    UNKNOWN = "unknown"


class BaseDomainModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BankConnection(BaseDomainModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    provider: str
    display_name: str
    status: ConnectionStatus = ConnectionStatus.UNKNOWN
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class BankAccount(BaseDomainModel):
    id: str
    connection_id: str
    institution_id: InstitutionId = InstitutionId.UNKNOWN
    name: str
    account_type: str
    currency: str
    account_number_masked: str | None = None

    @field_validator("account_number_masked", mode="before")
    @classmethod
    def ensure_number_is_masked(cls, value: Any) -> Any:
        if not value:
            return value
        digits = "".join(character for character in str(value) if character.isdigit())
        if len(digits) > 4:
            return f"••••{digits[-4:]}"
        return str(value)

    @model_validator(mode="before")
    @classmethod
    def mask_bank_account_number(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values
        data = dict(values)
        raw_number = data.pop("bank_account_number", None)
        if raw_number and not data.get("account_number_masked"):
            digits = "".join(character for character in str(raw_number) if character.isdigit())
            data["account_number_masked"] = f"••••{digits[-4:]}" if digits else None
        return data

    @property
    def masked_account_number(self) -> str | None:
        return self.account_number_masked


class BalanceSnapshot(BaseDomainModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    account_id: str
    amount: Money
    currency: str
    as_of: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TransactionCategory(BaseDomainModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    name: str
    parent: str | None = None


class Transaction(BaseDomainModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    bank_operation_id: str | None = None
    account_id: str
    occurred_at: datetime
    amount: Money
    currency: str
    direction: Direction
    category: TransactionCategory | None = None
    description: str | None = None
    status: str = "booked"
    is_internal_transfer: bool = False
    imported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class SyncResult(BaseDomainModel):
    status: str
    accounts_synced: int = 0
    transactions_synced: int = 0
    message: str | None = None


__all__ = [
    "BankAccount",
    "BankConnection",
    "BalanceSnapshot",
    "ConnectionStatus",
    "Direction",
    "Money",
    "SessionStatus",
    "SyncResult",
    "Transaction",
    "TransactionCategory",
]

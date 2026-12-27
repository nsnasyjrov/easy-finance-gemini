"""Provider contract shared by bank integrations."""

from datetime import datetime
from typing import Protocol

from easy_finance.models import BalanceSnapshot, BankAccount, SessionStatus, SyncResult, Transaction


class BankProvider(Protocol):
    def authenticate(self) -> SessionStatus: ...

    def check_session(self) -> SessionStatus: ...

    def get_accounts(self) -> list[BankAccount]: ...

    def get_balances(self) -> list[BalanceSnapshot]: ...

    def get_transactions(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> list[Transaction]: ...

    def sync(self, days: int = 30) -> SyncResult: ...

    def logout(self) -> None: ...

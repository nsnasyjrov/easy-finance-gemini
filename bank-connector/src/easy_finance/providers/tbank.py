"""T-Bank retail provider boundary; live reads are intentionally disabled."""

from datetime import datetime

from easy_finance.models import BalanceSnapshot, BankAccount, SessionStatus, SyncResult, Transaction


class LiveSyncUnavailable(RuntimeError):
    """Raised when no supported retail read API is configured."""


class TBankRetailProvider:
    """Manual-auth provider scaffold without private endpoint access."""

    def authenticate(self) -> SessionStatus:
        from easy_finance.auth.browser import open_manual_login

        open_manual_login()
        return self.check_session()

    def check_session(self) -> SessionStatus:
        from easy_finance.auth.browser import local_profile_status

        return local_profile_status()

    def get_accounts(self) -> list[BankAccount]:
        raise LiveSyncUnavailable("No officially supported personal-account read API is configured")

    def get_balances(self) -> list[BalanceSnapshot]:
        raise LiveSyncUnavailable("No officially supported personal-account read API is configured")

    def get_transactions(
        self, start: datetime | None = None, end: datetime | None = None
    ) -> list[Transaction]:
        raise LiveSyncUnavailable("No officially supported personal-account read API is configured")

    def sync(self, days: int = 30) -> SyncResult:
        raise LiveSyncUnavailable("Live sync is disabled; import an official statement CSV instead")

    def logout(self) -> None:
        from easy_finance.auth.browser import delete_local_profile

        delete_local_profile()

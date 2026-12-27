import pytest

from easy_finance.providers.tbank import LiveSyncUnavailable, TBankRetailProvider


def test_retail_provider_fails_closed_for_account_reads() -> None:
    provider = TBankRetailProvider()

    with pytest.raises(LiveSyncUnavailable, match="officially supported"):
        provider.get_accounts()


def test_retail_provider_fails_closed_for_sync() -> None:
    provider = TBankRetailProvider()

    with pytest.raises(LiveSyncUnavailable):
        provider.sync(days=30)

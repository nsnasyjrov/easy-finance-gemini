"""Keep every test isolated from the owner's configured financial data path."""

import pytest


@pytest.fixture(autouse=True)
def isolate_easy_finance_paths(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path / "easy-finance-test-data"))
    monkeypatch.delenv("EASY_FINANCE_DB_PATH", raising=False)

from typer.testing import CliRunner

from easy_finance import cli
from easy_finance.cli import app
from easy_finance.storage.repository import SQLiteRepository


def test_accounts_register_creates_local_historical_account(tmp_path, monkeypatch) -> None:
    database = tmp_path / "finance.sqlite3"
    monkeypatch.setattr(cli, "database_path", lambda: database)

    result = CliRunner().invoke(
        app,
        [
            "accounts",
            "register",
            "--institution",
            "sber",
            "--name",
            "Synthetic savings",
            "--account-type",
            "deposit",
            "--currency",
            "RUB",
            "--account-last4",
            "1234",
        ],
    )

    assert result.exit_code == 0
    assert "sber" in result.stdout
    assert "1234" not in result.stdout
    accounts = SQLiteRepository(database).list_accounts()
    assert len(accounts) == 1
    assert accounts[0]["institution_id"] == "sber"
    assert accounts[0]["connection_id"] == "statement-import"
    assert accounts[0]["account_number_masked"] == "••••1234"


def test_accounts_register_rejects_unknown_institution(tmp_path, monkeypatch) -> None:
    database = tmp_path / "finance.sqlite3"
    monkeypatch.setattr(cli, "database_path", lambda: database)

    result = CliRunner().invoke(
        app,
        [
            "accounts",
            "register",
            "--institution",
            "unknown",
            "--name",
            "Synthetic account",
            "--account-type",
            "debit",
            "--currency",
            "RUB",
        ],
    )

    assert result.exit_code != 0
    assert not database.exists()

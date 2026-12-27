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


def test_accounts_priority_types_reports_stored_types_read_only(tmp_path, monkeypatch) -> None:
    import json

    database = tmp_path / "finance.sqlite3"
    repository = SQLiteRepository(database)
    with repository._connect() as db:
        for identifier, name, account_type in (
            ("synthetic-base", "Example Daily", "DEBIT"),
            ("synthetic-alt", "Example Credit", "DEBIT"),
            ("synthetic-other", "Other", "SAVINGS"),
        ):
            db.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                (identifier, "synthetic", "tbank", name, account_type, "RUB",
                 "••••5678", "2026-12-25T00:00:00+00:00"),
            )
    monkeypatch.setattr(cli, "database_path", lambda: database)

    result = CliRunner().invoke(app, ["accounts", "priority-types"])

    assert result.exit_code == 0
    report = {entry["key"]: entry for entry in json.loads(result.stdout)}
    assert report["b"]["exact_matches"] == 0
    assert report["b"]["types_for_name_and_currency"] == {"DEBIT": 1}
    assert report["k"]["types_for_name_and_currency"] == {"DEBIT": 1}
    assert "synthetic-base" not in result.stdout
    assert "5678" not in result.stdout
    assert "SAVINGS" not in result.stdout

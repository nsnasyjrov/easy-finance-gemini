import json
from datetime import UTC, datetime

from typer.testing import CliRunner

from easy_finance.cli import app
from easy_finance.models import BankAccount, InstitutionId
from easy_finance.security.paths import browser_profile_dir
from easy_finance.storage.repository import SQLiteRepository


def _register_import_account(data_dir, account_id: str = "acct-test") -> None:
    SQLiteRepository(data_dir / "finance.sqlite3").register_account(
        BankAccount(
            id=account_id,
            connection_id="synthetic-import",
            institution_id=InstitutionId.TBANK,
            name="Synthetic",
            account_type="debit",
            currency="RUB",
        )
    )


def test_import_then_list_uses_local_sqlite_only(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    _register_import_account(tmp_path)
    statement = tmp_path / "statement.csv"
    statement.write_text(
        "date,amount,currency,description\n2026-11-02,-55.25,RUB,Coffee\n",
        encoding="utf-8",
    )
    runner = CliRunner()

    imported = runner.invoke(app, ["import", str(statement), "--account-id", "acct-test"])
    listed = runner.invoke(app, ["transactions", "list", "--days", "5000"])

    assert imported.exit_code == 0
    assert "Imported 1 transaction" in imported.stdout
    assert listed.exit_code == 0
    assert "Coffee" in listed.stdout
    assert "-55.25" in listed.stdout


def test_import_dry_run_does_not_create_or_change_sqlite(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    statement = tmp_path / "statement.csv"
    statement.write_text(
        "date,amount,currency,description\n2026-11-02,-55.25,RUB,Coffee\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(app, ["import", str(statement), "--dry-run"])

    assert result.exit_code == 2
    assert '"total": 1' in result.stdout
    assert '"conflict": 1' in result.stdout
    assert not (tmp_path / "finance.sqlite3").exists()


def test_import_conflict_details_are_local_dry_run_only(tmp_path, monkeypatch) -> None:
    from easy_finance.storage.repository import SQLiteRepository

    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    statement = tmp_path / "statement.csv"
    statement.write_text(
        "Имя счёта;Дата операции;Сумма операции;Валюта операции;Валюта счёта;"
        "Статус;Описание;MCC;Категория по-умолчанию;Ваша категория;"
        "Бонусы (включая кэшбэк);Учёт в аналитике\n"
        "Daily;01.12.2025 12:20:51;-10,00;RUB;RUB;OK;Market;5411;Groceries;Food;0,00;Да\n",
        encoding="utf-8-sig",
    )
    mapping = tmp_path / "account-map.json"
    mapping.write_text('{"Daily":"acct-1"}', encoding="utf-8")
    database = SQLiteRepository(tmp_path / "finance.sqlite3")
    _register_import_account(tmp_path, "acct-1")
    with database._connect() as connection, connection:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             category, description, status, is_internal_transfer, imported_at)
            VALUES ('local-1', 'local-1', 'acct-1', '2025-12-01T09:20:51+00:00',
                    '-10', 'RUB', 'out', 'Groceries', 'Other', 'booked', 0,
                    '2026-12-06T00:00:00+00:00')"""
        )

    result = CliRunner().invoke(
        app,
        [
            "import",
            str(statement),
            "--dry-run",
            "--account-map",
            str(mapping),
            "--conflict-details",
        ],
    )

    assert result.exit_code == 2
    output = json.loads(result.stdout)
    assert output["conflicts"][0]["source_row"] == 2
    assert output["conflicts"][0]["candidates"][0]["fields"]
    assert database.count_transactions() == 1
    with database._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM historical_imports").fetchone()[0] == 0


def test_import_cli_preserves_selected_uncertain_rows_only_in_dry_run(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    _register_import_account(tmp_path, "acct-uncertain")
    statement = tmp_path / "uncertain.csv"
    statement.write_text(
        "account name,date,posting date,amount,currency,status,description\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-02T00:00:00,-10.00,RUB,booked,Same operation\n"
        "Synthetic,2026-12-01T10:00:00,2026-12-03T00:00:00,-10.00,RUB,booked,Same operation\n",
        encoding="utf-8",
    )
    mapping = tmp_path / "account-map.json"
    mapping.write_text('{"Synthetic":"acct-uncertain"}', encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "import", str(statement), "--dry-run", "--account-map", str(mapping),
            "--preserve-uncertain-duplicate-rows", "2,3",
        ],
    )

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert output["counts"]["new"] == 2
    assert output["counts"]["identity_uncertain"] == 2
    assert output["can_apply"] is True
    assert SQLiteRepository(tmp_path / "finance.sqlite3", read_only=True).count_transactions() == 0


def test_sync_persists_capture_callback_without_network(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    from easy_finance.services.tbank_capture import TBankCapture

    automation_modes: list[bool] = []
    authorization_policies: list[str] = []

    def fake_capture(*, on_capture, **kwargs):
        automation_modes.append(kwargs["automated"])
        authorization_policies.append(kwargs["authorization_policy"].value)
        capture = TBankCapture()
        capture.accounts_status.status = "success"
        capture.operations_status.status = "success"
        capture.accounts_data_received_at = datetime.now(UTC)
        capture.operations_data_received_at = datetime.now(UTC)
        on_capture(capture)
        return {"capture_stopped": False}

    monkeypatch.setattr("easy_finance.services.tbank_capture.capture_with_browser", fake_capture)

    result = CliRunner().invoke(app, ["sync"])

    assert result.exit_code == 0
    output = json.loads(result.stdout)
    assert output["status"] == "success"
    assert output["operations_received_this_sync"] == 0
    assert output["operations_in_database"] == 0
    assert CliRunner().invoke(app, ["sync-status"]).exit_code == 0
    manual = CliRunner().invoke(app, ["sync", "--manual"])
    assert manual.exit_code == 0
    assert automation_modes == [True, True]
    assert authorization_policies == ["existing_session_only", "bounded_interactive_wait"]


def test_mcp_cli_dispatches_to_stdio_server(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    opened: list[object] = []
    monkeypatch.setattr(
        "easy_finance.services.mcp_server.serve_stdio",
        lambda path: opened.append(path),
    )

    result = CliRunner().invoke(app, ["mcp"])

    assert result.exit_code == 0
    assert opened
    assert opened[0].name == "finance.sqlite3"


def test_desktop_cli_detaches_windowless_launcher(monkeypatch) -> None:
    import sys
    from pathlib import Path

    launched: list[list[str]] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda path: path.name == "easy-finance-desktop.exe",
    )
    monkeypatch.setattr(
        "easy_finance.cli.subprocess.Popen",
        lambda args, **_kwargs: launched.append(args),
    )

    result = CliRunner().invoke(app, ["desktop"])

    assert result.exit_code == 0
    assert launched and launched[0][0].endswith("easy-finance-desktop.exe")


def test_doctor_reports_unknown_session_and_not_ready(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))

    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 0
    report = json.loads(result.stdout)
    assert report["session_status"] == "missing"
    assert report["connector_ready"] is False


def test_export_json_contains_imported_transactions(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    _register_import_account(tmp_path)
    statement = tmp_path / "statement.csv"
    statement.write_text(
        "date,amount,currency,description\n2026-11-02,1500,RUB,Salary\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    assert runner.invoke(
        app, ["import", str(statement), "--account-id", "acct-test"]
    ).exit_code == 0

    exported = runner.invoke(app, ["export", "--format", "json"])

    assert exported.exit_code == 0
    data = json.loads(exported.stdout)
    assert data[0]["description"] == "Salary"
    assert data[0]["amount"] == "1500"


def test_transactions_period_filters_accept_timezone_aware_iso_values(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    result = CliRunner().invoke(
        app,
        [
            "transactions",
            "list",
            "--from",
            "2026-12-01T00:00:00+03:00",
            "--to",
            "2026-12-02T00:00:00+03:00",
        ],
    )
    assert result.exit_code == 0
    assert result.stdout.strip() == "[]"


def test_accounts_and_balances_commands_work_from_imported_data(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    _register_import_account(tmp_path, "daily")
    statement = tmp_path / "statement.csv"
    statement.write_text("date,amount,currency\n2026-11-02,10,RUB\n", encoding="utf-8")
    runner = CliRunner()
    imported = runner.invoke(app, ["import", str(statement), "--account-id", "daily"])

    accounts = runner.invoke(app, ["accounts", "list"])
    balances = runner.invoke(app, ["balances", "show"])

    assert imported.exit_code == 0
    assert accounts.exit_code == 0
    assert '"id": "daily"' in accounts.stdout
    assert balances.exit_code == 0
    assert "No balance snapshots" in balances.stdout


def test_logout_refuses_unowned_profile_without_removing_it(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    profile = browser_profile_dir()
    profile.mkdir()
    foreign_data = profile / "existing-data"
    foreign_data.write_text("preserve", encoding="utf-8")

    result = CliRunner().invoke(app, ["auth", "logout"])

    assert result.exit_code == 2
    assert "ownership could not be verified" in result.output
    assert foreign_data.read_text(encoding="utf-8") == "preserve"


def test_capture_command_prints_synthetic_summary_without_browser(tmp_path, monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    expected = {
        "captured_at": "2026-12-03T10:00:00+00:00",
        "accounts": {"status": "success", "items": []},
        "balances": {"status": "success"},
        "operations": {
            "status": "success",
            "received_count": 0,
            "period_from_received_rows": None,
            "history_completeness": "unknown",
            "income_totals": [],
            "expense_totals": [],
            "excluded_from_totals": 0,
        },
        "capture_stopped": False,
        "stop_reason": None,
    }
    monkeypatch.setattr(tbank_capture, "capture_with_browser", lambda **_kwargs: expected)

    result = CliRunner().invoke(app, ["capture"])

    assert result.exit_code == 0
    assert '"received_count": 0' in result.output
    data_directory = tmp_path / "easy-finance-test-data"
    assert (data_directory / "desktop-sync-state.json").is_file()
    assert not (data_directory / "finance.sqlite3").exists()


def test_capture_anonymous_mode_is_forwarded_without_live_capture(monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    expected = {"mode": "anonymous", "authorization_form_visible": True}
    received = {}

    def fake_capture(**kwargs):
        received.update(kwargs)
        return expected

    monkeypatch.setattr(tbank_capture, "capture_with_browser", fake_capture)
    result = CliRunner().invoke(app, ["capture", "--anonymous"])

    assert result.exit_code == 0
    assert received["anonymous"] is True
    assert expected["mode"] in result.output


def test_capture_schema_only_passes_mode_and_outputs_only_schema(monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    expected = {
        "mode": "schema_only",
        "accounts": {
            "status": "success",
            "schema": {
                "fields": [
                    {
                        "path": "$.payload[]",
                        "types": ["object"],
                        "instances": 1,
                        "present_in": 1,
                        "parent_objects": 1,
                        "presence_percent": 100.0,
                    }
                ]
            },
        },
        "operations": {"status": "not_captured", "schema": None},
        "capture_stopped": False,
        "stop_reason": None,
    }
    received = {}

    def fake_capture(**kwargs):
        received.update(kwargs)
        return expected

    monkeypatch.setattr(tbank_capture, "capture_with_browser", fake_capture)
    result = CliRunner().invoke(app, ["capture", "--schema-only"])

    assert result.exit_code == 0
    assert received["schema_only"] is True
    assert "$.payload[]" in result.stdout
    assert "1/1 (100.0%)" in result.stdout
    assert "98765.43" not in result.stdout
    assert "items" not in result.stdout


def test_capture_output_saves_only_normalized_summary_as_utf8(tmp_path, monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    expected = {
        "accounts": {
            "status": "success",
            "items": [{"identifier": "••••1234", "money_amount": "125.50"}],
        },
        "balances": {"status": "success"},
        "operations": {"status": "success", "items": []},
        "capture_stopped": False,
        "stop_reason": None,
    }
    monkeypatch.setattr(tbank_capture, "capture_with_browser", lambda **_kwargs: expected)
    output = tmp_path / "capture-summary.json"

    result = CliRunner().invoke(app, ["capture", "--output", str(output)])

    assert result.exit_code == 0
    assert "saved as UTF-8" in result.stdout
    assert "125.50" not in result.stdout
    written = output.read_bytes()
    assert "••••1234".encode() in written
    assert json.loads(written.decode("utf-8")) == expected


def test_capture_output_does_not_overwrite_existing_file(tmp_path, monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    monkeypatch.setattr(
        tbank_capture,
        "capture_with_browser",
        lambda **_kwargs: {
            "accounts": {"status": "success"},
            "balances": {"status": "success"},
            "operations": {"status": "success"},
            "capture_stopped": False,
        },
    )
    output = tmp_path / "existing.json"
    output.write_text("keep", encoding="utf-8")

    result = CliRunner().invoke(app, ["capture", "--output", str(output)])

    assert result.exit_code == 2
    assert output.read_text(encoding="utf-8") == "keep"


def test_capture_rejects_anonymous_schema_only_combination_without_launching(monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    def should_not_launch(**_kwargs):
        raise AssertionError("browser must not launch for conflicting modes")

    monkeypatch.setattr(tbank_capture, "capture_with_browser", should_not_launch)
    result = CliRunner().invoke(app, ["capture", "--anonymous", "--schema-only"])

    assert result.exit_code == 2
    assert "cannot be combined" in result.stderr


def test_capture_session_expiry_offers_manual_reauthentication(monkeypatch) -> None:
    from easy_finance.services import tbank_capture

    monkeypatch.setattr(
        tbank_capture,
        "capture_with_browser",
        lambda **_kwargs: {
            "accounts": {"status": "session_expired"},
            "balances": {"status": "session_expired"},
            "operations": {"status": "not_captured"},
            "stop_reason": "session_expired",
        },
    )

    result = CliRunner().invoke(app, ["capture"])

    assert result.exit_code == 2
    assert "easy-finance auth login" in result.output

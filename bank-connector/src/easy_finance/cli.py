"""Local command line interface."""

import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import typer

from easy_finance.account_targets import priority_identity_report
from easy_finance.auth.browser import (
    BrowserUnavailable,
    ProfileOwnershipError,
    local_profile_status,
)
from easy_finance.config import data_dir, database_path
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.financial_domain.memory_workflow import confirm_existing_preview_locally
from easy_finance.models import BankAccount, InstitutionId, SessionStatus
from easy_finance.providers.tbank import TBankRetailProvider
from easy_finance.security.diagnostics import safe_error_message
from easy_finance.services.historical_import import (
    HistoricalImportError,
    apply_statement_import,
    diagnose_statement_conflicts,
    preview_statement_import,
)
from easy_finance.services.importer import StatementImportError
from easy_finance.services.schema_inspector import (
    MAX_SCHEMA_INPUT_BYTES,
    SchemaInputError,
    inspect_json_schema,
)
from easy_finance.storage.repository import SQLiteRepository

app = typer.Typer(no_args_is_help=True, help="Local-first personal finance connector")
auth_app = typer.Typer(no_args_is_help=True, help="Manual local bank session management")
accounts_app = typer.Typer(no_args_is_help=True, help="Imported account records")
transactions_app = typer.Typer(no_args_is_help=True, help="Imported transactions")
balances_app = typer.Typer(no_args_is_help=True, help="Local balance snapshots")
memory_app = typer.Typer(no_args_is_help=True, help="Local financial-memory confirmation")
app.add_typer(auth_app, name="auth")
app.add_typer(accounts_app, name="accounts")
app.add_typer(transactions_app, name="transactions")
app.add_typer(balances_app, name="balances")
app.add_typer(memory_app, name="memory")


def _repository() -> SQLiteRepository:
    return SQLiteRepository(database_path())


def _sync_coordinator() -> LocalSyncCoordinator:
    return LocalSyncCoordinator(database_path().parent / "desktop-sync-state.json")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _load_account_mapping(path: Path | None) -> dict[str, str] | None:
    if path is None:
        return None
    if path.stat().st_size > 64_000:
        raise ValueError("Account mapping file exceeds the supported size")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or any(
        not isinstance(source, str)
        or not source.strip()
        or len(source) > 160
        or not isinstance(local_id, str)
        or not local_id.strip()
        or len(local_id) > 160
        for source, local_id in value.items()
    ):
        raise ValueError("Account mapping must map exported account names to local IDs")
    return {source.strip(): local_id.strip() for source, local_id in value.items()}


def _schema_only_text(summary: dict[str, object]) -> str:
    lines: list[str] = []
    for endpoint in ("accounts", "operations"):
        section = summary.get(endpoint)
        if not isinstance(section, dict):
            continue
        lines.append(f"{endpoint.upper()} [{section.get('status', 'unknown')}]")
        schema = section.get("schema")
        if not isinstance(schema, dict) or not isinstance(schema.get("fields"), list):
            lines.append("  (schema not captured)")
            continue
        for field in schema["fields"]:
            if not isinstance(field, dict):
                continue
            path = field.get("path")
            types = field.get("types")
            if not isinstance(path, str) or not isinstance(types, list):
                continue
            type_text = "/".join(str(item) for item in types)
            present_in = field.get("present_in")
            parent_objects = field.get("parent_objects")
            presence_percent = field.get("presence_percent")
            if isinstance(present_in, int) and isinstance(parent_objects, int):
                frequency = f"{present_in}/{parent_objects} ({presence_percent}%)"
            else:
                frequency = f"{field.get('instances', 0)} instances"
            lines.append(f"  {path} | {type_text} | {frequency}")
    if summary.get("capture_stopped"):
        lines.append(f"CAPTURE STOPPED [{summary.get('stop_reason', 'unknown')}]")
    return "\n".join(lines)


def _save_capture_summary(summary: dict[str, object], output: Path) -> None:
    """Create a new UTF-8 file containing only the normalized capture summary."""
    try:
        with output.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(_json(summary))
            stream.write("\n")
    except FileExistsError:
        typer.echo("Output file already exists; choose a different path.", err=True)
        raise typer.Exit(2) from None
    except OSError:
        typer.echo("Could not write normalized capture output.", err=True)
        raise typer.Exit(1) from None


@auth_app.command("login")
def auth_login() -> None:
    """Open an isolated browser so the user can sign in manually."""
    coordinator = _sync_coordinator()
    if not coordinator.begin_cli_browser_session():
        typer.echo("Another local browser sync or authorization is already active.", err=True)
        raise typer.Exit(2)
    try:
        TBankRetailProvider().authenticate()
    except BrowserUnavailable as error:
        cleanup = f" cleanup_category={error.cleanup_category}" if error.cleanup_category else ""
        typer.echo(
            f"Browser error: stage={error.stage} category={error.category}{cleanup}", err=True
        )
        raise typer.Exit(1) from None
    finally:
        coordinator.finish_manual_refresh(None)
    typer.echo(f"Session status: {local_profile_status().value}")


@auth_app.command("status")
def auth_status() -> None:
    """Show a conservative local session status."""
    typer.echo(f"Session status: {local_profile_status().value}")
    if local_profile_status() is SessionStatus.UNKNOWN:
        typer.echo("Session validity is unknown; verify it manually in the browser.")


@auth_app.command("logout")
def auth_logout() -> None:
    """Delete only this application's local browser profile."""
    coordinator = _sync_coordinator()
    if not coordinator.begin_cli_browser_session():
        typer.echo("Cannot remove the profile while a local browser operation is active.", err=True)
        raise typer.Exit(2)
    try:
        TBankRetailProvider().logout()
    except ProfileOwnershipError:
        typer.echo(
            "Profile left untouched because ownership could not be verified.",
            err=True,
        )
        raise typer.Exit(2) from None
    finally:
        coordinator.finish_manual_refresh(None)
    typer.echo("Local browser profile deleted.")


@accounts_app.command("list")
def accounts_list() -> None:
    """List locally stored accounts without exposing bank source identifiers."""
    repository = _repository()
    accounts = repository.list_accounts()
    known_ids = {row["id"] for row in accounts}
    accounts.extend(
        {"id": account_id, "source": "statement_import"}
        for account_id in repository.list_account_ids()
        if account_id not in known_ids
    )
    typer.echo(_json(accounts))


@accounts_app.command("priority-types")
def accounts_priority_types() -> None:
    """Report which stored account types the exact priority identities see.

    Read-only local diagnostics. The output contains account type labels, currency
    codes and counts only: no account identifiers, masked numbers, balances,
    captured responses or credentials. Nothing is bound or changed.
    """
    repository = SQLiteRepository(database_path(), read_only=True)
    typer.echo(_json(priority_identity_report(repository.list_accounts())))


@accounts_app.command("register")
def accounts_register(
    institution: InstitutionId = typer.Option(..., "--institution"),  # noqa: B008
    name: str = typer.Option(..., "--name"),  # noqa: B008
    account_type: str = typer.Option(..., "--account-type"),  # noqa: B008
    currency: str = typer.Option(..., "--currency"),  # noqa: B008
    account_last4: str | None = typer.Option(None, "--account-last4"),
) -> None:
    """Register a historical-only bank account in the local database."""
    if institution == InstitutionId.UNKNOWN:
        typer.echo("A known institution is required.", err=True)
        raise typer.Exit(2)
    if not name.strip() or not account_type.strip():
        typer.echo("Account name and type are required.", err=True)
        raise typer.Exit(2)
    normalized_currency = currency.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", normalized_currency):
        typer.echo("Currency must be an explicit three-letter code.", err=True)
        raise typer.Exit(2)
    if account_last4 is not None and not re.fullmatch(r"\d{4}", account_last4):
        typer.echo("Account suffix must contain exactly four digits.", err=True)
        raise typer.Exit(2)
    account = BankAccount(
        id=str(uuid4()),
        connection_id="statement-import",
        institution_id=institution,
        name=name.strip(),
        account_type=account_type.strip(),
        currency=normalized_currency,
        account_number_masked=f"••••{account_last4}" if account_last4 else None,
    )
    _repository().register_account(account)
    typer.echo(f"Registered local account id={account.id} institution={institution.value}.")


@balances_app.command("show")
def balances_show() -> None:
    """Show locally stored live and historical statement balance snapshots."""
    snapshots = _repository().list_balance_history(limit=500)
    if not snapshots:
        typer.echo("No balance snapshots.")
        return
    typer.echo(_json(snapshots))


@memory_app.command("confirm-local")
def memory_confirm_local(
    preview_id: str = typer.Argument(...),
) -> None:
    """Review and confirm an MCP-created memory preview in this local terminal."""
    sidecar = database_path().with_name("financial-memory.sqlite3")
    if not preview_id.strip() or len(preview_id) > 64:
        typer.echo("Invalid preview ID.", err=True)
        raise typer.Exit(2)
    try:
        confirm_existing_preview_locally(sidecar, preview_id)
    except (ValueError, OSError) as error:
        typer.echo(f"Memory preview was not confirmed: {error}", err=True)
        raise typer.Exit(2) from None
    typer.echo("Financial-memory preview confirmed. Apply it through MCP before its TTL expires.")


@transactions_app.command("list")
def transactions_list(
    days: int = typer.Option(30, min=0),
    start: str | None = typer.Option(None, "--from"),  # noqa: B008
    end: str | None = typer.Option(None, "--to"),  # noqa: B008
) -> None:
    """List saved transactions for the requested period (UTC timestamps)."""
    if start is None and end is None:
        since: datetime | None = datetime.now(UTC) - timedelta(days=days)
    else:
        since = _parse_cli_timestamp(start, option="--from")
    until = _parse_cli_timestamp(end, option="--to")
    rows = _repository().list_persisted_transactions(since=since, until=until)
    typer.echo(_json(rows))


def _parse_cli_timestamp(value: str | None, *, option: str) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise typer.BadParameter(
            "expected an ISO 8601 timestamp with UTC offset", param_hint=option
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise typer.BadParameter("timestamp must include a UTC offset", param_hint=option)
    return parsed


@app.command("sync")
def sync(manual: bool = typer.Option(False, "--manual")) -> None:
    """Sync through the common auth flow; --manual allows bounded interactive wait."""
    from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
    from easy_finance.services.automated_sync import classify_sync_failure
    from easy_finance.services.tbank_capture import capture_with_browser
    from easy_finance.storage.sync import persist_capture

    repository = _repository()
    coordinator = _sync_coordinator()
    if not coordinator.begin_cli_browser_session():
        typer.echo("Another local browser sync or authorization is already active.", err=True)
        raise typer.Exit(2)
    result: dict[str, object] = {}
    summary: dict[str, object] = {}
    try:
        summary = capture_with_browser(
            on_notice=lambda message: typer.echo(message, err=True),
            on_capture=lambda captured: result.update(
                persist_capture(repository, captured, component="cli")
            ),
            automated=True,
            authorization_policy=(
                AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT
                if manual
                else AuthorizationPolicy.EXISTING_SESSION_ONLY
            ),
            authorization_source=AuthorizationSource.CLI,
        )
    except BrowserUnavailable as error:
        typer.echo(f"Browser error: stage={error.stage} category={error.category}", err=True)
        raise typer.Exit(1) from None
    except Exception:
        typer.echo("Sync failed; diagnostic details were not saved.", err=True)
        raise typer.Exit(1) from None
    finally:
        coordinator.finish_manual_refresh({**summary, **result}, failed=not bool(result))
    if not result:
        typer.echo("Capture ended without a persistable result.", err=True)
        raise typer.Exit(2)
    result["failure_category"] = classify_sync_failure(summary)
    result["stop_reason"] = summary.get("stop_reason")
    result["navigation_diagnostics"] = summary.get("navigation_diagnostics", [])
    result["browser_diagnostic"] = summary.get("browser_diagnostic")
    typer.echo(_json({**result, "capture_stopped": summary.get("capture_stopped", False)}))
    if result["status"] != "success" or summary.get("capture_stopped"):
        raise typer.Exit(2)


@app.command("summary")
def financial_summary() -> None:
    """Show confirmed transaction flow totals grouped by currency and direction."""
    typer.echo(_json(_repository().summary()))


@app.command("sync-status")
def sync_status() -> None:
    """Show the latest sync outcome and completeness counts."""
    result = _repository().latest_sync()
    typer.echo(_json(result or {"status": "not_run"}))


@app.command("mcp")
def mcp_server() -> None:
    """Serve locally stored financial data over read-only MCP stdio."""
    from easy_finance.services.mcp_server import serve_stdio

    try:
        serve_stdio(database_path())
    except sqlite3.Error:
        typer.echo("MCP could not open the local database read-only.", err=True)
        raise typer.Exit(1) from None


@app.command("desktop")
def desktop_launcher() -> None:
    """Start the windowless Windows tray launcher and return to the shell."""
    if sys.platform != "win32":
        typer.echo("The desktop launcher is available on Windows only.", err=True)
        raise typer.Exit(2)
    executable = Path(sys.executable).parent / "easy-finance-desktop.exe"
    if not executable.is_file():
        typer.echo("Install the project to create easy-finance-desktop.exe.", err=True)
        raise typer.Exit(1)
    try:
        subprocess.Popen(
            [str(executable)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0x00000008),
            close_fds=True,
        )
    except OSError:
        typer.echo("Could not start the desktop launcher.", err=True)
        raise typer.Exit(1) from None
    typer.echo("Easy Finance desktop launcher started.")


@app.command("capture")
def capture(
    anonymous: bool = typer.Option(False, "--anonymous"),
    schema_only: bool = typer.Option(False, "--schema-only"),
    output: Path | None = typer.Option(  # noqa: B008
        None, "--output", help="Save normalized summary as UTF-8"
    ),
) -> None:
    """Passively capture allowlisted account and operation responses in memory."""
    if anonymous and schema_only:
        typer.echo("--anonymous cannot be combined with --schema-only.", err=True)
        raise typer.Exit(2)
    from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
    from easy_finance.services.tbank_capture import capture_with_browser

    coordinator = _sync_coordinator()
    if not coordinator.begin_cli_browser_session():
        typer.echo("Another local browser sync or authorization is already active.", err=True)
        raise typer.Exit(2)
    summary: dict[str, object] = {}
    try:
        summary = capture_with_browser(
            on_notice=lambda message: typer.echo(message, err=True),
            anonymous=anonymous,
            schema_only=schema_only,
            automated=not anonymous,
            authorization_policy=AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT,
            authorization_source=AuthorizationSource.CLI,
        )
    except BrowserUnavailable as error:
        cleanup = f" cleanup_category={error.cleanup_category}" if error.cleanup_category else ""
        typer.echo(
            f"Browser error: stage={error.stage} category={error.category}{cleanup}", err=True
        )
        raise typer.Exit(1) from None
    except RuntimeError as error:
        typer.echo(safe_error_message(error), err=True)
        raise typer.Exit(1) from None
    finally:
        coordinator.finish_manual_refresh(
            summary, failed=not bool(summary) or bool(summary.get("capture_stopped"))
        )
    if output is not None:
        _save_capture_summary(summary, output)
        typer.echo("Normalized capture summary saved as UTF-8.")
    elif schema_only:
        typer.echo(_schema_only_text(summary))
    else:
        typer.echo(_json(summary))
    if schema_only:
        if summary["capture_stopped"]:
            raise typer.Exit(2)
        return
    if summary.get("stop_reason") == "session_expired":
        typer.echo(
            "The bank session expired. Run `easy-finance auth login` to sign in manually.",
            err=True,
        )
    if anonymous:
        if not summary.get("authorization_form_visible", False):
            raise typer.Exit(2)
        return
    statuses: list[object] = []
    for endpoint in ("accounts", "balances", "operations"):
        section = summary.get(endpoint)
        statuses.append(section.get("status") if isinstance(section, dict) else None)
    if any(status != "success" for status in statuses):
        raise typer.Exit(2)


@app.command("schema")
def schema_analyze() -> None:
    """Print structural metadata for JSON read from stdin; never saves input values."""
    try:
        source = sys.stdin.read(MAX_SCHEMA_INPUT_BYTES + 1)
        result = inspect_json_schema(source)
    except SchemaInputError as error:
        typer.echo(f"Schema analysis failed: {error.category}", err=True)
        raise typer.Exit(2) from None
    typer.echo(_json(result))


@app.command("import")
def import_statement(
    statement: Path,
    account_id: str | None = typer.Option(
        None, "--account-id", help="Registered local identifier for an unnamed statement account"
    ),
    account_map: Path | None = typer.Option(  # noqa: B008
        None, "--account-map", help="Local JSON map of exported account names to local IDs"
    ),
    dry_run: bool = typer.Option(  # noqa: B008
        False, "--dry-run", help="Preview without database writes"
    ),
    conflict_details: bool = typer.Option(  # noqa: B008
        False, "--conflict-details", help="Include local row-level reconciliation diagnostics"
    ),
    preserve_uncertain_duplicate_rows: str | None = typer.Option(
        None,
        "--preserve-uncertain-duplicate-rows",
        help=(
            "Explicit source row numbers for a posting-date-only duplicate group; "
            "preserves uncertainty"
        ),
    ),
    timezone_name: str = typer.Option("Europe/Moscow", "--timezone"),  # noqa: B008
) -> None:
    """Preview or import a local CSV, XLSX or supported bank PDF statement."""
    try:
        mapping = _load_account_mapping(account_map)
        uncertain_rows: frozenset[int] = frozenset()
        if preserve_uncertain_duplicate_rows is not None:
            try:
                parsed_rows = [
                    int(part.strip())
                    for part in preserve_uncertain_duplicate_rows.split(",")
                ]
            except ValueError:
                raise ValueError(
                    "--preserve-uncertain-duplicate-rows expects comma-separated row numbers"
                ) from None
            if not parsed_rows or any(row < 1 for row in parsed_rows):
                raise ValueError("source row numbers must be positive")
            if len(parsed_rows) != len(set(parsed_rows)):
                raise ValueError("source row numbers must be unique")
            uncertain_rows = frozenset(parsed_rows)
        if conflict_details and not dry_run:
            raise ValueError("--conflict-details requires --dry-run")
        if dry_run:
            report = preview_statement_import(
                statement,
                database_path(),
                timezone_name=timezone_name,
                account_mapping=mapping,
                fallback_account_id=account_id,
                preserve_uncertain_source_rows=uncertain_rows,
            )
            payload = report.safe_dict()
            if conflict_details:
                payload["conflicts"] = [
                    detail.safe_dict()
                    for detail in diagnose_statement_conflicts(
                        statement,
                        database_path(),
                        timezone_name=timezone_name,
                        account_mapping=mapping,
                        fallback_account_id=account_id,
                    )
                ]
            typer.echo(_json(payload))
            if not report.can_apply:
                raise typer.Exit(2)
            return
        report = apply_statement_import(
            statement,
            database_path(),
            timezone_name=timezone_name,
            account_mapping=mapping,
            fallback_account_id=account_id,
            preserve_uncertain_source_rows=uncertain_rows,
        )
    except (OSError, ValueError, StatementImportError, HistoricalImportError) as error:
        typer.echo(safe_error_message(error), err=True)
        raise typer.Exit(1) from None
    typer.echo(
        f"Imported {report.inserted_rows} transaction(s); "
        f"{report.matched_rows} matched, {report.enriched_rows} enriched; "
        f"already_imported={str(report.already_imported).lower()}."
    )


@app.command("export")
def export_data(format: str = typer.Option("json", "--format", case_sensitive=False)) -> None:
    """Export locally imported transactions as JSON."""
    if format.casefold() != "json":
        typer.echo("Only JSON export is supported.", err=True)
        raise typer.Exit(2)
    rows = _repository().list_transactions()
    typer.echo(_json([row.model_dump(mode="json", exclude={"bank_operation_id"}) for row in rows]))


@app.command("doctor")
def doctor() -> None:
    """Check local dependencies and report whether live sync is available."""
    playwright_installed = importlib.util.find_spec("playwright") is not None
    browser_available = False
    if playwright_installed:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as playwright:
                browser_available = Path(playwright.firefox.executable_path).is_file()
        except Exception:
            browser_available = False
    try:
        data_dir().mkdir(parents=True, exist_ok=True)
        _repository()
        database_available = True
        config_valid = database_path().parent.is_dir()
    except Exception:
        database_available = False
        config_valid = False
    status = local_profile_status()
    checks = {
        "python": True,
        "playwright_installed": playwright_installed,
        "browser_available": browser_available,
        "configuration_valid": config_valid,
        "database_available": database_available,
        "session_status": status.value,
        "connector_ready": False,
    }
    typer.echo(_json(checks))


def main() -> None:
    app()

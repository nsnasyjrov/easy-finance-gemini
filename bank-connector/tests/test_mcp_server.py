from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anyio
import psutil
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from easy_finance.desktop.access_manager import AccessManager
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import CoordinatorBusy, LocalSyncCoordinator
from easy_finance.desktop.sync_scheduler import SyncMode
from easy_finance.models import BankAccount, InstitutionId
from easy_finance.services.mcp_server import create_mcp_server
from easy_finance.storage.repository import SQLiteRepository


def _populate_database(path, *, stale: bool = False) -> str:
    repository = SQLiteRepository(path)
    completed = datetime.now(UTC) - (timedelta(days=3) if stale else timedelta(minutes=5))
    account_id = "acct_opaque_local_001"
    run_id = "run_local_001"
    repository.save_bank_sync(
        run={
            "id": run_id,
            "started_at": completed.isoformat(),
            "completed_at": completed.isoformat(),
            "status": "partial" if stale else "success",
            "accounts_status": "success",
            "operations_status": "partial" if stale else "success",
            "accounts_complete": 1,
            "operations_complete": int(not stale),
            "account_rows_received": 1,
            "accounts_parsed": 1,
            "operation_rows_received": 2,
            "operations_parsed": 2,
            "operations_unusable": 0,
            "identity_conflicts": 0,
            "accounts_received_at": completed.isoformat(),
            "operations_received_at": completed.isoformat(),
        },
        accounts=[{
            "id": account_id,
            "connection_id": "local_connection",
            "institution_id": "tbank",
            "name": "Everyday",
            "account_type": "debit",
            "currency": "RUB",
            "account_number_masked": "••••1234",
            "updated_at": completed.isoformat(),
        }],
        transactions=[
            {
                "id": "txn_local_001",
                "dedupe_key": "dedupe_local_001",
                "account_id": account_id,
                "bank_operation_id": None,
                "occurred_at": "2026-12-02T10:00:00+00:00",
                "amount": "123.4500",
                "currency": "RUB",
                "direction": "out",
                "category": None,
                "description": "Synthetic purchase",
                "status": "OK",
                "is_internal_transfer": 0,
                "imported_at": completed.isoformat(),
                "account_amount": None,
                "account_currency": None,
                "cashback_amount": None,
                "operation_type": "Debit",
                "identity_fingerprint": "fingerprint_local_001",
            },
            {
                "id": "txn_local_002",
                "dedupe_key": "dedupe_local_002",
                "account_id": account_id,
                "bank_operation_id": None,
                "occurred_at": "2026-12-02T12:00:00+00:00",
                "amount": "900.00",
                "currency": "RUB",
                "direction": "in",
                "category": None,
                "description": "Synthetic transfer",
                "status": "FAILED",
                "is_internal_transfer": 0,
                "imported_at": completed.isoformat(),
                "account_amount": None,
                "account_currency": None,
                "cashback_amount": None,
                "operation_type": "Credit",
                "identity_fingerprint": "fingerprint_local_002",
            },
        ],
        balances=[{
            "id": "balance_local_001",
            "sync_run_id": run_id,
            "account_id": account_id,
            "available_balance": None,
            "available_currency": None,
            "money_amount": "1000.0001",
            "money_currency": "RUB",
            "as_of": completed.isoformat(),
        }],
        credits=[{
            "id": "credit_local_001",
            "sync_run_id": run_id,
            "account_id": account_id,
            "credit_debt": None,
            "debt_currency": None,
            "debt_amount": "25.25",
            "debt_amount_currency": "RUB",
            "debt_balance": None,
            "debt_balance_currency": None,
            "credit_limit": None,
            "credit_limit_currency": None,
            "current_minimal_payment": None,
            "current_minimal_payment_currency": None,
            "next_payment_amount": "0",
            "next_payment_currency": "RUB",
            "next_payment_date": "2099-01-01T00:00:00+00:00",
            "grace_period_end_date": None,
            "remaining_payments_count": None,
            "past_due_debt": None,
            "past_due_debt_currency": None,
            "goal_amount": None,
            "goal_amount_currency": None,
            "as_of": completed.isoformat(),
        }],
    )
    return account_id


def test_mcp_client_discovers_and_calls_read_only_financial_tools(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    account_id = _populate_database(database)
    server = create_mcp_server(database)

    async def exercise_client() -> None:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert names == {
                "get_accounts", "get_balances", "get_transactions", "get_cashflow",
                "get_debts", "get_upcoming_payments", "get_balance_history",
                "get_financial_summary", "get_sync_status", "request_data_refresh",
                "get_refresh_status", "get_economic_overview", "get_financial_memory",
                "preview_financial_memory_change", "confirm_financial_memory_change",
                "apply_financial_memory_change", "preview_credit_history_import",
                "confirm_credit_history_import", "apply_credit_history_import",
            }
            account_tool = next(tool for tool in tools.tools if tool.name == "get_accounts")
            assert account_tool.inputSchema["properties"]["limit"]["maximum"] == 500
            assert account_tool.outputSchema is not None
            transactions = await session.call_tool("get_transactions", {
                "account_id": account_id,
                "direction": "out",
                "status": "OK",
                "limit": 10,
                "offset": 0,
            })
            assert not transactions.isError
            data = transactions.structuredContent
            assert data["page"]["total"] == 1
            assert data["items"][0]["amount"] == "123.4500"
            assert data["items"][0]["occurred_at"].endswith("Z")

            balances = await session.call_tool("get_balances", {})
            assert balances.structuredContent["items"][0]["available_balance"] is None
            assert balances.structuredContent["items"][0]["money_amount"] == "1000.0001"
            assert balances.structuredContent["data_state"]["last_successful_at"].endswith(
                "Z"
            )

            cashflow = await session.call_tool("get_cashflow", {})
            flows = cashflow.structuredContent["totals"]
            assert flows == [{"currency": "RUB", "direction": "out", "amount": "123.4500"}]
            assert "income" not in cashflow.structuredContent["totals"][0]
            summary = await session.call_tool("get_financial_summary", {})
            assert summary.structuredContent["gross_flows"] == flows

            economic = await session.call_tool("get_economic_overview", {
                "period_start": "2026-12-02",
                "period_end": "2026-12-03",
                "timezone": "Europe/Moscow",
                "institution_id": "tbank",
            })
            assert not economic.isError
            economic_report = json.loads(economic.content[0].text)
            assert economic_report["complete"] is False
            assert economic_report["coverage"]["observed"] == 2
            assert economic_report["assessment"] == {
                "technical_correctness": "computed",
                "source_completeness": "unknown",
                "bank_reconciliation": "not_provided",
                "economic_classification": "unclassified",
            }
            assert "Synthetic purchase" not in economic.content[0].text

            denied_refresh = await session.call_tool("request_data_refresh", {})
            assert denied_refresh.structuredContent["accepted"] is False
            assert denied_refresh.structuredContent["state"] == "local_permission_disabled"
            settings = DesktopSettings(database.parent / "desktop-settings.json")
            settings.set_allow_mcp_refresh_requests(True)
            queued_refresh = await session.call_tool("request_data_refresh", {})
            assert queued_refresh.structuredContent["accepted"] is False
            assert (
                queued_refresh.structuredContent["state"]
                == "sync_mode_does_not_allow_mcp_refresh"
            )
            assert queued_refresh.structuredContent["automatic_bank_sync_enabled"] is True
            assert queued_refresh.structuredContent["request_id"] is None

            upcoming = await session.call_tool("get_upcoming_payments", {})
            assert upcoming.structuredContent["items"][0]["amount"] == "0"
            assert upcoming.structuredContent["items"][0]["obligations_unknown"] is True

    anyio.run(exercise_client)


def test_economic_overview_reports_freshness_without_queueing_refresh(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database, stale=True)
    settings = DesktopSettings(database.parent / "desktop-settings.json")
    settings.set_sync(SyncMode.HYBRID, 900)
    settings.set_allow_mcp_refresh_requests(True)
    coordinator = LocalSyncCoordinator(database.parent / "desktop-sync-state.json")
    AccessManager(coordinator).grant(duration_seconds=3600)
    refresh_requests: list[bool] = []
    original_request = LocalSyncCoordinator.request_from_mcp

    def track_refresh_request(self, *, locally_enabled: bool):
        refresh_requests.append(locally_enabled)
        return original_request(self, locally_enabled=locally_enabled)

    monkeypatch.setattr(LocalSyncCoordinator, "request_from_mcp", track_refresh_request)
    server = create_mcp_server(database)

    async def exercise_client() -> None:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            result = await session.call_tool("get_economic_overview", {
                "period_start": "2026-12-02",
                "period_end": "2026-12-03",
                "timezone": "Europe/Moscow",
                "institution_id": "tbank",
            })
            assert not result.isError
            payload = json.loads(result.content[0].text)

            assert payload["freshness"]["sync_status"] == "partial"
            assert payload["freshness"]["operations_refresh_due"] is True
            assert payload["freshness"]["operations_age_seconds"] > 24 * 3600
            assert payload["source_scope"] == {
                "kind": "local_persisted_transactions",
                "period_start": "2026-12-02",
                "period_end_exclusive": "2026-12-03",
                "timezone": "Europe/Moscow",
                "institution_filter": "tbank",
                "expected_records": 2,
                "represented_records": 2,
                "unrepresented_records": 0,
                "completeness": "unknown",
                "bank_reconciliation": "not_provided",
                "classification_signals": {
                    "persisted_category": 0,
                    "default_category": 0,
                    "user_category": 0,
                    "operation_type": 2,
                    "mcc": 0,
                },
            }

    anyio.run(exercise_client)
    assert refresh_requests == []


def test_memory_change_requires_confirmation_and_preserves_bank_rows(tmp_path):
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    server = create_mcp_server(database)
    user_choice = {"accept": False}
    with sqlite3.connect(database) as connection:
        before = connection.execute(
            "SELECT id, category FROM transactions ORDER BY id"
        ).fetchall()

    async def exercise_client() -> None:
        async def confirm_user(_context, params):
            phrase = re.search(r"APPLY [0-9a-f]{12}", params.message)
            assert phrase is not None
            if not user_choice["accept"]:
                return ElicitResult(action="decline")
            return ElicitResult(action="accept", content={"decision": phrase.group(0)})

        async with create_connected_server_and_client_session(
            server, elicitation_callback=confirm_user
        ) as session:
            await session.initialize()
            preview_result = await session.call_tool("preview_financial_memory_change", {
                "kind": "rule",
                "key": "classification:synthetic-purchase",
                "value": {
                    "description": "Synthetic purchase",
                    "direction": "out",
                    "kind": "purchase",
                    "category": "groceries",
                    "provider": "tbank",
                },
                "expected_revision": None,
            })
            assert not preview_result.isError
            preview = json.loads(preview_result.content[0].text)
            listed = await session.call_tool("get_financial_memory", {})
            assert json.loads(listed.content[0].text) == []

            denied = await session.call_tool("apply_financial_memory_change", {
                "preview_id": preview["preview_id"],
                "idempotency_key": "mcp-test-1",
                "expected_revision": None,
            })
            assert denied.isError

            declined = await session.call_tool("confirm_financial_memory_change", {
                "preview_id": preview["preview_id"],
            })
            assert declined.isError
            user_choice["accept"] = True
            preview_result = await session.call_tool("preview_financial_memory_change", {
                "kind": "rule",
                "key": "classification:synthetic-purchase",
                "value": {
                    "description": "Synthetic purchase",
                    "direction": "out",
                    "kind": "purchase",
                    "category": "groceries",
                    "provider": "tbank",
                },
                "expected_revision": None,
            })
            assert not preview_result.isError
            preview = json.loads(preview_result.content[0].text)
            confirmed = await session.call_tool("confirm_financial_memory_change", {
                "preview_id": preview["preview_id"],
            })
            assert not confirmed.isError, confirmed.content[0].text
            assert json.loads(confirmed.content[0].text)["confirmed"] is True
            args = {
                "preview_id": preview["preview_id"],
                "idempotency_key": "mcp-test-1",
                "expected_revision": None,
            }
            applied = await session.call_tool("apply_financial_memory_change", args)
            retried = await session.call_tool("apply_financial_memory_change", args)
            assert not applied.isError and not retried.isError
            assert json.loads(applied.content[0].text)["id"] == preview["preview_id"]
            assert json.loads(retried.content[0].text)["id"] == preview["preview_id"]

            overview = await session.call_tool("get_economic_overview", {
                "period_start": "2026-12-02",
                "period_end": "2026-12-03",
                "timezone": "Europe/Moscow",
                "institution_id": "tbank",
            })
            payload = json.loads(overview.content[0].text)
            assert payload["categories"] == [{
                "currency": "RUB", "category": "groceries", "amount": "123.4500"
            }]

    anyio.run(exercise_client)
    with sqlite3.connect(database) as connection:
        after = connection.execute(
            "SELECT id, category FROM transactions ORDER BY id"
        ).fetchall()
    assert before == after
    memory_path = tmp_path / "financial-memory.sqlite3"
    with sqlite3.connect(memory_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM ef_memory_v1").fetchone() == (1,)


def test_unavailable_memory_is_reported_without_breaking_mcp_reads(tmp_path):
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    (tmp_path / "financial-memory.sqlite3").mkdir()
    server = create_mcp_server(database)

    async def exercise_client() -> None:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            result = await session.call_tool("get_economic_overview", {
                "period_start": "2026-12-02",
                "period_end": "2026-12-03",
                "timezone": "Europe/Moscow",
                "institution_id": "tbank",
            })
            assert not result.isError
            payload = json.loads(result.content[0].text)
            assert "financial_memory_unavailable" in payload["issues"]
            assert payload["assessment"]["economic_classification"] == "unclassified"
            failed_read = await session.call_tool("get_financial_memory", {})
            assert failed_read.isError

    anyio.run(exercise_client)


def test_mcp_financial_tools_filter_by_institution(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    tbank_account_id = _populate_database(database)
    repository = SQLiteRepository(database)
    alfa_account_id = "acct_alfa_synthetic"
    repository.register_account(
        BankAccount(
            id=alfa_account_id,
            connection_id="statement-import",
            institution_id=InstitutionId.ALFA,
            name="Synthetic Alfa",
            account_type="debit",
            currency="RUB",
        )
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             description, status, is_internal_transfer, imported_at, analytics_included)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "txn_alfa_synthetic", "dedupe_alfa_synthetic", alfa_account_id,
                "2026-12-03T13:00:00+00:00", "5.125", "CNY", "in",
                "Synthetic Alfa credit", "OK", 0, datetime.now(UTC).isoformat(), 1,
            ),
        )
        connection.execute(
            """INSERT INTO credit_snapshots
            (id, sync_run_id, account_id, next_payment_amount,
             next_payment_currency, next_payment_date, as_of)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                "credit_alfa_synthetic", "run_local_001", alfa_account_id,
                "10.00", "RUB", "2099-01-01T00:00:00+00:00",
                "2026-12-03T13:00:00+00:00",
            ),
        )
        connection.execute(
            """INSERT INTO balance_snapshots
            (id, sync_run_id, account_id, available_balance, available_currency,
             money_amount, money_currency, as_of)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "balance_alfa_synthetic", "run_local_001", alfa_account_id,
                "50.00", "RUB", "50.00", "RUB", "2026-12-03T13:00:00+00:00",
            ),
        )

    server = create_mcp_server(database)

    async def query_bank_views() -> dict[str, dict]:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            accounts = await session.call_tool("get_accounts", {
                "institution_id": "alfa", "limit": 10,
            })
            transactions = await session.call_tool("get_transactions", {
                "institution_id": "alfa", "limit": 10,
            })
            cashflow = await session.call_tool("get_cashflow", {
                "institution_id": "alfa",
            })
            balances = await session.call_tool("get_balances", {
                "institution_id": "alfa",
            })
            summary = await session.call_tool("get_financial_summary", {
                "institution_id": "alfa",
            })
            history = await session.call_tool("get_balance_history", {
                "institution_id": "alfa", "limit": 10,
            })
            debts = await session.call_tool("get_debts", {"institution_id": "alfa"})
            payments = await session.call_tool(
                "get_upcoming_payments", {"institution_id": "alfa"}
            )
            return {
                "accounts": accounts.structuredContent,
                "transactions": transactions.structuredContent,
                "cashflow": cashflow.structuredContent,
                "balances": balances.structuredContent,
                "summary": summary.structuredContent,
                "history": history.structuredContent,
                "debts": debts.structuredContent,
                "payments": payments.structuredContent,
            }

    result = anyio.run(query_bank_views)

    assert result["accounts"]["page"]["total"] == 1
    assert result["accounts"]["items"][0]["local_account_id"] == alfa_account_id
    assert result["accounts"]["items"][0]["institution_id"] == "alfa"
    assert result["transactions"]["page"]["total"] == 1
    assert result["transactions"]["items"][0]["local_account_id"] == alfa_account_id
    assert result["cashflow"]["totals"] == [
        {"currency": "CNY", "direction": "in", "amount": "5.125"}
    ]
    assert result["balances"]["items"][0]["local_account_id"] == alfa_account_id
    assert result["history"]["page"]["total"] == 1
    assert result["history"]["items"][0]["institution_id"] == "alfa"
    assert result["balances"]["items"][0]["institution_id"] == "alfa"
    assert result["debts"]["items"][0]["institution_id"] == "alfa"
    assert result["payments"]["items"][0]["institution_id"] == "alfa"
    assert result["payments"]["items"][0]["local_account_id"] == alfa_account_id
    assert result["summary"]["accounts_total"] == 1
    assert result["summary"]["transactions_total"] == 1
    assert result["summary"]["gross_flows"] == result["cashflow"]["totals"]
    assert result["accounts"]["items"][0]["local_account_id"] != tbank_account_id


def test_cashflow_reports_direction_exclusions_separately_from_status(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    account_id = _populate_database(database)
    with sqlite3.connect(database) as connection:
        connection.executemany(
            """INSERT INTO transactions
            (id, dedupe_key, account_id, occurred_at, amount, currency, direction,
             description, status, is_internal_transfer, imported_at, analytics_included)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    "txn_decimal_precision", "dedupe_decimal_precision", account_id,
                    "2026-12-02T10:00:00+00:00", "0.0001", "RUB", "out",
                    "Synthetic precision boundary", "OK", 0, datetime.now(UTC).isoformat(), 1,
                ),
                (
                    "txn_unknown_direction", "dedupe_unknown_direction", account_id,
                    "2026-12-02T10:30:00+00:00", "17.25", "RUB", "sideways",
                    "Synthetic invalid direction", "OK", 0, datetime.now(UTC).isoformat(), 1,
                ),
                (
                    "txn_analytics_excluded", "dedupe_analytics_excluded", account_id,
                    "2026-12-02T10:35:00+00:00", "9.99", "RUB", "sideways",
                    "Synthetic analytics exclusion", "OK", 0, datetime.now(UTC).isoformat(), 0,
                ),
                (
                    "txn_failed_in_period", "dedupe_failed_in_period", account_id,
                    "2026-12-02T10:40:00+00:00", "8.00", "RUB", "in",
                    "Synthetic failed operation", "FAILED", 0, datetime.now(UTC).isoformat(), 1,
                ),
                (
                    "txn_at_exclusive_end", "dedupe_at_exclusive_end", account_id,
                    "2026-12-02T11:00:00+00:00", "999.00", "RUB", "in",
                    "Synthetic exclusive upper boundary", "OK", 0,
                    datetime.now(UTC).isoformat(), 1,
                ),
            ],
        )

    server = create_mcp_server(database)

    async def read_cashflow() -> dict:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            response = await session.call_tool("get_cashflow", {
                "period_start": "2026-12-02T10:00:00Z",
                "period_end": "2026-12-02T11:00:00Z",
            })
            assert not response.isError
            return response.structuredContent

    result = anyio.run(read_cashflow)

    assert result["records_included"] == 2
    assert result["records_excluded_by_status"] == 1
    assert result["records_excluded_by_analytics"] == 1
    assert result["records_excluded_by_direction"] == 1
    assert result["totals"] == [{"currency": "RUB", "direction": "out", "amount": "123.4501"}]


def test_mcp_keeps_cached_data_available_when_scheduler_requires_auth(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    coordinator = LocalSyncCoordinator(database.parent / "desktop-sync-state.json")
    access = AccessManager(coordinator)
    access.grant()
    assert coordinator.begin_scheduled_refresh(
        expected_access_id=access.status().grant_id or "",
    )
    coordinator.finish_manual_refresh(
        {
            "stop_reason": "invalid_credentials",
            "last_error_code": "invalid_credentials",
            "last_error_stage": "authorization",
        },
        failed=True,
    )
    coordinator.set_scheduler("AUTH_REQUIRED", None)
    server = create_mcp_server(database)

    async def read_cached_data() -> tuple[dict, dict]:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            accounts = await session.call_tool("get_accounts", {})
            status = await session.call_tool("get_sync_status", {})
            return accounts.structuredContent, status.structuredContent

    accounts, status = anyio.run(read_cached_data)
    assert len(accounts["items"]) == 1
    assert status["scheduler_state"] == "AUTH_REQUIRED"
    assert status["transactions_total"] == 2
    assert status["last_error_code"] == "invalid_credentials"
    assert "учётные данные отклонены" in status["last_error_message"]

    read_only_repository = SQLiteRepository(database, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        with read_only_repository._connect() as connection:
            connection.execute("DELETE FROM transactions")
    assert read_only_repository.count_transactions() == 2


def test_mcp_refresh_returns_correlated_request_status(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    settings = DesktopSettings(database.parent / "desktop-settings.json")
    settings.set_allow_mcp_refresh_requests(True)
    settings.set_sync(SyncMode.HYBRID, 900)
    coordinator = LocalSyncCoordinator(database.parent / "desktop-sync-state.json")
    coordinator.set_access(
        os.getpid(), time.time() + 3600, "GRANTED", psutil.Process().create_time(),
        time.monotonic() + 3600,
    )
    server = create_mcp_server(database)

    async def request_and_poll() -> tuple[dict, dict]:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            queued = await session.call_tool("request_data_refresh", {})
            request_id = queued.structuredContent["request_id"]
            current = await session.call_tool("get_refresh_status", {"request_id": request_id})
            unknown = await session.call_tool("get_refresh_status", {"request_id": "unknown"})
            assert unknown.structuredContent["state"] == "unavailable"
            return queued.structuredContent, current.structuredContent

    queued, current = anyio.run(request_and_poll)
    assert queued["accepted"] is True
    assert queued["state"] == "awaiting_local_confirmation"
    assert queued["request_id"]
    assert current["request_id"] == queued["request_id"]
    assert current["state"] == "awaiting_local_confirmation"


def test_mcp_refresh_fails_closed_when_local_access_is_absent_or_paused(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    settings = DesktopSettings(database.parent / "desktop-settings.json")
    settings.set_allow_mcp_refresh_requests(True)
    settings.set_sync(SyncMode.HYBRID, 900)
    server = create_mcp_server(database)

    async def request() -> dict:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            response = await session.call_tool("request_data_refresh", {})
            return response.structuredContent

    without_access = anyio.run(request)
    assert without_access["accepted"] is False
    assert without_access["state"] == "local_access_required"
    assert LocalSyncCoordinator(database.parent / "desktop-sync-state.json").status(
        last_sync_at=None
    )["pending_mcp_request"] is False

    coordinator = LocalSyncCoordinator(database.parent / "desktop-sync-state.json")
    coordinator.set_access(
        os.getpid(), time.time() + 3600, "GRANTED", psutil.Process().create_time()
    )
    settings.set_automatic_sync_paused(True)
    paused = anyio.run(request)
    assert paused["accepted"] is False
    assert paused["state"] == "automatic_sync_paused"

    settings.set_automatic_sync_paused(False)
    access = AccessManager(coordinator)
    access.grant()
    coordinator.begin_scheduled_refresh(
        expected_access_id=access.status().grant_id or "",
    )
    coordinator.finish_manual_refresh({"stop_reason": "auth_required"}, failed=True)
    coordinator.set_access(
        os.getpid(), time.time() + 3600, "AUTHORIZED", psutil.Process().create_time(),
        time.monotonic() + 3600, False, "grant-after-auth-error",
    )
    after_auth_required = anyio.run(request)
    assert after_auth_required["accepted"] is False
    assert after_auth_required["state"] == "auth_required"
    assert coordinator.status(last_sync_at=None)["pending_mcp_request"] is False


def test_mcp_reports_empty_database_and_stale_incomplete_sync(tmp_path) -> None:
    empty_db = tmp_path / "empty.sqlite3"
    SQLiteRepository(empty_db)
    stale_db = tmp_path / "stale.sqlite3"
    _populate_database(stale_db, stale=True)

    async def exercise(server) -> dict:
        async with create_connected_server_and_client_session(server) as session:
            await session.initialize()
            result = await session.call_tool("get_sync_status", {})
            assert not result.isError
            debts = await session.call_tool("get_debts", {})
            assert not debts.isError
            return {"sync": result.structuredContent, "debts": debts.structuredContent}

    empty = anyio.run(exercise, create_mcp_server(empty_db))
    stale = anyio.run(exercise, create_mcp_server(stale_db))

    assert empty["sync"]["status"] == "not_run"
    assert empty["sync"]["transactions_total"] == 0
    assert stale["sync"]["status"] == "partial"
    assert stale["sync"]["operations_complete"] is False
    assert stale["sync"]["is_stale"] is True
    assert Decimal("25.25") == Decimal(stale["debts"]["items"][0]["debt_amount"])


def test_mcp_reports_identity_conflict_as_partial_and_preserves_original(tmp_path) -> None:
    database = tmp_path / "identity-conflict.sqlite3"
    repository = SQLiteRepository(database)
    completed = datetime.now(UTC)

    def run(run_id: str, at: datetime) -> dict[str, object]:
        return {
            "id": run_id,
            "started_at": at.isoformat(),
            "completed_at": at.isoformat(),
            "status": "success",
            "accounts_status": "success",
            "operations_status": "success",
            "accounts_complete": 1,
            "operations_complete": 1,
            "account_rows_received": 0,
            "accounts_parsed": 0,
            "operation_rows_received": 1,
            "operations_parsed": 1,
            "operations_unusable": 0,
            "identity_conflicts": 0,
            "operations_received_at": at.isoformat(),
        }

    original = {
        "id": "txn_original",
        "dedupe_key": "dedupe_conflict",
        "account_id": "acct_synthetic",
        "bank_operation_id": "op_synthetic",
        "occurred_at": completed.isoformat(),
        "amount": "12.30",
        "currency": "RUB",
        "direction": "out",
        "category": None,
        "description": "Synthetic original",
        "status": "OK",
        "is_internal_transfer": 0,
        "imported_at": completed.isoformat(),
        "account_amount": None,
        "account_currency": None,
        "cashback_amount": None,
        "operation_type": "Debit",
        "identity_fingerprint": "fingerprint_original",
    }
    repository.save_bank_sync(
        run=run("run_original", completed), accounts=[], transactions=[original],
        balances=[], credits=[],
    )
    conflicting = {**original, "id": "txn_conflicting", "amount": "99.00",
                   "identity_fingerprint": "fingerprint_conflicting"}
    assert repository.save_bank_sync(
        run=run("run_conflict", completed + timedelta(seconds=1)), accounts=[],
        transactions=[conflicting], balances=[], credits=[],
    ) == 1

    async def read_status() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            response = await session.call_tool("get_sync_status", {})
            assert not response.isError
            return response.structuredContent

    status = anyio.run(read_status)

    assert status["status"] == "partial"
    assert status["operations_complete"] is False
    assert status["identity_conflicts"] == 1
    saved = repository.list_persisted_transactions()
    assert len(saved) == 1
    assert saved[0]["amount"] == "12.30"


def test_sync_status_uses_independent_success_times_and_safe_diagnostics(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    repository = SQLiteRepository(database)
    now = datetime.now(UTC)
    older = now - timedelta(hours=2)
    with repository._connect() as connection:
        connection.execute(
            "UPDATE sync_runs SET started_at=?, completed_at=?, "
            "accounts_received_at=?, operations_received_at=?",
            (older.isoformat(), older.isoformat(), older.isoformat(), older.isoformat()),
        )
    repository.save_bank_sync(
        run={
            "id": "run_partial_latest",
            "started_at": (now - timedelta(seconds=12)).isoformat(),
            "completed_at": now.isoformat(),
            "status": "partial",
            "accounts_status": "partial",
            "operations_status": "not_captured",
            "accounts_complete": 0,
            "operations_complete": 0,
            "account_rows_received": 15,
            "accounts_parsed": 11,
            "operation_rows_received": 0,
            "operations_parsed": 0,
            "operations_unusable": 0,
            "identity_conflicts": 0,
            "accounts_received_at": (now - timedelta(seconds=10)).isoformat(),
            "last_error_code": "operations_response_timeout",
            "last_error_stage": "operations",
            "last_error_message": "Bearer synthetic-test-token",
            "sync_duration_seconds": 12.0,
            "account_rejection_counts": {"invalid_account_row": 4},
        },
        accounts=[], transactions=[], balances=[], credits=[],
    )
    coordinator = LocalSyncCoordinator(
        database.parent / "desktop-sync-state.json",
        clock=lambda: (now - timedelta(seconds=13)).timestamp(),
    )
    assert coordinator.begin_manual_refresh()
    coordinator.finish_manual_refresh(
        {
            "stop_reason": "operations_response_timeout",
            "last_error_code": "operations_response_timeout",
            "last_error_stage": "operations",
            "sync_lifecycle": {
                "authorization_state": "authenticated",
                "operations_navigation_state": "reached",
                "operations_response_state": "timeout",
                "persistence_state": "not_started",
                "browser_session_state": "closed",
                "authorization_at": now.isoformat(),
                "secret": "must-not-cross-the-interface",
            },
            "performance_timings_ms": {
                "data_normalization": 1.25,
                "sqlite_transaction": 2.5,
                "unsafe_secret": 999,
            },
        },
        failed=True,
    )

    async def get_status() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            result = await session.call_tool("get_sync_status", {})
            assert not result.isError
            return result.structuredContent

    status = anyio.run(get_status)
    assert status["sync_state"] == "failed"
    assert status["last_attempt_at"].endswith("Z")
    assert status["last_accounts_success_at"].endswith("Z")
    assert status["last_operations_success_at"].startswith(older.isoformat()[:19])
    assert status["last_full_success_at"].startswith(older.isoformat()[:19])
    assert status["last_successful_at"] == status["last_full_success_at"]
    assert status["accounts_age_seconds"] < 300
    assert status["accounts_refresh_due"] is False
    assert status["operations_age_seconds"] > 300
    assert status["operations_refresh_due"] is True
    assert status["refresh_due"] is True
    assert status["age_seconds"] == status["operations_age_seconds"]
    assert status["is_stale"] is False
    assert status["last_error_code"] == "operations_response_timeout"
    assert status["last_error_stage"] == "operations"
    assert "DO_NOT_EXPOSE" not in status["last_error_message"]
    assert status["last_error_message"]
    assert status["sync_duration_seconds"] == 12.0
    assert status["account_rejection_counts"] == {"invalid_account_row": 4}
    assert status["sync_lifecycle"]["authorization_state"] == "authenticated"
    assert status["sync_lifecycle"]["operations_navigation_state"] == "reached"
    assert status["sync_lifecycle"]["operations_response_state"] == "timeout"
    assert status["sync_lifecycle"]["browser_session_state"] == "closed"
    assert status["sync_lifecycle"]["authorization_at"] == now.isoformat()
    assert "secret" not in status["sync_lifecycle"]
    assert status["performance_timings_ms"] == {
        "data_normalization": 1.25,
        "sqlite_transaction": 2.5,
    }
    assert status["package_version"] != "unknown"
    assert status["source_version"].startswith(status["package_version"] + "+source.")
    assert status["build_id"].startswith("easy-finance-")


@pytest.mark.parametrize("busy_method", ["get_access", "status"])
def test_mcp_sync_status_fails_closed_and_reports_access_read_contention(
    tmp_path, monkeypatch, busy_method,
) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)

    def busy(_self, *_args, **_kwargs):
        raise CoordinatorBusy("test lock")

    monkeypatch.setattr(LocalSyncCoordinator, busy_method, busy)

    async def get_status() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            result = await session.call_tool("get_sync_status", {})
            assert not result.isError
            return result.structuredContent

    status = anyio.run(get_status)
    assert status["pass_access_on"] is False
    assert status["access_status_reason"] == "coordinator_busy"
    assert status["scheduler_state"] == "unavailable"


def test_parallel_mcp_status_reads_are_safe(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)

    async def exercise() -> list[dict]:
        import asyncio

        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            first, second = await asyncio.gather(
                session.call_tool("get_sync_status", {}),
                session.call_tool("get_sync_status", {}),
            )
            assert not first.isError and not second.isError
            return [first.structuredContent, second.structuredContent]

    statuses = anyio.run(exercise)
    assert statuses[0]["last_attempt_at"] == statuses[1]["last_attempt_at"]


def test_read_only_mcp_supports_pre_v061_sync_run_schema(tmp_path) -> None:
    database = tmp_path / "legacy.sqlite3"
    _populate_database(database)
    repository = SQLiteRepository(database)
    new_columns = (
        "source", "accounts_received_at", "operations_received_at",
        "sync_duration_seconds", "last_error_code", "last_error_stage",
        "last_error_message", "account_rejection_counts", "operation_rejection_counts",
    )
    with repository._connect() as connection:
        for column in new_columns:
            connection.execute(f"ALTER TABLE sync_runs DROP COLUMN {column}")

    async def get_status() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            result = await session.call_tool("get_sync_status", {})
            assert not result.isError
            return result.structuredContent

    status = anyio.run(get_status)
    assert status["last_accounts_success_at"].endswith("Z")
    assert status["last_operations_success_at"].endswith("Z")
    assert status["sync_duration_seconds"] is not None


def test_read_only_repository_does_not_create_missing_database(tmp_path) -> None:
    database = tmp_path / "absent.sqlite3"

    repository = SQLiteRepository(database, read_only=True)

    with pytest.raises(sqlite3.OperationalError):
        repository.count_transactions()
    assert not database.exists()


def test_snapshot_tools_do_not_scan_full_transaction_summary(tmp_path, monkeypatch) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)

    def summary_must_not_run(_repository) -> dict:
        raise AssertionError("snapshot-only tools must not load transaction summaries")

    monkeypatch.setattr(SQLiteRepository, "summary", summary_must_not_run)
    server = create_mcp_server(database)
    tools = server._tool_manager._tools

    balances = tools["get_balances"].fn()
    debts = tools["get_debts"].fn()
    payments = tools["get_upcoming_payments"].fn()

    assert len(balances.items) == 1
    assert len(debts.items) == 1
    assert len(payments.items) == 1


def test_mcp_transaction_exposes_persisted_identity_uncertainty(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    account_id = _populate_database(database)
    repository = SQLiteRepository(database)
    transaction_id = str(repository.list_persisted_transactions()[0]["id"])
    with repository._connect() as connection, connection:
        connection.execute(
            """INSERT INTO historical_imports
            (import_id, source_kind, imported_at, rows_total, rows_new, rows_matched,
             rows_ambiguous, rows_conflict, importer_version)
            VALUES ('history-uncertain', 'xlsx', '2026-12-06T00:00:00+00:00',
                    1, 1, 0, 0, 0, 'test')"""
        )
        connection.execute(
            """INSERT INTO transaction_source_attributes
            (transaction_id, import_id, attributes_json, source_fingerprint)
            VALUES (?, 'history-uncertain', ?, 'synthetic')""",
            (transaction_id, '{"identity_uncertain": true}'),
        )
        connection.execute(
            "UPDATE transactions SET identity_uncertain = 1 WHERE id = ?",
            (transaction_id,),
        )

    async def read_transaction() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            result = await session.call_tool("get_transactions", {"account_id": account_id})
            assert not result.isError
            return result.structuredContent["items"][0]

    item = anyio.run(read_transaction)
    assert item["identity_uncertain"] is True


def test_mcp_balance_history_exposes_historical_statement_snapshots(tmp_path) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database)
    repository = SQLiteRepository(database)
    account_id = "acct_sber_history_001"
    repository.register_account(
        BankAccount(
            id=account_id,
            connection_id="statement-import",
            institution_id=InstitutionId.SBER,
            name="Synthetic Sber debit",
            account_type="debit",
            currency="RUB",
            account_number_masked="••••5555",
        )
    )
    with repository._connect() as connection, connection:
        connection.execute(
            """INSERT INTO historical_imports
            (import_id, source_kind, imported_at, rows_total, rows_new, rows_matched,
             rows_ambiguous, rows_conflict, importer_version)
            VALUES ('sber-history-import', 'pdf', '2026-12-06T00:00:00+00:00',
                    0, 0, 0, 0, 0, 'test')"""
        )
        connection.execute(
            """INSERT INTO historical_balance_snapshots
            (id, account_id, amount, currency, as_of, source_provider, import_id, source_origin)
            VALUES ('hbal_sber_1', ?, '25.50', 'RUB', '2026-12-01T00:00:00+00:00',
                    'sber', 'sber-history-import', 'page:1:y:42.0')""",
            (account_id,),
        )

    async def read_history() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            result = await session.call_tool("get_balance_history", {"account_id": account_id})
            assert not result.isError
            return result.structuredContent

    history = anyio.run(read_history)
    assert history["page"]["total"] == 1
    assert history["items"][0]["snapshot_amount"] == "25.50"
    assert history["items"][0]["snapshot_currency"] == "RUB"
    assert history["items"][0]["source_kind"] == "historical_statement"
    assert history["items"][0]["source_origin"] == "page:1:y:42.0"


@pytest.mark.parametrize("code", ["auth_required", "pin_required", "authorization_not_confirmed"])
def test_failed_auth_attempt_keeps_diagnostics_and_cached_data_age(tmp_path, code) -> None:
    database = tmp_path / "finance.sqlite3"
    _populate_database(database, stale=True)
    coordinator = LocalSyncCoordinator(database.parent / "desktop-sync-state.json")
    assert coordinator.begin_manual_refresh()
    coordinator.finish_manual_refresh({
        "stop_reason": code, "last_error_code": code,
        "last_error_stage": "authorization_form_detection",
    }, failed=True)

    async def status_call() -> dict:
        async with create_connected_server_and_client_session(
            create_mcp_server(database)
        ) as session:
            await session.initialize()
            response = await session.call_tool("get_sync_status", {})
            assert not response.isError
            return response.structuredContent

    result = anyio.run(status_call)
    assert result["last_error_code"] == code
    assert result["last_error_stage"] == "authorization_form_detection"
    assert result["last_error_message"]
    assert result["age_seconds"] >= 3 * 24 * 3600
    assert result["refresh_due"] is True
    assert result["is_stale"] is True

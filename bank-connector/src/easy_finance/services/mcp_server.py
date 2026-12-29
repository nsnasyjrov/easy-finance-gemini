"""Private stdio MCP view over the local, read-only finance database."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Annotated, Any, Literal, ParamSpec, TypeVar, cast

from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel, ConfigDict, Field

from easy_finance.build_info import get_build_info
from easy_finance.desktop.access_manager import access_record_is_active
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import (
    AUTOMATIC_BANK_SYNC_ENABLED,
    CoordinatorBusy,
    CoordinatorStateUnavailable,
    LocalSyncCoordinator,
)
from easy_finance.desktop.sync_scheduler import DEFAULT_SYNC_INTERVAL_SECONDS, SyncMode
from easy_finance.financial_domain.financial_memory import MemoryKind
from easy_finance.financial_domain.intelligence import overview_payload
from easy_finance.financial_domain.memory_workflow import MemoryChangeService
from easy_finance.financial_domain.orchestrator import FlowQuery, FlowReport, analyze_flows
from easy_finance.models import InstitutionId
from easy_finance.services.credit_history.persistence import (
    CreditImportService,
    CreditObligationStore,
)
from easy_finance.services.financial_reader import FinancialSQLiteReader
from easy_finance.storage.repository import SQLiteRepository

MAX_PAGE_SIZE = 500
MAX_PAGE_OFFSET = 1_000_000
STALE_AFTER = timedelta(hours=24)


class OutputModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DatasetState(OutputModel):
    data_as_of: datetime | None
    last_successful_at: datetime | None
    age_seconds: int | None
    is_complete: bool | None
    is_stale: bool | None
    refresh_due: bool
    refresh_ttl_seconds: int
    sync_state: str
    manual_authorization_required: bool
    completeness_note: str


class PageInfo(OutputModel):
    total: int
    limit: int
    offset: int
    data_state: DatasetState


class AccountItem(OutputModel):
    local_account_id: str
    institution_id: InstitutionId
    name: str
    account_type: str
    currency: str
    account_number_masked: str | None
    updated_at: datetime


class AccountPage(OutputModel):
    items: list[AccountItem]
    page: PageInfo


class BalanceItem(OutputModel):
    local_account_id: str
    institution_id: InstitutionId
    name: str
    account_type: str
    account_currency: str
    available_balance: Decimal | None
    available_currency: str | None
    money_amount: Decimal | None
    money_currency: str | None
    as_of: datetime


class BalanceList(OutputModel):
    items: list[BalanceItem]
    data_state: DatasetState


class TransactionItem(OutputModel):
    local_transaction_id: str
    local_account_id: str
    institution_id: InstitutionId
    occurred_at: datetime
    amount: Decimal
    currency: str
    direction: str
    account_amount: Decimal | None
    account_currency: str | None
    cashback_amount: Decimal | None
    operation_type: str | None
    category: str | None
    mcc: str | None
    analytics_included: bool | None
    identity_uncertain: bool
    description: str | None
    status: str


class TransactionPage(OutputModel):
    items: list[TransactionItem]
    page: PageInfo


class FlowTotal(OutputModel):
    currency: str
    direction: Literal["in", "out"]
    amount: Decimal


class CashflowResult(OutputModel):
    totals: list[FlowTotal]
    period_start: datetime | None
    period_end: datetime | None
    records_included: int
    records_excluded_by_status: int
    records_excluded_by_analytics: int
    records_excluded_by_direction: int
    data_state: DatasetState
    note: str


class DebtItem(OutputModel):
    local_account_id: str
    institution_id: InstitutionId
    name: str
    account_type: str
    credit_debt: Decimal | None
    debt_currency: str | None
    debt_amount: Decimal | None
    debt_amount_currency: str | None
    debt_balance: Decimal | None
    debt_balance_currency: str | None
    credit_limit: Decimal | None
    credit_limit_currency: str | None
    current_minimal_payment: Decimal | None
    current_minimal_payment_currency: str | None
    next_payment_amount: Decimal | None
    next_payment_currency: str | None
    next_payment_date: datetime | None
    grace_period_end_date: datetime | None
    remaining_payments_count: int | None
    past_due_debt: Decimal | None
    past_due_debt_currency: str | None
    goal_amount: Decimal | None
    goal_amount_currency: str | None
    as_of: datetime


class DebtList(OutputModel):
    items: list[DebtItem]
    credit_history_obligations: list[CreditHistoryObligation]
    bank_collection_scope: str
    credit_history_collection_scope: str
    data_state: DatasetState
    note: str


class CreditHistoryObligation(OutputModel):
    contract_id: str
    creditor_id: str
    debt_type: str
    currency: str
    balance: Decimal | None
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None
    overdue: Decimal | None
    credit_limit: Decimal | None
    utilization: Decimal | None
    effective_date: date | None
    observed_date: date | None
    source_ref: str | None
    closed: bool | None
    nominal_annual_rate: Decimal | None
    nominal_rate_effective_date: date | None
    nominal_rate_evidence_refs: list[str]
    nominal_rate_conflict: bool
    effective_cost: Decimal | None
    effective_cost_effective_date: date | None
    effective_cost_evidence_refs: list[str]
    effective_cost_conflict: bool
    conflict: bool
    incomplete: bool
    source: str
    data_as_of: date | None


class ConfirmedCreditPayment(OutputModel):
    id: str
    contract_id: str
    creditor_id: str
    due_date: date
    amount: Decimal
    currency: str
    evidence_ref: str
    evidence_refs: list[str]
    provenance: list[dict[str, str]]
    source_document: str
    conflict: bool


class UpcomingPayment(OutputModel):
    local_account_id: str
    institution_id: InstitutionId
    name: str
    payment_date: datetime
    amount: Decimal | None
    currency: str | None
    obligations_unknown: bool


class UpcomingPaymentList(OutputModel):
    items: list[UpcomingPayment]
    confirmed_credit_history: list[ConfirmedCreditPayment]
    bank_collection_scope: str
    credit_history_collection_scope: str
    data_state: DatasetState
    note: str


class BalanceHistoryItem(OutputModel):
    local_account_id: str
    institution_id: InstitutionId
    available_balance: Decimal | None
    available_currency: str | None
    money_amount: Decimal | None
    money_currency: str | None
    as_of: datetime
    source_kind: Literal["sync", "historical_statement"]
    snapshot_amount: Decimal | None
    snapshot_currency: str | None
    source_origin: str | None


class BalanceHistoryPage(OutputModel):
    items: list[BalanceHistoryItem]
    page: PageInfo


class SyncStatus(OutputModel):
    status: str
    completed_at: datetime | None
    last_successful_at: datetime | None
    age_seconds: int | None
    is_stale: bool | None
    accounts_complete: bool | None
    operations_complete: bool | None
    account_rows_received: int
    accounts_parsed: int
    operation_rows_received: int
    operations_parsed: int
    operations_unusable: int
    identity_conflicts: int
    transactions_total: int
    sync_state: str
    manual_authorization_required: bool
    refresh_due: bool
    refresh_ttl_seconds: int
    last_attempt_at: datetime | None
    last_accounts_success_at: datetime | None
    last_operations_success_at: datetime | None
    last_full_success_at: datetime | None
    accounts_age_seconds: int | None
    operations_age_seconds: int | None
    accounts_refresh_due: bool
    operations_refresh_due: bool
    last_error_code: str | None
    last_error_stage: str | None
    last_error_message: str | None
    sync_duration_seconds: float | None
    account_rejection_counts: dict[str, int]
    operation_rejection_counts: dict[str, int]
    sync_mode: str = "scheduled"
    sync_interval_seconds: int = DEFAULT_SYNC_INTERVAL_SECONDS
    scheduler_state: str = "stopped"
    scheduler_reason: str | None = None
    scheduler_consecutive_failures: int = 0
    user_action_required: bool = False
    last_sync_run_id: str | None = None
    last_sync_outcome: str | None = None
    pass_access_on: bool = False
    access_expires_at: datetime | None = None
    access_remaining_seconds: int = 0
    access_indefinite: bool = False
    access_status_reason: str | None = None
    next_scheduled_sync_at: datetime | None = None
    last_sync_peak_ram_mb: float | None = None
    last_sync_average_cpu_percent: float | None = None
    last_sync_peak_process_count: int | None = None
    performance_timings_ms: dict[str, float] = Field(default_factory=dict)
    package_version: str = "unknown"
    source_version: str = "unknown"
    build_id: str = "unknown"
    source_hash: str = "unknown"
    sync_lifecycle: dict[str, str | None] = Field(default_factory=dict)
    stage_events: list[dict[str, str | None]] = Field(default_factory=list)
    authorization_diagnostics: list[dict[str, str | int | None]] = Field(default_factory=list)
    last_sync_build_info: dict[str, str] = Field(default_factory=dict)


class RefreshRequestResult(OutputModel):
    accepted: bool
    state: str
    automatic_bank_sync_enabled: bool
    request_id: str | None = None


class RefreshStatus(OutputModel):
    request_id: str
    state: str
    created_at: datetime | None = None
    completed_at: datetime | None = None
    run_id: str | None = None


class MemoryConfirmation(OutputModel):
    decision: Annotated[str, Field(min_length=1, max_length=32)]


class CreditImportConfirmation(OutputModel):
    decision: Annotated[str, Field(min_length=1, max_length=48)]


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _audited_handler(
    coordinator: LocalSyncCoordinator,
) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    def decorate(function: Callable[_P, _T]) -> Callable[_P, _T]:
        @wraps(function)
        def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            try:
                result = function(*args, **kwargs)
            except Exception:
                coordinator.record_mcp_handler(tool_name=function.__name__, succeeded=False)
                raise
            coordinator.record_mcp_handler(tool_name=function.__name__, succeeded=True)
            return result
        return wrapped
    return decorate


class FinancialSummary(OutputModel):
    accounts_total: int
    transactions_total: int
    gross_flows: list[FlowTotal]
    latest_balances: list[BalanceItem]
    latest_credit_snapshots: list[DebtItem]
    sync_status: SyncStatus
    note: str


def _utc_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _decimal(value: object) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _optional_string(value: object) -> str | None:
    return None if value is None else str(value)


def _flow_direction(value: object) -> Literal["in", "out"] | None:
    direction = str(value)
    if direction in ("in", "out"):
        return cast(Literal["in", "out"], direction)
    return None


def _flow_total(row: dict[str, object]) -> FlowTotal | None:
    direction = _flow_direction(row["direction"])
    if direction is None:
        return None
    return FlowTotal(
        currency=str(row["currency"]),
        direction=direction,
        amount=Decimal(str(row["amount"])),
    )


def _validate_period(start: datetime | None, end: datetime | None) -> None:
    for value in (start, end):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("period boundaries must include a timezone")
    if start is not None and end is not None and start >= end:
        raise ValueError("period_start must be earlier than period_end")


def _page_bounds(limit: int, offset: int) -> None:
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    if not 0 <= offset <= MAX_PAGE_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_PAGE_OFFSET}")


def _dataset_state(
    repository: SQLiteRepository,
    coordinator: LocalSyncCoordinator,
    field: str,
) -> DatasetState:
    latest = repository.latest_sync()
    successful = repository.latest_dataset_sync(field)
    complete_field = f"{field}_complete"
    now = datetime.now(UTC)
    successful_at = _dataset_timestamp(successful, field)
    age = int((now - successful_at).total_seconds()) if successful_at else None
    complete_value = successful.get(complete_field) if successful else None
    attempt_at = _utc_datetime(latest.get("started_at")) if latest else None
    sync_state = coordinator.status(last_sync_at=attempt_at)
    ttl = int(str(sync_state["ttl_seconds"]))
    return DatasetState(
        data_as_of=successful_at,
        last_successful_at=successful_at,
        age_seconds=age,
        is_complete=bool(complete_value) if complete_value is not None else None,
        is_stale=age > STALE_AFTER.total_seconds() if age is not None else None,
        refresh_due=age is None or age > ttl,
        refresh_ttl_seconds=ttl,
        sync_state=str(sync_state["sync_state"]),
        manual_authorization_required=bool(sync_state["manual_authorization_required"]),
        completeness_note=(
            "Latest captured dataset flag; it does not prove complete bank history."
        ),
    )


def _sync_status(
    repository: SQLiteRepository,
    coordinator: LocalSyncCoordinator,
) -> SyncStatus:
    latest = repository.latest_sync()
    successful = repository.latest_successful_sync()
    completed_at = _utc_datetime(latest.get("completed_at")) if latest else None
    database_attempt_at = _utc_datetime(latest.get("started_at")) if latest else None
    last_accounts = repository.latest_dataset_sync("accounts")
    last_operations = repository.latest_dataset_sync("operations")
    accounts_at = _dataset_timestamp(last_accounts, "accounts")
    operations_at = _dataset_timestamp(last_operations, "operations")
    full_success_at = _utc_datetime(successful.get("completed_at")) if successful else None
    # Dataset receipts measure freshness. An unsuccessful attempt cannot renew them.
    data_at = min(accounts_at, operations_at) if accounts_at and operations_at else None
    sync_state = coordinator.status(last_sync_at=data_at)
    coordinator_attempt_at = _utc_datetime(sync_state.get("last_attempt_at"))
    coordinator_is_newer = (
        coordinator_attempt_at is not None
        and (database_attempt_at is None or coordinator_attempt_at > database_attempt_at)
    )
    last_attempt_at = (
        coordinator_attempt_at if coordinator_is_newer else database_attempt_at
    )
    if coordinator_is_newer:
        completed_at = _utc_datetime(sync_state.get("last_sync_completed_at"))
    elif completed_at is None:
        completed_at = _utc_datetime(sync_state.get("last_sync_completed_at"))
    now = datetime.now(UTC)

    def age_of(value: datetime | None) -> int | None:
        return int((now - value).total_seconds()) if value else None

    age = age_of(data_at)
    accounts_age = age_of(accounts_at)
    operations_age = age_of(operations_at)
    ttl = int(str(sync_state["ttl_seconds"]))
    accounts_due = accounts_age is None or accounts_age > ttl
    operations_due = operations_age is None or operations_age > ttl
    account_rejections = _safe_rejection_counts(
        latest.get("account_rejection_counts") if latest else None
    )
    operation_rejections = _safe_rejection_counts(
        latest.get("operation_rejection_counts") if latest else None
    )
    if coordinator_is_newer:
        error_code = _safe_error_code(sync_state.get("last_error_code"))
        error_stage = _safe_error_stage(sync_state.get("last_error_stage"))
    else:
        error_code = _safe_error_code(latest.get("last_error_code") if latest else None)
        error_stage = _safe_error_stage(latest.get("last_error_stage") if latest else None)
    row = latest or {}
    status_value = row.get("status")
    if coordinator_is_newer:
        status_value = (
            "failed"
            if sync_state.get("sync_state") == "failed"
            else "running"
            if sync_state.get("in_progress")
            else "not_persisted"
        )
    elif not isinstance(status_value, str):
        status_value = "not_run"
    return SyncStatus(
        status=status_value,
        completed_at=completed_at,
        last_successful_at=full_success_at,
        age_seconds=age,
        is_stale=(
            any(value is not None and value > STALE_AFTER.total_seconds()
                for value in (accounts_age, operations_age))
            if accounts_age is not None or operations_age is not None else None
        ),
        accounts_complete=bool(row["accounts_complete"]) if "accounts_complete" in row else None,
        operations_complete=bool(row["operations_complete"])
        if "operations_complete" in row else None,
        account_rows_received=int(row.get("account_rows_received", 0)),
        accounts_parsed=int(row.get("accounts_parsed", 0)),
        operation_rows_received=int(row.get("operation_rows_received", 0)),
        operations_parsed=int(row.get("operations_parsed", 0)),
        operations_unusable=int(row.get("operations_unusable", 0)),
        identity_conflicts=int(row.get("identity_conflicts", 0)),
        transactions_total=repository.count_transactions(),
        sync_state=str(sync_state["sync_state"]),
        manual_authorization_required=bool(sync_state["manual_authorization_required"]),
        refresh_due=accounts_due or operations_due,
        refresh_ttl_seconds=ttl,
        last_attempt_at=last_attempt_at,
        last_accounts_success_at=accounts_at,
        last_operations_success_at=operations_at,
        last_full_success_at=full_success_at,
        accounts_age_seconds=accounts_age,
        operations_age_seconds=operations_age,
        accounts_refresh_due=accounts_due,
        operations_refresh_due=operations_due,
        last_error_code=error_code,
        last_error_stage=error_stage,
        last_error_message=_error_message(error_code),
        sync_duration_seconds=(
            cast(float | None, sync_state.get("sync_duration_seconds"))
            if coordinator_is_newer
            else _sync_duration(row) if latest is not None else None
        ),
        account_rejection_counts=account_rejections,
        operation_rejection_counts=operation_rejections,
        performance_timings_ms=cast(
            dict[str, float], sync_state.get("last_sync_performance_timings_ms", {})
        ),
        sync_lifecycle=cast(
            dict[str, str | None], sync_state.get("last_sync_lifecycle", {})
        ),
        stage_events=cast(
            list[dict[str, str | None]], sync_state.get("last_sync_stage_events", [])
        ),
        authorization_diagnostics=cast(
            list[dict[str, str | int | None]],
            sync_state.get("last_sync_authorization_diagnostics", []),
        ),
        last_sync_build_info=cast(
            dict[str, str], sync_state.get("last_sync_build_info", {})
        ),
    )


def _unavailable_sync_status(ttl_seconds: int, reason: str) -> SyncStatus:
    build = get_build_info()
    return SyncStatus(
        status="unavailable", completed_at=None, last_successful_at=None,
        age_seconds=None, is_stale=None, accounts_complete=None, operations_complete=None,
        account_rows_received=0, accounts_parsed=0, operation_rows_received=0,
        operations_parsed=0, operations_unusable=0, identity_conflicts=0,
        transactions_total=0, sync_state="unavailable", manual_authorization_required=False,
        refresh_due=False, refresh_ttl_seconds=ttl_seconds, last_attempt_at=None,
        last_accounts_success_at=None, last_operations_success_at=None,
        last_full_success_at=None, accounts_age_seconds=None, operations_age_seconds=None,
        accounts_refresh_due=False, operations_refresh_due=False, last_error_code=None,
        last_error_stage=None, last_error_message="Локальное состояние синхронизации недоступно.",
        sync_duration_seconds=None, account_rejection_counts={}, operation_rejection_counts={},
        scheduler_state="unavailable", pass_access_on=False, access_status_reason=reason,
        package_version=build.package_version, source_version=build.source_version,
        build_id=build.build_id, source_hash=build.source_hash,
    )


def _dataset_timestamp(row: dict[str, object] | None, field: str) -> datetime | None:
    if row is None:
        return None
    received_at = row.get(f"{field}_received_at")
    if isinstance(received_at, str):
        return _utc_datetime(received_at)
    if row.get(f"{field}_status") in {"success", "partial"}:
        return _utc_datetime(row.get("completed_at"))
    return None


def _sync_duration(row: dict[str, object]) -> float | None:
    value = row.get("sync_duration_seconds")
    if isinstance(value, (int, float)):
        return float(value)
    started = _utc_datetime(row.get("started_at"))
    completed = _utc_datetime(row.get("completed_at"))
    if started is None or completed is None:
        return None
    return max(0.0, (completed - started).total_seconds())


_SAFE_ERROR_CODES = {
    "auth_required", "pin_required", "authorization_not_confirmed",
    "authentication_provider_error", "quick_login_form_not_detected",
    "t_id_credential_missing", "t_id_form_not_ready",
    "authorization_timeout", "additional_verification_required", "session_expired",
    "invalid_credentials",
    "access_denied", "unexpected_response", "invalid_response",
    "accounts_response_timeout", "operations_response_timeout",
    "accounts_manual_navigation_cancelled", "operations_manual_navigation_cancelled",
    "accounts_navigation_unavailable",
    "browser_error", "accounts_not_captured", "operations_not_captured",
    "local_capture_error",
}
_SAFE_ERROR_STAGES = {
    "authorization_check", "authorization_form_detection", "credential_authentication",
    "manual_authorization", "operations_navigation", "accounts_response_wait",
    "operations_response_wait",
    "start_playwright", "launch_firefox_context", "install_network_guard",
    "open_sync_login", "open_bank_homepage", "automated_auth_and_navigation",
    "close_browser_context", "accounts", "operations", "authorization", "capture",
    "accounts_navigation",
}


def _safe_error_code(value: object) -> str | None:
    return value if isinstance(value, str) and value in _SAFE_ERROR_CODES else None


def _safe_error_stage(value: object) -> str | None:
    return value if isinstance(value, str) and value in _SAFE_ERROR_STAGES else None


def _safe_rejection_counts(value: object) -> dict[str, int]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    if not isinstance(value, dict):
        return {}
    return {
        key: count
        for key, count in sorted(value.items())
        if isinstance(key, str) and key.replace("_", "").isalnum()
        and len(key) <= 64 and isinstance(count, int) and not isinstance(count, bool)
        and count >= 0
    }


def _error_message(code: str | None) -> str | None:
    messages = {
        "auth_required": "Требуется штатный вход в банк.",
        "pin_required": "Банк ожидает обычный шаг ввода PIN.",
        "authorization_not_confirmed": "Авторизация не подтверждена интерфейсом банка.",
        "authentication_provider_error": "Локальный шаг авторизации не завершён.",
        "quick_login_form_not_detected": "Форма быстрого входа не обнаружена.",
        "t_id_credential_missing": "Локальная запись быстрого входа отсутствует.",
        "t_id_form_not_ready": "Форма быстрого входа не готова.",
        "invalid_credentials": (
            "Тестовые учётные данные отклонены; требуется исправить их и повторно "
            "подтвердить локальный доступ."
        ),
        "authorization_timeout": "Вход в банк не был завершён до истечения времени ожидания.",
        "additional_verification_required": "Банк запросил дополнительную проверку.",
        "session_expired": "Сессия банка истекла; требуется ручной вход.",
        "access_denied": "Банк отказал в доступе; проверьте состояние сессии вручную.",
        "unexpected_response": "Банк вернул неожиданный ответ; синхронизация остановлена.",
        "invalid_response": "Ответ банка не прошёл проверку формата.",
        "accounts_response_timeout": "Не получен ответ раздела счетов за отведённое время.",
        "operations_response_timeout": "Не получен ответ раздела операций за отведённое время.",
        "accounts_manual_navigation_cancelled": "Раздел счетов не был открыт вручную.",
        "operations_manual_navigation_cancelled": "Раздел операций не был открыт вручную.",
        "browser_error": "Возникла ошибка браузера; подробности не сохранены.",
        "accounts_not_captured": "Данные счетов не были получены.",
        "operations_not_captured": "Данные операций не были получены.",
        "local_capture_error": "Локальная ошибка запуска сбора; чувствительные подробности скрыты.",
    }
    return messages.get(code) if code else None


def _account(row: dict[str, object]) -> AccountItem:
    return AccountItem(
        local_account_id=str(row["id"]),
        institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
        name=str(row["name"]),
        account_type=str(row["account_type"]),
        currency=str(row["currency"]),
        account_number_masked=(
            str(row["account_number_masked"])
            if row.get("account_number_masked") is not None else None
        ),
        updated_at=_utc_datetime(row["updated_at"]) or datetime.now(UTC),
    )


def _balance(row: dict[str, object]) -> BalanceItem:
    return BalanceItem(
        local_account_id=str(row["account_id"]),
        institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
        name=str(row["name"]),
        account_type=str(row["account_type"]),
        account_currency=str(row["currency"]),
        available_balance=_decimal(row.get("available_balance")),
        available_currency=(
            str(row["available_currency"]) if row.get("available_currency") is not None else None
        ),
        money_amount=_decimal(row.get("money_amount")),
        money_currency=str(row["money_currency"]) if row.get("money_currency") else None,
        as_of=_utc_datetime(row["as_of"]) or datetime.now(UTC),
    )


def _debt(row: dict[str, object]) -> DebtItem:
    return DebtItem(
        local_account_id=str(row["account_id"]),
        institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
        name=str(row["name"]),
        account_type=str(row["account_type"]),
        credit_debt=_decimal(row.get("credit_debt")),
        debt_currency=_optional_string(row.get("debt_currency")),
        debt_amount=_decimal(row.get("debt_amount")),
        debt_amount_currency=_optional_string(row.get("debt_amount_currency")),
        debt_balance=_decimal(row.get("debt_balance")),
        debt_balance_currency=_optional_string(row.get("debt_balance_currency")),
        credit_limit=_decimal(row.get("credit_limit")),
        credit_limit_currency=_optional_string(row.get("credit_limit_currency")),
        current_minimal_payment=_decimal(row.get("current_minimal_payment")),
        current_minimal_payment_currency=_optional_string(
            row.get("current_minimal_payment_currency")
        ),
        next_payment_amount=_decimal(row.get("next_payment_amount")),
        next_payment_currency=_optional_string(row.get("next_payment_currency")),
        next_payment_date=_utc_datetime(row.get("next_payment_date")),
        grace_period_end_date=_utc_datetime(row.get("grace_period_end_date")),
        remaining_payments_count=(
            int(str(row["remaining_payments_count"]))
            if row.get("remaining_payments_count") is not None else None
        ),
        past_due_debt=_decimal(row.get("past_due_debt")),
        past_due_debt_currency=_optional_string(row.get("past_due_debt_currency")),
        goal_amount=_decimal(row.get("goal_amount")),
        goal_amount_currency=_optional_string(row.get("goal_amount_currency")),
        as_of=_utc_datetime(row["as_of"]) or datetime.now(UTC),
    )


def _financial_assessment(report: FlowReport) -> dict[str, str]:
    resolved_reasons = {
        "income", "purchase", "financial_expense", "debt_movement",
        "capital_movement", "internal_transfer",
    }
    eligible = [
        decision for decision in report.audit.decisions
        if decision.status not in {"failed", "pending"}
    ]
    resolved = sum(decision.reason in resolved_reasons for decision in eligible)
    if not eligible or resolved == 0:
        classification = "unclassified"
    elif resolved < len(eligible) or report.audit.missing_ids or report.audit.unexpected_ids:
        classification = "partial"
    else:
        classification = "classified"
    if "financial_memory_unavailable" in report.issues:
        if classification == "classified":
            classification = "partial"
    if "financial_memory_conflict" in report.issues and classification == "classified":
        classification = "partial"
    return {
        "technical_correctness": "computed",
        "source_completeness": "unknown",
        "bank_reconciliation": "not_provided",
        "economic_classification": classification,
    }


def create_mcp_server(database: Path) -> FastMCP:
    """Build the read-only server; construction never creates or migrates a database."""
    repository = SQLiteRepository(database, read_only=True)
    settings = DesktopSettings(database.parent / "desktop-settings.json")
    coordinator = LocalSyncCoordinator(
        database.parent / "desktop-sync-state.json", ttl_seconds=settings.ttl_seconds()
    )
    try:
        memory = MemoryChangeService(database.parent / "financial-memory.sqlite3")
    except (OSError, sqlite3.Error):
        memory = None
    try:
        credit_import = CreditImportService(database.parent / "financial-memory.sqlite3")
        credit_history: CreditObligationStore | None = credit_import.store
    except (OSError, sqlite3.Error):
        credit_import = None
        credit_history = None

    def require_memory() -> MemoryChangeService:
        if memory is None:
            raise RuntimeError("financial memory is unavailable")
        return memory

    def dataset_state(field: str) -> DatasetState:
        coordinator.ttl_seconds = settings.ttl_seconds()
        value = _dataset_state(repository, coordinator, field)
        mode = settings.sync_mode()
        try:
            access = coordinator.get_access()
            locally_authorized = access_record_is_active(
                access, monotonic_now=time.monotonic()
            )
        except CoordinatorBusy:
            locally_authorized = False
        except (CoordinatorStateUnavailable, OSError):
            locally_authorized = False
        if (
            value.refresh_due
            and locally_authorized
            and not value.manual_authorization_required
            and not settings.automatic_sync_paused()
            and mode in {SyncMode.HYBRID, SyncMode.ON_DEMAND}
        ):
            coordinator.request_from_mcp(locally_enabled=settings.allow_mcp_refresh_requests())
        return value

    def current_sync_status() -> SyncStatus:
        coordinator.ttl_seconds = settings.ttl_seconds()
        try:
            value = _sync_status(repository, coordinator)
        except CoordinatorBusy:
            return _unavailable_sync_status(settings.ttl_seconds(), "coordinator_busy")
        except (CoordinatorStateUnavailable, OSError):
            return _unavailable_sync_status(settings.ttl_seconds(), "state_unavailable")
        try:
            state = coordinator.status(last_sync_at=None)
            access = coordinator.get_access()
            access_reason = None
        except CoordinatorBusy:
            return value.model_copy(update={
                "pass_access_on": False, "access_expires_at": None,
                "access_remaining_seconds": 0, "access_indefinite": False,
                "access_status_reason": "coordinator_busy", "scheduler_state": "unavailable",
            })
        except (CoordinatorStateUnavailable, OSError):
            return value.model_copy(update={
                "pass_access_on": False, "access_expires_at": None,
                "access_remaining_seconds": 0, "access_indefinite": False,
                "access_status_reason": "state_unavailable", "scheduler_state": "unavailable",
            })
        expiry = access.get("expires_at")
        monotonic_expiry = access.get("monotonic_expires_at")
        now_wall = datetime.now(UTC).timestamp()
        now_monotonic = time.monotonic()
        authorized = access_record_is_active(
            access, monotonic_now=now_monotonic
        )
        remaining = (
            max(0, int(float(monotonic_expiry) - now_monotonic))
            if authorized and isinstance(expiry, (int, float))
            and isinstance(monotonic_expiry, (int, float))
            else 0
        )
        mode = settings.sync_mode()
        next_epoch = state.get("next_scheduled_sync_epoch")
        next_sync = (
            datetime.fromtimestamp(float(cast(float, next_epoch)), UTC)
            if isinstance(next_epoch, (int, float)) and not isinstance(next_epoch, bool)
            else None
        )
        return value.model_copy(update={
            "package_version": get_build_info().package_version,
            "source_version": get_build_info().source_version,
            "build_id": get_build_info().build_id,
            "source_hash": get_build_info().source_hash,
            "sync_mode": mode.value,
            "sync_interval_seconds": settings.sync_interval_seconds(),
            "scheduler_state": str(state.get("scheduler_state", "stopped")),
            "scheduler_reason": cast(str | None, state.get("scheduler_reason")),
            "scheduler_consecutive_failures": (
                state["scheduler_consecutive_failures"]
                if isinstance(state.get("scheduler_consecutive_failures"), int)
                and not isinstance(state.get("scheduler_consecutive_failures"), bool)
                else 0
            ),
            "user_action_required": bool(state.get("manual_authorization_required")),
            "last_sync_run_id": cast(str | None, state.get("last_sync_run_id")),
            "last_sync_outcome": cast(str | None, state.get("last_sync_outcome")),
            "pass_access_on": authorized,
            "access_expires_at": (
                datetime.fromtimestamp(now_wall + remaining, UTC)
                if authorized and not access.get("indefinite") else None
            ),
            "access_remaining_seconds": remaining,
            "access_indefinite": authorized and access.get("indefinite") is True,
            "access_status_reason": access_reason,
            "next_scheduled_sync_at": next_sync,
            "last_sync_peak_ram_mb": cast(float | None, state.get("last_sync_peak_ram_mb")),
            "last_sync_average_cpu_percent": cast(
                float | None, state.get("last_sync_average_cpu_percent")
            ),
            "last_sync_peak_process_count": cast(
                int | None, state.get("last_sync_peak_process_count")
            ),
        })
    server = FastMCP(
        "Easy Finance",
        instructions=(
            "Private local financial data. Reads are read-only; financial-memory and "
            "credit-history changes require exact preview, explicit user confirmation, and apply. "
            "Gross inflows are not income, gross outflows are not expenses, and captured history "
            "may be incomplete."
        ),
        log_level="WARNING",
    )
    audit_handler = _audited_handler(coordinator)

    @server.tool()
    @audit_handler
    def get_accounts(
        institution_id: InstitutionId | None = None,
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = 100,
        offset: Annotated[int, Field(ge=0, le=MAX_PAGE_OFFSET)] = 0,
    ) -> AccountPage:
        """List saved bank products using opaque local account IDs."""
        _page_bounds(limit, offset)
        rows = repository.list_accounts(
            institution_id=institution_id, limit=limit, offset=offset
        )
        return AccountPage(
            items=[_account(row) for row in rows],
            page=PageInfo(
                total=repository.count_accounts(institution_id=institution_id),
                limit=limit, offset=offset,
                data_state=dataset_state("accounts"),
            ),
        )

    @server.tool()
    @audit_handler
    def get_balances(institution_id: InstitutionId | None = None) -> BalanceList:
        """Return latest known balances, keeping available balance and money amount distinct."""
        rows = repository.latest_balance_snapshots(institution_id=institution_id)
        return BalanceList(
            items=[_balance(row) for row in rows],
            data_state=dataset_state("accounts"),
        )

    @server.tool()
    @audit_handler
    def get_transactions(
        period_start: datetime | None = None,
        period_end: datetime | None = None,
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
        direction: Literal["in", "out"] | None = None,
        status: Annotated[str | None, Field(max_length=32)] = None,
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = 100,
        offset: Annotated[int, Field(ge=0, le=MAX_PAGE_OFFSET)] = 0,
    ) -> TransactionPage:
        """Page transactions filtered by UTC period, local account ID, direction and status."""
        _validate_period(period_start, period_end)
        _page_bounds(limit, offset)
        if account_id is not None and not account_id.startswith("acct_"):
            raise ValueError("account_id must be a local account ID from get_accounts")
        rows = repository.list_persisted_transactions(
            period_start, period_end, account_id=account_id, direction=direction,
            institution_id=institution_id, status=status, limit=limit, offset=offset,
        )
        items = [
            TransactionItem(
                local_transaction_id=str(row["id"]),
                local_account_id=str(row["account_id"]),
                institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
                occurred_at=_utc_datetime(row["occurred_at"]) or datetime.now(UTC),
                amount=Decimal(str(row["amount"])),
                currency=str(row["currency"]),
                direction=str(row["direction"]),
                account_amount=_decimal(row.get("account_amount")),
                account_currency=(
                    str(row["account_currency"]) if row.get("account_currency") else None
                ),
                cashback_amount=_decimal(row.get("cashback_amount")),
                operation_type=(
                    str(row["operation_type"]) if row.get("operation_type") else None
                ),
                category=str(row["category"]) if row.get("category") else None,
                mcc=str(row["mcc"]) if row.get("mcc") else None,
                analytics_included=(
                    bool(row["analytics_included"])
                    if row.get("analytics_included") is not None else None
                ),
                identity_uncertain=bool(row.get("identity_uncertain", False)),
                description=(str(row["description"]) if row.get("description") else None),
                status=str(row["status"]),
            )
            for row in rows
        ]
        total = repository.count_persisted_transactions(
            period_start, period_end, account_id=account_id,
            institution_id=institution_id, direction=direction, status=status,
        )
        return TransactionPage(
            items=items,
            page=PageInfo(
                total=total, limit=limit, offset=offset,
                data_state=dataset_state("operations"),
            ),
        )

    @server.tool()
    @audit_handler
    def get_cashflow(
        period_start: datetime | None = None,
        period_end: datetime | None = None,
        institution_id: InstitutionId | None = None,
    ) -> CashflowResult:
        """Aggregate gross recorded inflows and outflows; does not classify income or expenses."""
        _validate_period(period_start, period_end)
        rows = repository.list_persisted_transactions(
            period_start, period_end, institution_id=institution_id
        )
        totals: dict[tuple[str, Literal["in", "out"]], Decimal] = {}
        included = 0
        excluded_by_status = 0
        excluded_analytics = 0
        excluded_by_direction = 0
        for row in rows:
            if str(row["status"]).casefold() != "ok":
                excluded_by_status += 1
                continue
            if row.get("analytics_included") == 0:
                excluded_analytics += 1
                continue
            direction = _flow_direction(row["direction"])
            if direction is None:
                excluded_by_direction += 1
                continue
            key = (str(row["currency"]), direction)
            totals[key] = totals.get(key, Decimal(0)) + abs(Decimal(str(row["amount"])))
            included += 1
        return CashflowResult(
            totals=[
                FlowTotal(currency=currency, direction=direction, amount=amount)
                for (currency, direction), amount in sorted(totals.items())
            ],
            period_start=_utc_datetime(period_start.isoformat()) if period_start else None,
            period_end=_utc_datetime(period_end.isoformat()) if period_end else None,
            records_included=included,
            records_excluded_by_status=excluded_by_status,
            records_excluded_by_analytics=excluded_analytics,
            records_excluded_by_direction=excluded_by_direction,
            data_state=dataset_state("operations"),
            note="Gross flows are not classified as income, expenses, or internal transfers.",
        )

    @server.tool()
    @audit_handler
    def get_economic_overview(
        period_start: date,
        period_end: date,
        timezone: Annotated[str, Field(min_length=1, max_length=128)],
        institution_id: InstitutionId | None = None,
    ) -> str:
        """Return classified observed flows as JSON with separate evidence assessments."""
        query = FlowQuery(period_start, period_end, timezone)
        batch = FinancialSQLiteReader(
            database,
            institution_id=institution_id,
            memory_database=database.parent / "financial-memory.sqlite3",
        ).load_flows(
            (query,)
        )[0]
        report = analyze_flows(batch)
        payload = overview_payload(report)
        payload["assessment"] = _financial_assessment(report)
        sync_status = current_sync_status()
        payload["freshness"] = {
            "sync_status": sync_status.status,
            "sync_state": sync_status.sync_state,
            "last_attempt_at": (
                sync_status.last_attempt_at.isoformat()
                if sync_status.last_attempt_at is not None
                else None
            ),
            "last_successful_at": (
                sync_status.last_successful_at.isoformat()
                if sync_status.last_successful_at is not None
                else None
            ),
            "accounts_data_as_of": (
                sync_status.last_accounts_success_at.isoformat()
                if sync_status.last_accounts_success_at is not None
                else None
            ),
            "operations_data_as_of": (
                sync_status.last_operations_success_at.isoformat()
                if sync_status.last_operations_success_at is not None
                else None
            ),
            "accounts_age_seconds": sync_status.accounts_age_seconds,
            "operations_age_seconds": sync_status.operations_age_seconds,
            "accounts_complete": sync_status.accounts_complete,
            "operations_complete": sync_status.operations_complete,
            "accounts_refresh_due": sync_status.accounts_refresh_due,
            "operations_refresh_due": sync_status.operations_refresh_due,
            "refresh_ttl_seconds": sync_status.refresh_ttl_seconds,
        }
        expected_count = len(batch.expected_ids or ())
        payload["source_scope"] = {
            "kind": "local_persisted_transactions",
            "period_start": query.start.isoformat(),
            "period_end_exclusive": query.end.isoformat(),
            "timezone": query.timezone,
            "institution_filter": institution_id.value if institution_id else "all",
            "expected_records": expected_count,
            "represented_records": len(batch.rows),
            "unrepresented_records": max(0, expected_count - len(batch.rows)),
            "completeness": "unknown",
            "bank_reconciliation": "not_provided",
            "classification_signals": {
                "persisted_category": sum(
                    row.fact.persisted_category is not None for row in batch.rows
                ),
                "default_category": sum(bool(row.fact.bank_category) for row in batch.rows),
                "user_category": sum(row.fact.user_category is not None for row in batch.rows),
                "operation_type": sum(row.fact.operation_type is not None for row in batch.rows),
                "mcc": sum(row.mcc is not None for row in batch.rows),
            },
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @server.tool()
    @audit_handler
    def get_financial_memory() -> str:
        """Read confirmed financial memory, including append-only revision history."""
        store = require_memory()
        return json.dumps(
            [
                {
                    "id": entry.id,
                    "key": entry.key,
                    "kind": entry.kind.value,
                    "value": json.loads(entry.value) if entry.value is not None else None,
                    "confirmed_at": entry.confirmed_at.isoformat(),
                    "supersedes": entry.supersedes,
                }
                for entry in store.history()
            ],
            ensure_ascii=False,
            sort_keys=True,
        )

    @server.tool()
    @audit_handler
    def preview_financial_memory_change(
        kind: Annotated[str, Field(min_length=1, max_length=32)],
        key: Annotated[str, Field(min_length=3, max_length=168)],
        value: dict[str, object] | None = None,
        expected_revision: Annotated[str | None, Field(max_length=64)] = None,
        revert_revision: Annotated[str | None, Field(max_length=64)] = None,
        remove_current: bool = False,
    ) -> str:
        """Preview a constrained memory revision; this call writes no memory entry."""
        store = require_memory()
        memory_kind = MemoryKind(kind)
        if sum((value is not None, revert_revision is not None, remove_current)) != 1:
            raise ValueError("supply exactly one of value, revert_revision, or remove_current")
        if value is not None:
            preview = store.preview(
                kind=memory_kind, key=key, value=value,
                expected_revision=expected_revision,
            )
        elif remove_current:
            preview = store.preview(
                kind=memory_kind, key=key, value=None,
                expected_revision=expected_revision,
            )
        else:
            preview = store.preview_revert(
                kind=memory_kind,
                key=key,
                target_revision=cast(str, revert_revision),
                expected_revision=expected_revision,
            )
        return json.dumps({
            "preview_id": preview.id,
            "digest": preview.digest,
            "expires_at": preview.expires_at.isoformat(),
            "current_revision": preview.current_revision,
            "change": {
                "kind": preview.kind.value,
                "key": preview.key,
                "current_value": preview.current_value,
                "value": preview.value,
            },
            "requires_explicit_confirmation": True,
        }, sort_keys=True)

    @server.tool()
    async def confirm_financial_memory_change(
        preview_id: Annotated[str, Field(min_length=1, max_length=64)],
        ctx: Context[Any, Any, Any],
    ) -> str:
        """Ask the client to obtain explicit user approval for the exact pending preview."""
        try:
            store = require_memory()
            details = store.preview_details(preview_id)
            digest = str(details["digest"])
            phrase = "APPLY " + digest[:12]
            answer = await ctx.elicit(
                "Review this exact Easy Finance memory change and type " + phrase
                + " to approve it. Decline or cancel if the preview is not correct. "
                + json.dumps(details, ensure_ascii=False, sort_keys=True),
                MemoryConfirmation,
            )
            if answer.action != "accept" or answer.data.decision != phrase:
                store.decline(preview_id, digest)
                raise ValueError("explicit memory change confirmation was not supplied")
            store.confirm_digest(preview_id, digest)
        except Exception:
            coordinator.record_mcp_handler(
                tool_name="confirm_financial_memory_change", succeeded=False
            )
            raise
        coordinator.record_mcp_handler(
            tool_name="confirm_financial_memory_change", succeeded=True
        )
        return json.dumps({"preview_id": preview_id, "digest": digest, "confirmed": True})

    @server.tool()
    @audit_handler
    def apply_financial_memory_change(
        preview_id: Annotated[str, Field(min_length=1, max_length=64)],
        idempotency_key: Annotated[str, Field(min_length=1, max_length=128)],
        expected_revision: Annotated[str | None, Field(max_length=64)] = None,
    ) -> str:
        """Atomically append the confirmed revision if its expected head is still current."""
        entry = require_memory().apply(
            preview_id,
            idempotency_key,
            expected_revision=expected_revision,
        )
        return json.dumps({
            "id": entry.id,
            "kind": entry.kind.value,
            "key": entry.key,
            "confirmed_at": entry.confirmed_at.isoformat(),
            "supersedes": entry.supersedes,
        }, sort_keys=True)

    @server.tool()
    @audit_handler
    def preview_credit_history_import(
        preview_package_json: Annotated[str, Field(min_length=2, max_length=2_000_000)],
        import_scope: Literal["all", "current_confirmed"] = "all",
    ) -> str:
        """Preview a package; current_confirmed leaves historical evidence unapplied."""
        if credit_import is None:
            raise RuntimeError("credit-history storage is unavailable")
        preview = credit_import.preview(preview_package_json, import_scope)
        details = credit_import.preview_details(preview.id)
        return json.dumps(details, ensure_ascii=False, sort_keys=True)

    @server.tool()
    async def confirm_credit_history_import(
        preview_id: Annotated[str, Field(min_length=1, max_length=64)],
        ctx: Context[Any, Any, Any],
    ) -> str:
        """Request user approval for the exact credit-history package preview."""
        try:
            if credit_import is None:
                raise RuntimeError("credit-history storage is unavailable")
            details = credit_import.preview_details(preview_id)
            digest = str(details["digest"])
            phrase = "APPLY CREDIT " + digest[:12]
            answer = await ctx.elicit(
                "Review this exact credit-history import and type "
                + phrase
                + " to authorize it. Decline or cancel if any contract or amount is incorrect. "
                + json.dumps(details, ensure_ascii=False, sort_keys=True),
                CreditImportConfirmation,
            )
            if answer.action != "accept" or answer.data.decision != phrase:
                credit_import.decline(preview_id, digest)
                raise ValueError("explicit credit-history import confirmation was not supplied")
            credit_import.confirm(preview_id, digest)
        except Exception:
            coordinator.record_mcp_handler(
                tool_name="confirm_credit_history_import", succeeded=False
            )
            raise
        coordinator.record_mcp_handler(tool_name="confirm_credit_history_import", succeeded=True)
        return json.dumps({"preview_id": preview_id, "digest": digest, "confirmed": True})

    @server.tool()
    @audit_handler
    def apply_credit_history_import(
        preview_id: Annotated[str, Field(min_length=1, max_length=64)],
        idempotency_key: Annotated[str, Field(min_length=1, max_length=200)],
    ) -> str:
        """Atomically apply a confirmed package against its expected Registry revision."""
        if credit_import is None:
            raise RuntimeError("credit-history storage is unavailable")
        result = credit_import.apply(preview_id, idempotency_key)
        return json.dumps(
            {
                "disposition": result.disposition,
                "package_digest": result.package_digest,
                "registry_revision": result.registry_revision,
            },
            sort_keys=True,
        )

    @server.tool()
    @audit_handler
    def get_debts(institution_id: InstitutionId | None = None) -> DebtList:
        """List separate persisted credit fields without assigning unconfirmed semantics."""
        rows = repository.latest_credit_snapshots(institution_id=institution_id)
        history_items: list[CreditHistoryObligation] = []
        history_available = credit_history is not None
        if credit_history is not None:
            try:
                obligation_rows = credit_history.obligations(datetime.now(UTC))
            except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
                history_available = False
                obligation_rows = ()
            for row in obligation_rows:
                snapshot = row["snapshot"]
                if (
                    isinstance(snapshot, dict)
                    and snapshot["closed"]
                    and Decimal(snapshot["balance"]) == 0
                    and not row["conflict"]
                    and not row["incomplete"]
                ):
                    continue
                terms = row["terms"]
                nominal_term = terms["nominal_annual_rate"]
                effective_term = terms["effective_cost"]
                nominal = nominal_term["value"]
                effective = effective_term["value"]
                history_items.append(CreditHistoryObligation(
                    contract_id=row["contract_id"], creditor_id=row["creditor_id"],
                    debt_type=row["debt_type"], currency=row["currency"],
                    balance=None if snapshot is None else _decimal(snapshot["balance"]),
                    principal=None if snapshot is None else _decimal(snapshot["principal"]),
                    interest=None if snapshot is None else _decimal(snapshot["interest"]),
                    other=None if snapshot is None else _decimal(snapshot["other"]),
                    overdue=None if snapshot is None else _decimal(snapshot["overdue"]),
                    credit_limit=None if snapshot is None else _decimal(snapshot["credit_limit"]),
                    utilization=None if snapshot is None else _decimal(snapshot["utilization"]),
                    effective_date=(
                        None if snapshot is None
                        else date.fromisoformat(snapshot["effective_date"])
                    ),
                    observed_date=(
                        None if snapshot is None
                        else date.fromisoformat(snapshot["observed_date"])
                    ),
                    source_ref=None if snapshot is None else snapshot["source_ref"],
                    closed=None if snapshot is None else snapshot["closed"],
                    nominal_annual_rate=None if nominal is None else Decimal(nominal),
                    nominal_rate_effective_date=(
                        None if nominal_term["effective_on"] is None
                        else date.fromisoformat(nominal_term["effective_on"])
                    ),
                    nominal_rate_evidence_refs=nominal_term["evidence_refs"],
                    nominal_rate_conflict=nominal_term["conflict"],
                    effective_cost=None if effective is None else Decimal(effective),
                    effective_cost_effective_date=(
                        None if effective_term["effective_on"] is None
                        else date.fromisoformat(effective_term["effective_on"])
                    ),
                    effective_cost_evidence_refs=effective_term["evidence_refs"],
                    effective_cost_conflict=effective_term["conflict"],
                    conflict=row["conflict"], incomplete=row["incomplete"],
                    source=row["source"],
                    data_as_of=(
                        None if row["data_as_of"] is None
                        else date.fromisoformat(row["data_as_of"])
                    ),
                ))
        return DebtList(
            items=[_debt(row) for row in rows],
            credit_history_obligations=history_items,
            bank_collection_scope=(
                f"institution_id={institution_id}" if institution_id is not None else "all"
            ),
            credit_history_collection_scope=(
                "all; no confirmed creditor-to-institution mapping"
                if institution_id is not None
                else "all"
            ),
            data_state=dataset_state("accounts"),
            note=(
                "Bank credit fields and credit-history obligations are separate and never summed. "
                "Unknown allocations and conflicts remain explicit."
                if history_available
                else "Credit-history storage is unavailable; debt classification is incomplete."
            ),
        )

    @server.tool()
    @audit_handler
    def get_upcoming_payments(
        institution_id: InstitutionId | None = None,
    ) -> UpcomingPaymentList:
        """List future dated payment fields; a zero amount does not mean obligations are absent."""
        now = datetime.now(UTC)
        rows = repository.latest_credit_snapshots(institution_id=institution_id)
        items: list[UpcomingPayment] = []
        for row in rows:
            payment_date = _utc_datetime(row.get("next_payment_date"))
            if payment_date is None or payment_date < now:
                continue
            items.append(
                UpcomingPayment(
                    local_account_id=str(row["account_id"]),
                    institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
                    name=str(row["name"]),
                    payment_date=payment_date,
                    amount=_decimal(row.get("next_payment_amount")),
                    currency=(
                        str(row["next_payment_currency"])
                        if row.get("next_payment_currency") is not None else None
                    ),
                    obligations_unknown=True,
                )
            )
        confirmed: list[ConfirmedCreditPayment] = []
        history_available = credit_history is not None
        if credit_history is not None:
            try:
                due_rows = credit_history.upcoming_dues(now, datetime.max.replace(tzinfo=UTC))
            except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError):
                history_available = False
                due_rows = ()
            for row in due_rows:
                confirmed.append(ConfirmedCreditPayment(
                    id=row["id"], contract_id=row["contract_id"],
                    creditor_id=row["creditor_id"], due_date=date.fromisoformat(row["due_on"]),
                    amount=Decimal(row["amount"]), currency=row["currency"],
                    evidence_ref=row["evidence_ref"], source_document=row["source_document"],
                    evidence_refs=row["evidence_refs"],
                    provenance=row["provenance"],
                    conflict=bool(row["conflict"]),
                ))
        return UpcomingPaymentList(
            items=items,
            confirmed_credit_history=confirmed,
            bank_collection_scope=(
                f"institution_id={institution_id}" if institution_id is not None else "all"
            ),
            credit_history_collection_scope=(
                "all; no confirmed creditor-to-institution mapping"
                if institution_id is not None
                else "all"
            ),
            data_state=dataset_state("accounts"),
            note=(
                "Bank dates and confirmed credit-history dues are separate. Historical schedules "
                "are evidence only and are not listed as bank transactions."
                if history_available
                else "Credit-history storage is unavailable; upcoming obligations are incomplete."
            ),
        )

    @server.tool()
    @audit_handler
    def get_balance_history(
        account_id: str | None = None,
        institution_id: InstitutionId | None = None,
        limit: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE)] = 100,
        offset: Annotated[int, Field(ge=0, le=MAX_PAGE_OFFSET)] = 0,
    ) -> BalanceHistoryPage:
        """Page historical snapshots, preserving distinct balance fields and currencies."""
        _page_bounds(limit, offset)
        if account_id is not None and not account_id.startswith("acct_"):
            raise ValueError("account_id must be a local account ID from get_accounts")
        rows = repository.list_balance_history(
            account_id=account_id, institution_id=institution_id, limit=limit, offset=offset
        )
        return BalanceHistoryPage(
            items=[
                BalanceHistoryItem(
                    local_account_id=str(row["account_id"]),
                    institution_id=InstitutionId(str(row.get("institution_id") or "unknown")),
                    available_balance=_decimal(row.get("available_balance")),
                    available_currency=(
                        str(row["available_currency"])
                        if row.get("available_currency") is not None else None
                    ),
                    money_amount=_decimal(row.get("money_amount")),
                    money_currency=(
                        str(row["money_currency"]) if row.get("money_currency") else None
                    ),
                    as_of=_utc_datetime(row["as_of"]) or datetime.now(UTC),
                    source_kind=cast(
                        Literal["sync", "historical_statement"], str(row["source_kind"])
                    ),
                    snapshot_amount=_decimal(row.get("snapshot_amount")),
                    snapshot_currency=(
                        str(row["snapshot_currency"])
                        if row.get("snapshot_currency") else None
                    ),
                    source_origin=(
                        str(row["source_origin"]) if row.get("source_origin") else None
                    ),
                )
                for row in rows
            ],
            page=PageInfo(
                total=repository.count_balance_history(
                    account_id=account_id, institution_id=institution_id
                ),
                limit=limit,
                offset=offset,
                data_state=dataset_state("accounts"),
            ),
        )

    @server.tool()
    @audit_handler
    def get_financial_summary(
        institution_id: InstitutionId | None = None,
    ) -> FinancialSummary:
        """Return latest local snapshot, gross confirmed flows, and latest sync completeness."""
        summary = repository.summary(institution_id=institution_id)
        return FinancialSummary(
            accounts_total=repository.count_accounts(institution_id=institution_id),
            transactions_total=repository.count_persisted_transactions(
                institution_id=institution_id
            ),
            gross_flows=[
                flow for row in summary["transaction_totals"]
                if (flow := _flow_total(row)) is not None
            ],
            latest_balances=[_balance(row) for row in summary["latest_balances"]],
            latest_credit_snapshots=[_debt(row) for row in summary["latest_credit_snapshots"]],
            sync_status=current_sync_status(),
            note=(
                "Gross flows are not income or expenses. Completeness applies to the captured "
                "dataset, not necessarily full bank history."
            ),
        )

    @server.tool()
    @audit_handler
    def get_sync_status() -> SyncStatus:
        """Report latest sync age, captured-data completeness and locally stored row counts."""
        return current_sync_status()

    @server.tool()
    @audit_handler
    def request_data_refresh() -> RefreshRequestResult:
        """Queue a refresh request for explicit confirmation in the local desktop tray."""
        if not settings.allow_mcp_refresh_requests():
            result = coordinator.request_from_mcp(locally_enabled=False)
            return RefreshRequestResult(
                accepted=bool(result["accepted"]), state=str(result["state"]),
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
                request_id=(str(result["request_id"]) if result.get("request_id") else None),
            )
        if settings.sync_mode() not in {SyncMode.HYBRID, SyncMode.ON_DEMAND}:
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected",
                reason="sync_mode_does_not_allow_mcp_refresh",
            )
            return RefreshRequestResult(
                accepted=False, state="sync_mode_does_not_allow_mcp_refresh",
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
                request_id=None,
            )
        if settings.automatic_sync_paused():
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected", reason="user_paused"
            )
            return RefreshRequestResult(
                accepted=False, state="automatic_sync_paused",
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            )
        try:
            state = coordinator.status(last_sync_at=None)
        except CoordinatorBusy:
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected", reason="coordinator_busy"
            )
            return RefreshRequestResult(
                accepted=False, state="coordinator_busy",
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            )
        except (CoordinatorStateUnavailable, OSError):
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected", reason="state_unavailable"
            )
            return RefreshRequestResult(
                accepted=False, state="state_unavailable",
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            )
        if state.get("manual_authorization_required") is True:
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected", reason="auth_required"
            )
            return RefreshRequestResult(
                accepted=False, state="auth_required",
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            )
        access_failure_reason = None
        try:
            access = coordinator.get_access()
            local_access_active = access_record_is_active(
                access, monotonic_now=time.monotonic()
            )
        except CoordinatorBusy:
            local_access_active = False
            access_failure_reason = "coordinator_busy"
        except (CoordinatorStateUnavailable, OSError):
            local_access_active = False
            access_failure_reason = "state_unavailable"
        if not local_access_active:
            rejection_reason = access_failure_reason or "local_access_required"
            coordinator.activity_record(
                "refresh_rejected", "mcp", "rejected", reason=rejection_reason
            )
            return RefreshRequestResult(
                accepted=False, state=rejection_reason,
                automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            )
        result = coordinator.request_from_mcp(
            locally_enabled=settings.allow_mcp_refresh_requests()
        )
        return RefreshRequestResult(
            accepted=bool(result["accepted"]),
            state=str(result["state"]),
            automatic_bank_sync_enabled=AUTOMATIC_BANK_SYNC_ENABLED,
            request_id=(str(result["request_id"]) if result.get("request_id") else None),
        )

    @server.tool()
    @audit_handler
    def get_refresh_status(
        request_id: Annotated[str, Field(min_length=1, max_length=64)],
    ) -> RefreshStatus:
        """Return the state of a prior request; accepted means queued, not completed."""
        state = coordinator.refresh_status(request_id)
        return RefreshStatus(
            request_id=request_id,
            state=str(state.get("state", "unavailable")),
            created_at=_utc_datetime(state.get("created_at")),
            completed_at=_utc_datetime(state.get("completed_at")),
            run_id=cast(str | None, state.get("run_id"))
            if isinstance(state.get("run_id"), str) else None,
        )

    return server


def serve_stdio(database: Path) -> None:
    """Run the only supported MCP transport: local stdio."""
    create_mcp_server(database).run(transport="stdio")

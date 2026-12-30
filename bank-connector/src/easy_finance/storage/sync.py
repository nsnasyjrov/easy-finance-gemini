"""Convert an in-memory capture into atomic, normalized SQLite records."""

import hashlib
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from easy_finance.auth.browser_diagnostics import safe_browser_diagnostic
from easy_finance.build_info import get_build_info
from easy_finance.models import Direction
from easy_finance.services.tbank_capture import TBankCapture, _safe_operation_description
from easy_finance.storage.acquisition_journal import (
    SAFE_VALIDATION_ERROR_CATEGORIES,
    AcquisitionJournal,
)
from easy_finance.storage.repository import SQLiteRepository

_ERROR_MESSAGES = {
    "authorization_timeout": "Вход в банк не был завершён до истечения времени ожидания.",
    "auth_required": "Bank sign-in is required before automatic synchronization can continue.",
    "pin_required": "The bank is waiting for its normal PIN step.",
    "additional_verification_required": "Банк запросил дополнительную проверку.",
    "session_expired": "Сессия банка истекла; требуется ручной вход.",
    "access_denied": "Банк отказал в доступе; проверьте состояние сессии вручную.",
    "unexpected_response": "Банк вернул неожиданный ответ; синхронизация остановлена.",
    "invalid_response": "Ответ банка не прошёл проверку формата.",
    "accounts_response_invalid": (
        "The Accounts response failed local validation; Operations capture continued."
    ),
    "accounts_response_timeout": "Не получен ответ раздела счетов за отведённое время.",
    "operations_response_timeout": "Не получен ответ раздела операций за отведённое время.",
    "authorization_not_confirmed": (
        "Банк не подтвердил вход после ввода; повторной попытки не было."
    ),
    "quick_login_form_not_detected": (
        "Форма быстрого входа не появилась вовремя; автоматический ввод не выполнялся."
    ),
    "t_id_credential_missing": (
        "Запись T-ID не найдена в Windows Credential Manager; PIN автоматически не вводился."
    ),
    "t_id_form_not_ready": (
        "Форма T-ID не готова для автоматического ввода; повторной попытки не было."
    ),
    "authentication_provider_error": (
        "Не удалось безопасно выполнить локальный шаг входа; повторной попытки не было."
    ),
    "accounts_manual_navigation_cancelled": "Раздел счетов не был открыт вручную.",
    "operations_manual_navigation_cancelled": "Раздел операций не был открыт вручную.",
    "accounts_navigation_unavailable": (
        "Не удалось уверенно открыть счета; данные Operations сохранены отдельно."
    ),
    "browser_error": "Возникла ошибка браузера; подробности не сохранены.",
    "browser_timeout": "Браузер не ответил вовремя.",
    "browser_target_closed": "Контекст Firefox был закрыт во время синхронизации.",
    "browser_playwright_error": "Playwright сообщил об ошибке взаимодействия с Firefox.",
    "browser_os_error": "Windows сообщил об ошибке Firefox или профиля.",
    "browser_unexpected_error": "Во время работы Firefox произошла локальная ошибка.",
    "accounts_not_captured": "Данные счетов не были получены.",
    "operations_not_captured": "Данные операций не были получены.",
}
_SAFE_STAGES = {
    "start_playwright", "launch_firefox_context", "install_network_guard",
    "open_sync_login", "open_bank_homepage", "automated_auth_and_navigation",
    "close_browser_context", "accounts", "operations", "authorization", "capture",
    "authorization_check", "credential_authentication", "accounts_navigation",
    "operations_navigation", "accounts_response_wait", "operations_response_wait",
    "authorization_form_detection", "manual_authorization",
}


def _safe_rejection_counts(values: dict[str, int]) -> dict[str, int]:
    return {
        key: count
        for key, count in sorted(values.items())
        if key.replace("_", "").isalnum() and len(key) <= 64 and count > 0
    }


def _error_fields(capture: TBankCapture) -> tuple[str | None, str | None, str | None]:
    reason = capture._stop_message
    code = reason if reason in _ERROR_MESSAGES else None
    if code is None and capture.accounts_status.status == "failed":
        code = "accounts_response_invalid"
    category = (capture.browser_diagnostic or {}).get("exception_category")
    if (
        reason == "authorization_timeout"
        and category == "quick_login_form_not_detected"
    ):
        code = "quick_login_form_not_detected"
    if reason == "browser_error" and category in {
        "timeout", "target_closed", "playwright_error", "os_error", "unexpected_error",
    }:
        code = f"browser_{category}"
    if code is None and capture.accounts_data_received_at is None:
        code = "accounts_not_captured"
    elif code is None and capture.operations_data_received_at is None:
        code = "operations_not_captured"
    if code is None:
        return None, None, None

    diagnostic_stage = (capture.browser_diagnostic or {}).get("stage")
    if diagnostic_stage in _SAFE_STAGES:
        stage = diagnostic_stage
    elif code.startswith("accounts_"):
        stage = "accounts"
    elif code.startswith("operations_"):
        stage = "operations"
    elif code in {
        "authorization_timeout", "authorization_not_confirmed", "auth_required",
        "pin_required", "additional_verification_required", "session_expired",
    }:
        stage = "authorization"
    else:
        stage = "capture"
    return code, stage, _ERROR_MESSAGES[code]


def _local_id(kind: str, *parts: str) -> str:
    source = json.dumps([kind, *parts], ensure_ascii=False, separators=(",", ":"))
    return f"{kind}_{hashlib.sha256(source.encode('utf-8')).hexdigest()}"


def _iso(value: datetime | None, fallback: datetime) -> str:
    instant = value or fallback
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("capture timestamp must be timezone-aware")
    return instant.astimezone(UTC).isoformat()


def _money(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _record_acquisition(
    repository: SQLiteRepository, capture: TBankCapture, run_id: str,
    component: str, persistence: str, conflicts: int = 0,
) -> None:
    # Diagnostics are best effort and must never alter a committed sync result.
    try:
        journal = AcquisitionJournal(repository.path.parent / "logs")
        for dataset, diagnostic, status, received_at, received, parsed, rejected, reasons in (
            (
                "accounts", capture.account_response_diagnostics, capture.accounts_status,
                capture.accounts_data_received_at, capture.account_payload_rows,
                len(capture.accounts), capture.account_invalid_rows,
                capture.account_rejection_counts,
            ),
            (
                "operations", capture.operation_response_diagnostics, capture.operations_status,
                capture.operations_data_received_at, capture.operation_payload_rows,
                len(capture.captured_operations), capture.operation_invalid_rows,
                capture.operation_rejection_counts,
            ),
        ):
            journal.record(
                run_id=UUID(run_id), component=component, dataset=dataset,
                received_at=received_at, build_id=get_build_info().build_id,
                status="partial" if dataset == "operations" and conflicts else status.status,
                shapes=diagnostic.known_field_shapes if diagnostic else None,
                rows_received=received, rows_parsed=parsed, rows_rejected=rejected,
                rejections=reasons, persistence=persistence,
                identity_conflicts=conflicts if dataset == "operations" else 0,
                validation_error_category=(
                    diagnostic.validation_error_category if diagnostic else None
                ),
                body_size_bytes=diagnostic.body_size_bytes if diagnostic else None,
                root_json_type=diagnostic.root_json_type if diagnostic else None,
                json_nodes_processed=(
                    diagnostic.json_nodes_processed if diagnostic else None
                ),
            )
    except Exception:
        # Do not log exception text: paths and external data may be sensitive.
        return


def persist_capture(
    repository: SQLiteRepository, capture: TBankCapture, *, component: str = "unknown",
) -> dict[str, Any]:
    """Persist parsed data only; source identifiers are hashed before leaving memory."""
    normalization_started = time.perf_counter()
    capture.sync_lifecycle.persistence_state = "saving"
    now = datetime.now(UTC)
    account_as_of = _iso(capture.accounts_data_received_at, now)
    operation_as_of = _iso(capture.operations_data_received_at, now)
    run_id = str(uuid4())
    accounts: list[dict[str, Any]] = []
    balances: list[dict[str, Any]] = []
    credits: list[dict[str, Any]] = []
    local_accounts: dict[str, str] = {}
    for row in capture.accounts:
        source_id = row.account.id
        account_id = _local_id("acct", "tbank", source_id)
        local_accounts[source_id] = account_id
        accounts.append({
            "id": account_id,
            "connection_id": row.account.connection_id,
            "institution_id": row.account.institution_id,
            "name": row.account.name,
            "account_type": row.account.account_type,
            "currency": row.account.currency,
            "account_number_masked": row.account.account_number_masked,
            "updated_at": account_as_of,
        })
        balances.append({
            "id": str(uuid4()), "sync_run_id": run_id, "account_id": account_id,
            "available_balance": _money(row.balance.amount if row.balance else None),
            "available_currency": row.balance.currency if row.balance else None,
            "money_amount": _money(row.money_amount),
            "money_currency": row.money_amount_currency,
            "own_funds": _money(row.own_funds),
            "own_funds_currency": row.own_funds_currency,
            "as_of": account_as_of,
        })
        credits.append({
            "id": str(uuid4()), "sync_run_id": run_id, "account_id": account_id,
            "credit_debt": _money(row.credit_debt), "debt_currency": row.debt_currency,
            "debt_amount": _money(row.debt_amount),
            "debt_amount_currency": row.debt_amount_currency,
            "debt_balance": _money(row.debt_balance),
            "debt_balance_currency": row.debt_balance_currency,
            "credit_limit": _money(row.credit_limit),
            "credit_limit_currency": row.credit_limit_currency,
            "current_minimal_payment": _money(row.current_minimal_payment),
            "current_minimal_payment_currency": row.current_minimal_payment_currency,
            "next_payment_amount": _money(row.next_payment_amount),
            "next_payment_currency": row.next_payment_currency,
            "next_payment_date": _iso(row.next_payment_date, now)
            if row.next_payment_date else None,
            "grace_period_end_date": _iso(row.grace_period_end_date, now)
            if row.grace_period_end_date else None,
            "remaining_payments_count": row.remaining_payments_count,
            "past_due_debt": _money(row.past_due_debt),
            "past_due_debt_currency": row.past_due_debt_currency,
            "goal_amount": _money(row.goal_amount),
            "goal_amount_currency": row.goal_amount_currency,
            "as_of": account_as_of,
        })

    operations: list[dict[str, Any]] = []
    fallback_counts: dict[str, int] = {}
    for operation in capture.captured_operations:
        transaction = operation.transaction
        local_tx_account_id = local_accounts.get(transaction.account_id)
        if local_tx_account_id is None:
            local_tx_account_id = _local_id("acct", "tbank", transaction.account_id)
        raw_operation_id = transaction.bank_operation_id
        identity = (
            _local_id("op", raw_operation_id)
            if raw_operation_id
            else _local_id("row", operation.row_identifier)
            if operation.row_identifier
            else _local_id(
                "fallback",
                transaction.occurred_at.astimezone(UTC).isoformat(),
                str(operation.amount_value),
                transaction.currency,
                operation.description or "",
            )
        )
        uncertain = not raw_operation_id and not operation.row_identifier
        if uncertain:
            # Preserve multiplicity within one response. Reimporting the same
            # response produces the same keys; identity remains unconfirmed.
            group = _local_id("fallback_group", local_tx_account_id, identity)
            ordinal = fallback_counts.get(group, 0)
            fallback_counts[group] = ordinal + 1
            if ordinal:
                identity = _local_id("fallback_occurrence", group, str(ordinal))
        stable_tx_id = _local_id("txn", local_tx_account_id, identity)
        direction = transaction.direction.value
        if operation.operation_type:
            direction = {
                "debit": Direction.OUT.value,
                "credit": Direction.IN.value,
            }.get(operation.operation_type.casefold(), direction)
        fingerprint_source = json.dumps(
            [transaction.occurred_at.astimezone(UTC).isoformat(), str(operation.amount_value),
             transaction.currency, direction],
            separators=(",", ":"),
        )
        fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
        operations.append({
            "id": stable_tx_id,
            "dedupe_key": hashlib.sha256(
                f"{local_tx_account_id}|{identity}".encode()
            ).hexdigest(),
            "account_id": local_tx_account_id,
            "bank_operation_id": _local_id("opid", raw_operation_id) if raw_operation_id else None,
            "occurred_at": _iso(transaction.occurred_at, now),
            "amount": str(transaction.amount), "currency": transaction.currency,
            "direction": direction, "category": None,
            "description": _safe_operation_description(operation),
            "status": operation.status or transaction.status,
            "is_internal_transfer": 0, "imported_at": operation_as_of,
            "account_amount": _money(operation.account_amount),
            "account_currency": operation.account_currency,
            "cashback_amount": _money(operation.cashback_amount),
            "operation_type": operation.operation_type,
            "identity_fingerprint": fingerprint,
            "identity_uncertain": int(uncertain),
        })

    operation_status = capture.operations_status.status
    account_status = capture.accounts_status.status
    history_complete = (
        operation_status == "success" and not capture.history_has_more
        and capture.operation_invalid_rows == 0
    )
    account_complete = account_status == "success" and capture.account_invalid_rows == 0
    run_status = (
        "success" if account_complete and history_complete and not capture.stopped else "partial"
    )
    if (
        capture.accounts_data_received_at is None
        and capture.operations_data_received_at is None
        and not accounts and not operations
    ):
        run_status = "failed"
    error_code, error_stage, error_message = _error_fields(capture)
    run: dict[str, Any] = {
        "id": run_id, "started_at": _iso(capture.started_at, now), "completed_at": now.isoformat(),
        "status": run_status, "accounts_status": account_status,
        "operations_status": operation_status, "accounts_complete": int(account_complete),
        "operations_complete": int(history_complete),
        "account_rows_received": capture.account_payload_rows,
        "accounts_parsed": len(capture.accounts),
        "operation_rows_received": capture.operation_payload_rows or (
            len(capture.captured_operations) + capture.operation_invalid_rows
        ),
        "operations_parsed": len(capture.captured_operations),
        "operations_unusable": capture.operation_invalid_rows, "identity_conflicts": 0,
        "source": "tbank_passive_browser",
        "accounts_received_at": (
            capture.accounts_data_received_at.astimezone(UTC).isoformat()
            if capture.accounts_data_received_at else None
        ),
        "operations_received_at": (
            capture.operations_data_received_at.astimezone(UTC).isoformat()
            if capture.operations_data_received_at else None
        ),
        "sync_duration_seconds": max(0.0, time.monotonic() - capture.started_monotonic),
        "last_error_code": error_code,
        "last_error_stage": error_stage,
        "last_error_message": error_message,
        "account_rejection_counts": _safe_rejection_counts(capture.account_rejection_counts),
        "operation_rejection_counts": _safe_rejection_counts(capture.operation_rejection_counts),
    }
    normalization_ms = (time.perf_counter() - normalization_started) * 1000
    transaction_started = time.perf_counter()
    try:
        conflicts = repository.save_bank_sync(
            run=run, accounts=accounts, transactions=operations, balances=balances, credits=credits,
        )
    except Exception:
        run_status = "failed"
        conflicts = 0
        error_code, error_stage, error_message = (
            "sqlite_commit_failed", "sqlite_commit", "Не удалось сохранить данные в SQLite."
        )
        capture.sync_lifecycle.persistence_state = "failed"
        capture.sync_lifecycle.persistence_at = datetime.now(UTC)
        capture.record_stage_event(
            "SQLITE_COMMIT_COMPLETED", result="failed", reason="sqlite_commit_failed"
        )
        _record_acquisition(repository, capture, run_id, component, "failed")
    else:
        if conflicts:
            run_status = "partial"
        capture.sync_lifecycle.persistence_state = "saved"
        capture.sync_lifecycle.persistence_at = datetime.now(UTC)
        capture.record_stage_event("SQLITE_COMMIT_COMPLETED")
        _record_acquisition(repository, capture, run_id, component, "saved", conflicts)
    transaction_ms = (time.perf_counter() - transaction_started) * 1000
    build = get_build_info()
    return {
        "status": run_status, "bank_sync_id": run_id, "accounts": len(accounts),
        "accounts_received_this_sync": capture.account_payload_rows,
        "accounts_complete": account_complete, "operations_complete": history_complete,
        "history_has_more": capture.history_has_more,
        "operations": len(operations), "identity_conflicts": conflicts,
        "operations_received_this_sync": capture.operation_payload_rows or (
            len(capture.captured_operations) + capture.operation_invalid_rows
        ),
        "operations_in_database": (
            repository.count_transactions() if capture.sync_lifecycle.persistence_state == "saved"
            else None
        ),
        "accounts_response_received": capture.accounts_data_received_at is not None,
        "operations_response_received": capture.operations_data_received_at is not None,
        "last_error_code": error_code or "",
        "last_error_stage": error_stage or "",
        "last_error_message": error_message or "",
        "account_rejection_counts": _safe_rejection_counts(capture.account_rejection_counts),
        "priority_currency_candidates": dict(capture.priority_currency_candidates),
        "operation_rejection_counts": _safe_rejection_counts(capture.operation_rejection_counts),
        "browser_diagnostic": safe_browser_diagnostic(capture.browser_diagnostic),
        "validation_diagnostics": {
            dataset: category
            for dataset, diagnostic in (
                ("accounts", capture.account_response_diagnostics),
                ("operations", capture.operation_response_diagnostics),
            )
            if diagnostic is not None
            and isinstance((category := diagnostic.validation_error_category), str)
            and category in SAFE_VALIDATION_ERROR_CATEGORIES
        },
        "sync_lifecycle": capture.sync_lifecycle.as_dict(),
        "stage_events": list(capture.stage_events),
        "runtime_build": {
            "package_version": build.package_version,
            "source_version": build.source_version,
            "build_id": build.build_id,
            "source_hash": build.source_hash,
        },
        "performance_timings_ms": {
            "data_normalization": round(normalization_ms, 3),
            "sqlite_transaction": round(transaction_ms, 3),
        },
    }

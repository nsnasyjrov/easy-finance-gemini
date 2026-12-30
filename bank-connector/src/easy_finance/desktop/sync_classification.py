"""Unified, privacy-safe classification for synchronization outcomes."""

from __future__ import annotations

from enum import StrEnum
from typing import NamedTuple


class SyncOutcomeCategory(StrEnum):
    SUCCESS = "success"
    PARTIAL = "partial"
    TRANSIENT_TECHNICAL = "transient_technical"
    AUTH_UNCERTAIN = "auth_uncertain"
    AUTH_ACTION_REQUIRED = "auth_action_required"
    LOCAL_ACCESS_REQUIRED = "local_access_required"
    CRITICAL = "critical"


# Only confirmed bank sign-in or explicit verification requirements stop
# automatic retries. Timeouts and ambiguous page states are intentionally excluded.
CONFIRMED_AUTH_ACTION_REASONS = frozenset({
    "session_expired",
    "auth_required",
    "pin_required",
    "invalid_credentials",
    "additional_verification_required",
    "t_id_credential_missing",
})

# Reasons that specifically establish a bank sign-in step suitable for the
# repeated sign-in reminder message.
AUTH_REMINDER_REASONS = frozenset({
    "session_expired",
    "auth_required",
    "pin_required",
    "invalid_credentials",
    "t_id_credential_missing",
})

# Ambiguous authorization outcomes: do not claim the session expired and do not
# trigger repeated sign-in reminders.
UNCERTAIN_AUTH_REASONS = frozenset({
    "authorization_timeout",
    "authorization_not_confirmed",
    "quick_login_form_not_detected",
    "t_id_form_not_ready",
})

ACCOUNT_PARTIAL_REASONS = frozenset({
    "accounts_navigation_unavailable",
    "accounts_response_timeout",
})

TRANSIENT_TECHNICAL_CODES = frozenset({
    "browser_error",
    "browser_timeout",
    "browser_target_closed",
    "browser_playwright_error",
    "browser_os_error",
    "browser_unexpected_error",
    "accounts_response_timeout",
    "operations_response_timeout",
    "operations_navigation_unavailable",
    "accounts_navigation_unavailable",
    "unexpected_response",
    "invalid_response",
    "accounts_not_captured",
    "operations_not_captured",
    "local_capture_error",
})

CRITICAL_CODES = frozenset({
    "sqlite_commit_failed",
    "context_close_failed",
    "authorization_policy_not_applicable",
    "authentication_provider_error",
    "access_denied",
})

# Safe allowlist of user-facing error descriptions shared by Desktop, Telegram and MCP.
ERROR_REASON_LABELS: dict[str, str] = {
    "auth_required": "требуется вход в банк",
    "pin_required": "требуется ввод PIN",
    "session_expired": "сессия банка истекла",
    "invalid_credentials": "учётные данные отклонены",
    "additional_verification_required": "банк запросил дополнительную проверку",
    "t_id_credential_missing": "локальная запись T-ID не найдена",
    "t_id_form_not_ready": "форма T-ID не готова",
    "quick_login_form_not_detected": "форма быстрого входа не обнаружена",
    "authorization_timeout": "истекло ожидание состояния авторизации",
    "authorization_not_confirmed": "состояние авторизации не подтверждено",
    "authentication_provider_error": "ошибка локального шага входа",
    "authorization_policy_not_applicable": "политика авторизации не применима",
    "access_denied": "банк отказал в доступе",
    "unexpected_response": "банк вернул неожиданный ответ",
    "invalid_response": "ответ банка не прошёл проверку формата",
    "accounts_response_invalid": "ответ счетов не прошёл проверку",
    "accounts_response_timeout": "время ожидания счетов истекло",
    "operations_response_timeout": "время ожидания операций истекло",
    "accounts_manual_navigation_cancelled": "раздел счетов не был открыт вручную",
    "operations_manual_navigation_cancelled": "раздел операций не был открыт вручную",
    "accounts_navigation_unavailable": "не удалось открыть раздел счетов",
    "operations_navigation_unavailable": "не удалось открыть раздел операций",
    "accounts_not_captured": "ответ счетов не получен",
    "operations_not_captured": "ответ операций не получен",
    "browser_error": "ошибка браузера",
    "browser_timeout": "браузер не ответил вовремя",
    "browser_target_closed": "окно браузера было закрыто",
    "browser_playwright_error": "ошибка взаимодействия Playwright с Firefox",
    "browser_os_error": "ошибка ОС при работе Firefox или профиля",
    "browser_unexpected_error": "неожиданная локальная ошибка Firefox",
    "context_close_failed": "не подтверждено закрытие контекста Firefox",
    "sqlite_commit_failed": "не удалось сохранить данные в SQLite",
    "local_capture_error": "локальная ошибка запуска сбора",
    "local_access_required": "требуется локальный допуск",
    "coordinator_busy": "координатор временно занят",
    "state_unavailable": "состояние координатора недоступно",
    "user_paused": "синхронизация приостановлена пользователем",
    "sync_blocked": "планировщик заблокирован",
    "persistence_unconfirmed": "lifecycle не подтвердил запись SQLite",
}

LOCAL_ACCESS_REASONS = frozenset({
    "local_access_required",
    "access_expired",
    "access_revoked",
})

SAFE_MCP_DECLINE_REASONS = frozenset({
    "user_declined",
    "request_expired",
    "local_permission_disabled",
    "user_paused",
    "local_access_required",
    "auth_required",
    "context_close_failed",
    "coordinator_busy",
    "state_unavailable",
    "invalid_state",
})


class SyncClassification(NamedTuple):
    category: SyncOutcomeCategory
    reason_code: str | None
    retryable: bool
    user_action_required: bool
    browser_close_failed: bool
    bank_response_received: bool
    financial_data_saved: bool
    failure_record_saved: bool
    scheduler_ready: bool
    credential_entry_unconfirmed: bool = False


def credential_entry_attempted(result: dict[str, object] | None) -> bool:
    """True when the run already attempted automated credential entry (e.g. T-ID)."""
    if not result:
        return False
    if result.get("last_error_stage") == "credential_authentication":
        return True
    browser_diag = result.get("browser_diagnostic")
    if isinstance(browser_diag, dict) and browser_diag.get("stage") == "credential_authentication":
        return True
    diagnostics = result.get("authorization_diagnostics")
    if isinstance(diagnostics, list):
        for event in diagnostics:
            if not isinstance(event, dict):
                continue
            if (
                event.get("provider") == "t_id_credential_manager"
                and event.get("event") in {"provider_selected", "provider_result"}
            ):
                return True
    return False


def credential_entry_confirmed(result: dict[str, object] | None) -> bool:
    """True only when active bank authorization was confirmed after credential entry."""
    if not result:
        return False
    stop_reason = result.get("stop_reason")
    error_code = result.get("last_error_code")
    if (
        isinstance(stop_reason, str)
        and (stop_reason in CONFIRMED_AUTH_ACTION_REASONS or stop_reason in UNCERTAIN_AUTH_REASONS)
    ) or (
        isinstance(error_code, str)
        and (error_code in CONFIRMED_AUTH_ACTION_REASONS or error_code in UNCERTAIN_AUTH_REASONS)
    ):
        return False
    lifecycle = _lifecycle_dict(result)
    if lifecycle.get("authorization_state") != "authenticated":
        return False
    diagnostics = result.get("authorization_diagnostics")
    stage_events = result.get("stage_events")
    if diagnostics is not None or stage_events is not None:
        has_confirmed_diag = isinstance(diagnostics, list) and any(
            isinstance(ev, dict)
            and ev.get("event") == "authorization_confirmed"
            and ev.get("outcome") == "authenticated"
            for ev in diagnostics
        )
        has_authorized_ui_event = isinstance(stage_events, list) and any(
            isinstance(ev, dict)
            and ev.get("name") == "AUTHORIZED_UI_DETECTED"
            and ev.get("result") in (None, "success")
            for ev in stage_events
        )
        if not (has_confirmed_diag or has_authorized_ui_event):
            return False
    return True


def _lifecycle_dict(result: dict[str, object] | None) -> dict[str, object]:
    if not result:
        return {}
    lifecycle = result.get("sync_lifecycle")
    return lifecycle if isinstance(lifecycle, dict) else {}


def _bank_response_received(result: dict[str, object] | None, lifecycle: dict[str, object]) -> bool:
    if not result:
        return False
    return (
        result.get("accounts_response_received") is True
        or result.get("operations_response_received") is True
        or lifecycle.get("operations_response_state") == "received"
    )


def confirmed_operations_sync(result: dict[str, object] | None) -> bool:
    """True only when Operations were authenticated, received, persisted and browser closed."""
    if not result or result.get("status") not in {"success", "partial"}:
        return False
    stop_reason = result.get("stop_reason")
    if isinstance(stop_reason, str) and (
        stop_reason in CONFIRMED_AUTH_ACTION_REASONS
        or stop_reason in UNCERTAIN_AUTH_REASONS
        or stop_reason in CRITICAL_CODES
        or stop_reason not in ACCOUNT_PARTIAL_REASONS
    ):
        return False
    if result.get("capture_stopped") and stop_reason is None:
        return False
    lifecycle = _lifecycle_dict(result)
    return all(
        lifecycle.get(key) == value
        for key, value in {
            "authorization_state": "authenticated",
            "operations_navigation_state": "reached",
            "operations_response_state": "received",
            "persistence_state": "saved",
            "browser_session_state": "closed",
        }.items()
    )


def _select_reason_code(result: dict[str, object] | None) -> str | None:
    if not result:
        return None
    for key in ("last_error_code", "stop_reason"):
        value = result.get(key)
        if isinstance(value, str) and value and value in ERROR_REASON_LABELS:
            return value
    return None


def classify_sync_result(
    result: dict[str, object] | None,
    *,
    failed: bool = False,
) -> SyncClassification:
    """Classify a sync run into a single shared outcome category."""
    lifecycle = _lifecycle_dict(result)
    stop_reason = result.get("stop_reason") if result else None
    stop_code = stop_reason if isinstance(stop_reason, str) and stop_reason else None
    error_code_raw = result.get("last_error_code") if result else None
    error_code = error_code_raw if isinstance(error_code_raw, str) and error_code_raw else None
    reason_code = _select_reason_code(result)

    browser_close_failed = lifecycle.get("browser_session_state") == "close_failed"
    bank_response = _bank_response_received(result, lifecycle)
    persistence_saved = lifecycle.get("persistence_state") == "saved"
    financial_data_saved = persistence_saved and bank_response
    failure_record_saved = persistence_saved and not bank_response
    entry_attempted = credential_entry_attempted(result)
    entry_unconfirmed = entry_attempted and not credential_entry_confirmed(result)

    if browser_close_failed:
        return SyncClassification(
            category=SyncOutcomeCategory.CRITICAL,
            reason_code="context_close_failed",
            retryable=False,
            user_action_required=False,
            browser_close_failed=True,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=False,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if error_code == "sqlite_commit_failed" or stop_code == "sqlite_commit_failed":
        return SyncClassification(
            category=SyncOutcomeCategory.CRITICAL,
            reason_code="sqlite_commit_failed",
            retryable=False,
            user_action_required=False,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=False,
            failure_record_saved=False,
            scheduler_ready=False,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if stop_code in LOCAL_ACCESS_REASONS or error_code in LOCAL_ACCESS_REASONS:
        return SyncClassification(
            category=SyncOutcomeCategory.LOCAL_ACCESS_REQUIRED,
            reason_code=reason_code or "local_access_required",
            retryable=False,
            user_action_required=True,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=False,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if stop_code in CONFIRMED_AUTH_ACTION_REASONS or error_code in CONFIRMED_AUTH_ACTION_REASONS:
        code = (
            stop_code
            if stop_code in CONFIRMED_AUTH_ACTION_REASONS
            else error_code
        )
        return SyncClassification(
            category=SyncOutcomeCategory.AUTH_ACTION_REQUIRED,
            reason_code=code,
            retryable=False,
            user_action_required=True,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=False,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if confirmed_operations_sync(result):
        status = result.get("status") if result else None
        category = (
            SyncOutcomeCategory.SUCCESS
            if status == "success" and not stop_code
            else SyncOutcomeCategory.PARTIAL
        )
        return SyncClassification(
            category=category,
            reason_code=reason_code if category is SyncOutcomeCategory.PARTIAL else None,
            retryable=False,
            user_action_required=False,
            browser_close_failed=False,
            bank_response_received=True,
            financial_data_saved=True,
            failure_record_saved=False,
            scheduler_ready=True,
            credential_entry_unconfirmed=False,
        )

    if stop_code in UNCERTAIN_AUTH_REASONS or error_code in UNCERTAIN_AUTH_REASONS:
        code = stop_code if stop_code in UNCERTAIN_AUTH_REASONS else error_code
        return SyncClassification(
            category=SyncOutcomeCategory.AUTH_UNCERTAIN,
            reason_code=code,
            retryable=True,
            user_action_required=False,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=True,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if error_code in CRITICAL_CODES or stop_code in CRITICAL_CODES:
        code = error_code if error_code in CRITICAL_CODES else stop_code
        return SyncClassification(
            category=SyncOutcomeCategory.CRITICAL,
            reason_code=code,
            retryable=False,
            user_action_required=False,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=False,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    if error_code in TRANSIENT_TECHNICAL_CODES or stop_code in TRANSIENT_TECHNICAL_CODES:
        return SyncClassification(
            category=SyncOutcomeCategory.TRANSIENT_TECHNICAL,
            reason_code=reason_code or error_code or stop_code,
            retryable=True,
            user_action_required=False,
            browser_close_failed=False,
            bank_response_received=bank_response,
            financial_data_saved=financial_data_saved,
            failure_record_saved=failure_record_saved,
            scheduler_ready=True,
            credential_entry_unconfirmed=entry_unconfirmed,
        )

    return SyncClassification(
        category=SyncOutcomeCategory.CRITICAL,
        reason_code=reason_code,
        retryable=False,
        user_action_required=False,
        browser_close_failed=False,
        bank_response_received=bank_response,
        financial_data_saved=financial_data_saved,
        failure_record_saved=failure_record_saved,
        scheduler_ready=False,
        credential_entry_unconfirmed=entry_unconfirmed,
    )


def requires_manual_auth(result: dict[str, object] | None) -> bool:
    return classify_sync_result(result).category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED


def format_reason_label(code: object) -> str | None:
    if isinstance(code, str) and code in ERROR_REASON_LABELS:
        return ERROR_REASON_LABELS[code]
    return None

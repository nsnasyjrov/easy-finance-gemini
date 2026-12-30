"""Small Windows system-tray launcher for the private MCP tunnel."""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from tkinter import (
    BooleanVar,
    Canvas,
    StringVar,
    Tk,
    Toplevel,
    filedialog,
    messagebox,
    simpledialog,
    ttk,
)
from typing import Any
from zoneinfo import ZoneInfo

import pystray  # type: ignore[import-untyped]
from PIL import Image, ImageDraw

from easy_finance.account_targets import PRIORITY_ACCOUNTS
from easy_finance.auth.browser_diagnostics import safe_browser_diagnostic
from easy_finance.auth.policy import (
    AuthorizationPolicy,
    AuthorizationSource,
    uses_background_browser,
)
from easy_finance.auth.provider import AuthenticationOutcome
from easy_finance.build_info import get_build_info
from easy_finance.config import database_path
from easy_finance.desktop.access_manager import AccessManager, AccessState
from easy_finance.desktop.auth_lifecycle import handle_authentication_outcome
from easy_finance.desktop.autostart import (
    configure_autostart,
    is_autostart_enabled,
    refresh_autostart_registration,
)
from easy_finance.desktop.bank_auth_notifications import BANK_AUTH_MESSAGE, AuthNotificationPolicy
from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore
from easy_finance.desktop.mcp_connection_guard import (
    REGION_MESSAGE,
    REGION_REASON,
    McpConnectionGuard,
)
from easy_finance.desktop.overview import format_financial_overview, format_overview_summary
from easy_finance.desktop.runtime_diagnostics import record_runtime_event
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.singleton import WindowsSingleton
from easy_finance.desktop.sync_classification import (
    SyncOutcomeCategory,
    classify_sync_result,
    format_reason_label,
)
from easy_finance.desktop.sync_classification import (
    confirmed_operations_sync as _confirmed_operations_sync,
)
from easy_finance.desktop.sync_classification import requires_manual_auth as _requires_manual_auth
from easy_finance.desktop.sync_coordinator import (
    CoordinatorBusy,
    CoordinatorStateUnavailable,
    LocalSyncCoordinator,
)
from easy_finance.desktop.sync_metrics import SyncResourceMonitor
from easy_finance.desktop.sync_scheduler import (
    DEFAULT_SYNC_INTERVAL_SECONDS,
    AutonomousSyncScheduler,
    SchedulerStatus,
    SyncMode,
)
from easy_finance.desktop.sync_summary import (
    scheduled_time_available,
    scheduler_explanation,
    sync_notice,
)
from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider
from easy_finance.desktop.telegram.desktop_controller import TelegramDesktopController
from easy_finance.desktop.telegram.handlers import OperationalSnapshot
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.desktop.telegram.runtime import TelegramState
from easy_finance.desktop.tunnel import TunnelManager
from easy_finance.financial_domain.orchestrator import FlowQuery, analyze_flows
from easy_finance.services.financial_reader import FinancialSQLiteReader
from easy_finance.storage.repository import SQLiteRepository

_UI_ERROR_MESSAGES = {
    "invalid_credentials": (
        "The saved T-ID code was rejected. Verify it and approve local access again."
    ),
    "auth_required": "Bank sign-in is required in the Firefox window.",
    "pin_required": "The bank is waiting for its normal PIN step in the Firefox window.",
    "authorization_timeout": "Вход в банк не был завершён до истечения времени ожидания.",
    "authorization_not_confirmed": (
        "Банк не подтвердил вход после ввода. Повторного ввода не было; проверьте Firefox."
    ),
    "quick_login_form_not_detected": (
        "Форма быстрого входа не появилась вовремя; PIN не вводился."
    ),
    "t_id_credential_missing": (
        "Запись T-ID не найдена в Credential Manager. Проверьте target и имя пользователя."
    ),
    "t_id_form_not_ready": (
        "Форма T-ID не готова для автоматического ввода; повторной попытки не было."
    ),
    "authentication_provider_error": (
        "Локальный шаг входа не выполнен. Проверьте Credential Manager и состояние Firefox."
    ),
    "additional_verification_required": "Банк запросил дополнительную проверку.",
    "authorization_policy_not_applicable": "Политика авторизации не разрешена для этого источника.",
    "session_expired": "Сессия банка истекла; требуется ручной вход.",
    "access_denied": "Банк отказал в доступе; проверьте состояние сессии вручную.",
    "unexpected_response": "Банк вернул неожиданный ответ; синхронизация остановлена.",
    "invalid_response": "Ответ банка не прошёл проверку формата.",
    "accounts_response_invalid": (
        "The Accounts response failed local validation; Operations capture continued."
    ),
    "accounts_response_timeout": "Не получен ответ раздела счетов за отведённое время.",
    "operations_response_timeout": "Не получен ответ раздела операций за отведённое время.",
    "accounts_manual_navigation_cancelled": "Раздел счетов не был открыт вручную.",
    "operations_manual_navigation_cancelled": "Раздел операций не был открыт вручную.",
    "accounts_navigation_unavailable": (
        "Не удалось уверенно открыть раздел счетов; полученные данные Operations сохранены."
    ),
    "browser_error": "Возникла ошибка браузера; подробности не сохранены.",
    "browser_timeout": "Firefox не ответил вовремя.",
    "browser_target_closed": "Окно Firefox закрылось во время синхронизации.",
    "browser_playwright_error": "Playwright не смог взаимодействовать с Firefox.",
    "browser_os_error": "Windows сообщил об ошибке Firefox или профиля.",
    "browser_unexpected_error": "Во время работы Firefox возникла локальная ошибка.",
    "accounts_not_captured": "Данные счетов не были получены.",
    "operations_not_captured": "Данные операций не были получены.",
    "local_capture_error": "Локальная ошибка запуска сбора; чувствительные подробности скрыты.",
}
_ACTIVITY_SOURCE_LABELS = {
    "tray": "Трей", "scheduled": "Планировщик", "local_cli": "Локальный CLI",
    "mcp": "MCP", "system": "Система", "telegram": "Telegram",
}
_ACTIVITY_EVENT_LABELS = {
    "refresh_requested": "Запрос обновления", "refresh_rejected": "Запрос отклонён",
    "sync_started": "Синхронизация запущена", "sync_completed": "Синхронизация завершена",
    "sync_partial": "Синхронизация частичная", "sync_failed": "Ошибка синхронизации",
    "auth_required": "Требуется авторизация", "session_abandoned": "Сессия прервана",
    "scheduled_skipped": "Плановый запуск пропущен",
    "mcp_handler_completed": "Обработан вызов MCP",
    "access_granted": "Допуск выдан", "access_renewed": "Допуск продлён",
    "access_expired": "Допуск истёк", "access_revoked": "Допуск отозван",
    "access_reset": "Допуск сброшен", "access_error": "Ошибка допуска",
    "telegram_bank_auth_sent": "Telegram: напоминание отправлено",
    "telegram_bank_auth_failed": "Telegram: напоминание не отправлено",
    "telegram_notification_sent": "Telegram: уведомление отправлено",
    "telegram_notification_failed": "Telegram: уведомление не отправлено",
    "telegram_sync_notification": "Telegram: уведомление о синхронизации",
    "telegram_started": "Telegram запущен", "telegram_connected": "Telegram подключён",
    "telegram_retry": "Повтор подключения Telegram", "telegram_stopped": "Telegram остановлен",
    "telegram_failed": "Ошибка Telegram", "telegram_owner_denied": "Telegram: отказ владельцу",
    "telegram_pairing_requested": "Telegram: запрос привязки",
    "telegram_pairing_accepted": "Telegram: владелец привязан",
    "telegram_pairing_rejected": "Telegram: привязка отклонена",
}
_ACTIVITY_STATUS_LABELS = {
    "accepted": "Принято", "rejected": "Отклонено", "started": "Запущено",
    "success": "Успешно", "partial": "Частично", "failed": "Ошибка",
    "required": "Требуется действие", "abandoned": "Прервано", "skipped": "Пропущено",
    "completed": "Обработано", "expired": "Истёк", "revoked": "Отозван",
    "reset": "Сброшен", "retrying": "Повтор", "stopped": "Остановлен",
    "queued": "В очереди", "sent": "Отправлено", "suppressed": "Подавлено",
}
_ACTIVITY_REASON_LABELS = {
    "disabled": "Уведомления выключены", "quiet_hours": "Тихие часы",
    "access_unavailable": "Проверка доступа не пройдена",
    "worker_unavailable": "Обработчик недоступен",
    "awaiting_local_confirmation": "Ожидает локальной обработки",
    "local_permission_disabled": "Запросы MCP выключены", "already_running": "Уже выполняется",
    "rate_limited": "Действует ограничение частоты", "user_paused": "Синхронизация приостановлена",
    "local_access_required": "Нет действующего локального допуска",
    "auth_required": "Требуется авторизация", "operations_saved": "Operations сохранён",
    "refresh_completed": "Обновление завершено", "refresh_partial": "Обновление частичное",
    "refresh_failed": "Ошибка обновления", "bank_auth_required": "Требуется проверка банка",
    "user_declined": "Запрос отклонён локально", "request_expired": "Запрос устарел",
    "handler_success": "Обработчик завершил работу", "handler_error": "Ошибка обработчика",
    "desktop_not_running": "Desktop не запущен", "sync_action_rejected": "Запуск отклонён",
    "sync_blocked": "Планировщик заблокирован", "request_pending": "Есть ожидающий запрос",
    "session_owner_exited": "Процесс владельца завершился", "refresh_accepted": "Запрос принят",
    "sync_mode_does_not_allow_mcp_refresh": "Режим не разрешает запрос MCP",
    "user_approved": "Подтверждён пользователем", "user_extended": "Продлён пользователем",
    "user_revoked": "Отозван пользователем", "process_restarted": "Новый запуск приложения",
    "grant_expired": "Срок допуска завершён", "state_unavailable": "Состояние недоступно",
    "coordinator_busy": "Координатор занят", "invalid_state": "Некорректное состояние",
    "network_error": "Временная сетевая ошибка", "server_error": "Ошибка Telegram API",
    "invalid_token": "Токен Telegram отклонён", "polling_conflict": "Обнаружен другой poller",
    "telegram_api_error": "Ошибка Telegram API", "shutdown_error": "Ошибка закрытия Telegram",
    "update_skipped": "Update пропущен после повторных ошибок",
    "health_stale": "Истёк срок свежести проверки Telegram",
    "shutdown_timeout": "Остановка Telegram не завершилась вовремя",
    "token_missing": "Токен Telegram не задан",
    "credential_store_unavailable": "Credential Manager недоступен",
    "polling_stopped": "Polling завершился неожиданно", "worker_error": "Ошибка worker",
    "worker_start_failed": "Не удалось запустить worker", "mutex_unavailable": "Mutex недоступен",
    "owner_unbound": "Владелец не привязан", "challenge_invalid": "Код привязки неверен",
    "challenge_expired": "Код привязки истёк", "attempts_exhausted": "Попытки исчерпаны",
    "user_approval_required": "Ожидает подтверждения в Desktop",
}
_ACTIVITY_ACTION_LABELS = {
    "get_accounts": "Счета", "get_balances": "Остатки",
    "get_transactions": "Операции", "get_cashflow": "Денежный поток",
    "get_debts": "Долги", "get_upcoming_payments": "Будущие платежи",
    "get_balance_history": "История остатков",
    "get_financial_summary": "Финансовая сводка", "get_sync_status": "Статус синхронизации",
    "request_data_refresh": "Запрос обновления", "get_refresh_status": "Статус запроса",
}
_AUTH_DIAGNOSTIC_LABELS = {
    "check_started": "Начало проверки", "state_detected": "Состояние обнаружено",
    "form_detected": "Форма обнаружена", "policy_selected": "Выбрана политика",
    "provider_selected": "Выбран provider", "provider_result": "Результат provider",
    "authorization_confirmed": "Авторизация подтверждена",
    "authorization_missing": "Авторизация не подтверждена",
    "authorization_wait_started": "Ожидание формы начато",
    "authorization_wait_finished": "Ожидание формы завершено",
    "check_finished": "Проверка завершена",
}
_AUTH_VALUE_LABELS = {
    "active_session": "активная сессия", "pin_required": "требуется PIN",
    "session_expired": "сессия истекла", "authentication_required": "требуется вход",
    "additional_verification": "дополнительная проверка", "unknown": "неизвестно",
    "signed_in": "выполнен вход", "login": "вход", "pin": "PIN",
    "additional_check": "дополнительная проверка",
    "bounded_interactive_wait": "ожидание пользователя",
    "existing_session_only": "только существующая сессия", "tray": "трей",
    "bank_supported_quick_access": "штатный быстрый вход T-ID",
    "scheduled": "планировщик", "mcp": "MCP", "local_cli": "CLI",
    "manual_browser": "браузерный вход", "t_id_credential_manager": "провайдер T-ID",
    "authenticated": "вход подтверждён", "auth_required": "требуется вход",
    "invalid_credentials": "неверный credential", "not_confirmed": "не подтверждено",
    "provider_error": "ошибка provider", "not_invoked": "не вызывался",
    "stabilized": "форма стабилизирована", "timeout": "истекло ожидание формы",
    "authorization_timeout": "истекло ожидание",
    "authorization_not_confirmed": "вход не подтверждён",
    "additional_verification_required": "нужна дополнительная проверка",
    "credential_missing": "credential отсутствует",
    "unknown_authorization_state": "неизвестное состояние авторизации",
    "authentication_provider_error": "ошибка provider",
    "quick_login_form_not_detected": "форма входа не найдена",
    "t_id_credential_missing": "credential T-ID отсутствует",
    "t_id_form_not_ready": "форма T-ID не готова",
    "unexpected_auth_origin": "неожиданный источник авторизации",
    "quick_login_form_mismatch": "форма входа не совпала",
    "credential_store_unavailable": "хранилище credential недоступно",
    "credential_invalid_format": "неверный формат credential",
    "quick_login_form_not_empty": "форма входа уже заполнена",
    "quick_login_cell_not_active": "поле PIN неактивно",
    "quick_login_input_not_confirmed": "ввод PIN не подтверждён",
    "quick_login_next_cell_not_active": "следующее поле PIN неактивно",
}
_SYNC_STATE_LABELS = {
    "idle": "Ожидание", "running": "Выполняется", "completed": "Завершено",
    "failed": "Ошибка", "success": "Успешно", "partial": "Частично",
    "auth_required": "Требуется авторизация", "AUTH_REQUIRED": "Требуется авторизация",
    "waiting_access": "Ожидает локальный допуск", "waiting": "Ожидает запуска",
    "paused": "Приостановлен", "blocked": "Заблокирован",
    "degraded": "Деградация (редкие повторы)",
    "declined_locally": "Отклонено локально", "request_expired": "Запрос истёк",
    "abandoned_after_process_exit": "Прервано после завершения процесса",
}
_ACCESS_STATE_LABELS = {
    "GRANTED": "Разрешён", "AUTHORIZED": "Разрешён", "LOCKED": "Закрыт", "REVOKED": "Отозван",
    "EXPIRED": "Истёк", "AUTH_REQUIRED": "Требуется авторизация",
    "DISABLED": "Управление выключено",
}
_ACCESS_REASON_LABELS = {
    "coordinator_busy": "координатор временно занят",
    "state_unavailable": "состояние допуска недоступно",
    "invalid_state": "состояние допуска повреждено",
}
_MCP_RETRY_REASONS = {
    "tunnel_not_owned": "Принадлежность Tunnel не подтверждена.",
    "tunnel_stop_failed": "Не удалось остановить Tunnel.",
    "tunnel_start_failed": "Не удалось запустить Tunnel.",
    "unsupported_country_region_territory": "Региональный отказ.",
    "control_plane_poll_timeout": "Нет свежего успешного poll.",
}
_TRANSPORT_LABELS = {"ready": "Готов", "not_ready": "Не готов", "unavailable": "Недоступен"}
_LAUNCH_STARTED = time.perf_counter()
_ACTIVITY_REFRESH_INTERVAL_MS = 2500


def _format_access_remaining(seconds: int) -> str:
    hours, remainder = divmod(max(0, seconds), 3600)
    minutes, seconds_left = divmod(remainder, 60)
    if hours:
        return f"{hours} ч {minutes:02d} мин"
    if minutes:
        return f"{minutes} мин {seconds_left:02d} сек"
    return f"{seconds_left} сек"


def should_notify_sync_result(result: dict[str, object] | None) -> bool:
    """Keep routine successful refreshes quiet; surface partial and failed runs."""
    return not result or result.get("status") != "success" or bool(
        result.get("capture_stopped")
    )


def _scheduled_outcome(result: dict[str, object] | None) -> bool | str:
    classification = classify_sync_result(result)
    if classification.browser_close_failed:
        return "BROWSER_CLOSE_FAILED"
    if classification.category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED:
        return "AUTH_REQUIRED"
    if classification.category in {SyncOutcomeCategory.SUCCESS, SyncOutcomeCategory.PARTIAL}:
        return True
    if classification.category in {
        SyncOutcomeCategory.TRANSIENT_TECHNICAL,
        SyncOutcomeCategory.AUTH_UNCERTAIN,
    }:
        reason = classification.reason_code or "browser_error"
        return f"RETRY_TRANSIENT:{reason}"
    if classification.reason_code:
        return f"BLOCKED:{classification.reason_code}"
    return False


def _safe_error_message(code: object) -> str | None:
    if not isinstance(code, str):
        return None
    return _UI_ERROR_MESSAGES.get(code) or format_reason_label(code)


def _desktop_sync_prompt(_message: str) -> str:
    """Let visible auth state and response waits continue without terminal input."""
    return ""


def localize_sync_stage(message: str) -> str:
    exact = {
        "Sync: opening isolated persistent Firefox.": "Запускаю отдельный профиль Firefox…",
        "Sync: opening the bank sign-in page.": "Открываю официальную страницу входа…",
        "T-ID PIN form detected; Easy Finance will try its local credential once.": (
            "Форма быстрого входа найдена. Easy Finance один раз проверит локальную запись."
        ),
        "Sign-in required; complete preliminary bank steps manually. Easy Finance will enter "
        "the saved T-ID code once when its form appears.": (
            "Банк запросил вход. Пройдите предварительные шаги; код T-ID приложение введёт "
            "один раз, когда появится нужная форма."
        ),
        "Authorization: additional bank verification; follow it in Firefox.": (
            "Банк запросил дополнительную проверку. Пройдите её в Firefox."
        ),
        "Authorization state unclear; inspect Firefox. Do not enter the quick PIN; Easy Finance "
        "will try its local credential once if the T-ID form appears.": (
            "Проверьте окно Firefox. Не вводите PIN быстрого входа: приложение попробует "
            "локальную запись, если появится форма T-ID."
        ),
        "Authorization: active session detected.": "Действующая банковская сессия найдена.",
        "Both required responses were observed; closing Firefox and saving the session.": (
            "Данные получены. Закрываю отдельное окно Firefox и сохраняю профиль."
        ),
        "Sync stopped before reading data; authentication was not confirmed.": (
            "Вход не подтверждён за отведённое время. Сбор данных остановлен."
        ),
        "Sync stopped while waiting for accounts data.": (
            "Не получен ответ раздела счетов. Синхронизация остановлена."
        ),
        "Sync stopped while waiting for operations data.": (
            "Не получен ответ раздела операций. Синхронизация остановлена."
        ),
        "Capture stopped after an access or response error.": (
            "Банк отказал в доступе или вернул неожиданный ответ. Сбор остановлен."
        ),
        "Browser capture failed; safe stage and category were saved.": (
            "Ошибка браузера. Тип и этап доступны в пункте «Диагностика»."
        ),
    }
    if message in exact:
        return exact[message]
    if message.startswith("Opening accounts through"):
        return "Открываю раздел счетов…"
    if message.startswith("Opening operations through"):
        return "Открываю раздел операций…"
    if message.startswith("Accounts section is already open"):
        return "Раздел счетов уже открыт; ожидаю ответ…"
    if message.startswith("Operations section is already open"):
        return "Раздел операций уже открыт; ожидаю ответ…"
    if message.startswith("Accounts section already observed"):
        return "Ответ по счетам уже получен."
    if message.startswith("Operations section already observed"):
        return "Ответ по операциям уже получен."
    if message.startswith("Accounts response observed"):
        return "Ответ раздела счетов получен."
    if message.startswith("Operations response observed"):
        return "Ответ раздела операций получен."
    if message.startswith("Navigation diagnostic (accounts)"):
        return "Откройте раздел счетов в Firefox; сбор продолжится автоматически."
    if message.startswith("Navigation diagnostic (operations)"):
        return "Откройте раздел операций в Firefox; сбор продолжится автоматически."
    if message.startswith("Authorization:"):
        return "Требуется ручная проверка входа в Firefox."
    return "Выполняется синхронизация Easy Finance…"


def _local_activity_timestamp(value: object) -> str:
    if not isinstance(value, str):
        return "—"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return "—"
    if parsed.tzinfo is None:
        return "—"
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")


def _activity_label(mapping: dict[str, str], value: object) -> str:
    if value is None:
        return "—"
    return mapping.get(value, "Неизвестно") if isinstance(value, str) else "Неизвестно"


def _activity_export_text(events: list[dict[str, str | int | None]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow((
        "Время", "Источник", "Событие", "Операция", "Результат", "Причина",
        "Длительность, мс", "Request ID", "Run ID", "Build ID", "ID допуска",
        "Срок допуска",
    ))
    for event in events:
        writer.writerow((
            _local_activity_timestamp(event.get("occurred_at")),
            _activity_label(_ACTIVITY_SOURCE_LABELS, event.get("source")),
            _activity_label(_ACTIVITY_EVENT_LABELS, event.get("event_type")),
            _activity_label(_ACTIVITY_ACTION_LABELS, event.get("action")),
            _activity_label(_ACTIVITY_STATUS_LABELS, event.get("status")),
            _activity_label(_ACTIVITY_REASON_LABELS, event.get("reason")),
            event.get("duration_ms") if event.get("duration_ms") is not None else "—",
            event.get("request_id") or "—", event.get("run_id") or "—",
            event.get("build_id") or "—", event.get("access_id") or "—",
            _local_activity_timestamp(event.get("access_expires_at")),
        ))
    return output.getvalue()


def _write_activity_export(path: str | Path, events: list[dict[str, str | int | None]]) -> None:
    Path(path).write_text(_activity_export_text(events), encoding="utf-8", newline="\n")


def _selected_activity_events(
    selected_ids: tuple[str, ...],
    events: dict[str, dict[str, str | int | None]],
) -> list[dict[str, str | int | None]]:
    return [events[event_id] for event_id in selected_ids if event_id in events]


def _select_all_activity_rows(table: Any) -> str:
    children = table.get_children()
    if children:
        table.selection_set(children)
    return "break"


class DesktopApplication:
    def __init__(self, root: Tk) -> None:
        self.root = root
        self.root.withdraw()
        self.database = database_path()
        self.settings = DesktopSettings(self.database.parent / "desktop-settings.json")
        self.coordinator = LocalSyncCoordinator(
            self.database.parent / "desktop-sync-state.json",
            ttl_seconds=self.settings.ttl_seconds(),
        )
        self.access = AccessManager(
            self.coordinator, initialize=self.settings.access_control_enabled()
        )
        self.telegram_status_provider = CachedOperationalStatusProvider()
        self._last_scheduler_event: tuple[str, str | None] | None = None
        self.scheduler = AutonomousSyncScheduler(
            sync_action=self._scheduled_sync,
            access_allowed=self._scheduler_access_allowed,
            mode=self.settings.sync_mode(),
            interval_seconds=self.settings.sync_interval_seconds(),
            on_state=self._scheduler_state_changed,
        )
        self.scheduler.set_paused(self.settings.automatic_sync_paused())
        try:
            persisted = self.coordinator.status(last_sync_at=None)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            persisted = {}
        persisted_state = persisted.get("scheduler_state")
        persisted_reason = persisted.get("scheduler_reason")
        persisted_failures = persisted.get("scheduler_consecutive_failures")
        self.scheduler.restore_barrier_state(
            browser_close_blocked=bool(persisted.get("browser_close_blocked")),
            scheduler_state=persisted_state if isinstance(persisted_state, str) else None,
            scheduler_reason=persisted_reason if isinstance(persisted_reason, str) else None,
            consecutive_failures=(
                persisted_failures
                if isinstance(persisted_failures, int)
                and not isinstance(persisted_failures, bool)
                else 0
            ),
        )
        if self.scheduler.browser_close_blocked or bool(persisted.get("browser_close_blocked")):
            self._try_clear_browser_close_barrier()
        initial_snap = self.scheduler.snapshot()
        self._scheduler_state_changed(
            SchedulerStatus(
                initial_snap.state,
                initial_snap.last_reason,
                initial_snap.consecutive_failures,
            )
        )
        self.credentials = CredentialStore()
        self.tunnel = TunnelManager(key_provider=self.credentials.get)
        self.mcp_guard = McpConnectionGuard(
            self.tunnel, self.database.parent / "mcp-connection-guard.json",
            enabled=self.settings.suspend_mcp_on_region_rejection,
        )
        self._mcp_retry_running = False
        self._region_notified = False
        self._bank_auth_notifications = AuthNotificationPolicy()
        self._telegram_notifications = OperationalNotifications()
        self._last_telegram_binding = self.settings.telegram_owner_binding()
        self._last_bank_auth_episode: str | None = None
        self.telegram = TelegramDesktopController(
            settings=self.settings,
            credentials=self.credentials,
            coordinator=self.coordinator,
            status_provider=self.telegram_status_provider,
            database=self.database,
            sync_preferences=self._telegram_sync_preferences,
            set_sync_preferences=self._set_telegram_sync_preferences,
            set_sync_paused=self._set_telegram_sync_paused,
            request_sync=self._request_telegram_sync,
        )
        self.icon: pystray.Icon | None = None
        self._closed = False
        self._last_request_id: str | None = None
        self._sync_thread: threading.Thread | None = None
        self._sync_completed = threading.Event()
        self._close_when_idle = False
        self._progress_window: Toplevel | None = None
        self._settings_window: Toplevel | None = None
        self._activity_window: Toplevel | None = None
        self._overview_window: Toplevel | None = None
        self._overview_label: ttk.Label | None = None
        self._overview_access_label: ttk.Label | None = None
        self._settings_access_label: ttk.Label | None = None
        self._mcp_settings_status: ttk.Label | None = None
        self._access_tick_id: str | None = None
        self._telegram_status_tick_id: str | None = None
        self._telegram_status_probe_lock = threading.Lock()
        self._telegram_status_probe_thread: threading.Thread | None = None
        self._telegram_control_lock = threading.Lock()
        self._telegram_control_thread: threading.Thread | None = None
        self._telegram_status_label: ttk.Label | None = None
        self._telegram_delivery_label: ttk.Label | None = None
        self._telegram_pairing_label: ttk.Label | None = None
        self._telegram_pending_prompt_user: int | None = None
        self._access_warning_sent_for: str | None = None
        self._access_expiry_sent_for: str | None = None
        self._overview_pause_button: ttk.Button | None = None
        self._progress_label: ttk.Label | None = None
        self._progress_bar: ttk.Progressbar | None = None
        self._sync_result: dict[str, object] | None = None
        self._runtime_events_path = self.database.parent / "desktop-runtime-events.json"

    def _telegram_sync_preferences(self) -> tuple[SyncMode, int, bool]:
        return (self.settings.sync_mode(), self.settings.sync_interval_seconds(),
                self.settings.automatic_sync_paused())

    def _set_telegram_sync_preferences(self, mode: SyncMode, interval_seconds: int) -> None:
        self.settings.set_sync(mode, interval_seconds)
        self.scheduler.configure(mode, interval_seconds)
        self.telegram_status_provider.update_scheduler(self.scheduler.snapshot())

    def _set_telegram_sync_paused(self, paused: bool) -> None:
        self.settings.set_automatic_sync_paused(paused)
        self.scheduler.set_paused(paused)
        self.telegram_status_provider.update_scheduler(self.scheduler.snapshot())

    def _scheduler_access_allowed(self) -> bool:
        if not self.settings.access_control_enabled():
            return not self.settings.automatic_sync_paused()
        status = self.access.status()
        access_state = getattr(status.state, "value", status.state)
        cached_status = self.telegram_status_provider.snapshot()
        scheduler = self.scheduler.snapshot()
        self.telegram_status_provider.update(OperationalSnapshot(
            desktop_running=cached_status.desktop_running,
            mcp_ready=cached_status.mcp_ready,
            access_state=(access_state if isinstance(access_state, str) else "UNKNOWN"),
            access_remaining_seconds=(
                status.remaining_seconds if status.pass_access_on else None
            ),
            last_sync_at=cached_status.last_sync_at,
            last_sync_outcome=cached_status.last_sync_outcome,
            last_sync_notice=cached_status.last_sync_notice,
            scheduler_state=scheduler.state,
            scheduler_reason=scheduler.last_reason,
            scheduler_consecutive_failures=scheduler.consecutive_failures,
            sync_mode=scheduler.mode,
            sync_interval_seconds=scheduler.interval_seconds,
            sync_paused=scheduler.paused,
            next_sync_at=scheduler.next_scheduled_sync_at,
        ))
        if status.reason_code == "coordinator_busy":
            raise CoordinatorBusy("sync coordination is temporarily busy")
        if status.reason_code is not None:
            raise CoordinatorStateUnavailable("local access state is unavailable")
        return status.pass_access_on and not self.settings.automatic_sync_paused()

    def _scheduler_state_changed(self, status: SchedulerStatus) -> None:
        self.telegram_status_provider.update_scheduler(self.scheduler.snapshot())
        try:
            self.coordinator.set_scheduler(
                status.state,
                self.scheduler.next_scheduled_sync_at.timestamp()
                if hasattr(self, "scheduler") else None,
                status.reason,
                consecutive_failures=status.consecutive_failures,
            )
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            pass
        key = (status.state, status.reason)
        if status.reason is not None and key != getattr(self, "_last_scheduler_event", None):
            try:
                self.coordinator.activity_record(
                    "scheduled_skipped", "scheduled", "skipped", reason=status.reason
                )
            except Exception:
                pass
        self._last_scheduler_event = key

    def start(self) -> None:
        if (
            not self.mcp_guard.blocked
            and not self.credentials.get() and not self.tunnel.check_health().ready
        ):
            secret = simpledialog.askstring(
                "Настройка Easy Finance",
                "Введите ограниченный Tunnel API Key. Ключ будет сохранён в "
                "Диспетчере учётных данных Windows.",
                show="*",
                parent=self.root,
            )
            if not secret:
                self.close()
                return
            self.credentials.set(secret)
            secret = ""
        state = self.mcp_guard.start()
        if state.status not in {"ready", "region_blocked"}:
            messagebox.showwarning(
                "Туннель Easy Finance",
                f"Состояние туннеля: {state.status}. Если локальный порт занят, "
                "второй процесс не запускается.",
                parent=self.root,
            )
        self._start_tray()
        self.scheduler.start()
        self._schedule_access_tick()
        self._start_telegram()
        threading.Thread(target=self._monitor_mcp_region, daemon=True).start()
        record_runtime_event(
            self._runtime_events_path,
            phase="ready",
            build_id=get_build_info().build_id,
            elapsed_ms=(time.perf_counter() - _LAUNCH_STARTED) * 1000,
            reason="startup_complete",
        )
        self.root.after(1500, self._poll_mcp_request)
        self.root.after(1500, self._poll_bank_auth_notifications)
        self.root.mainloop()

    def _monitor_mcp_region(self) -> None:
        while not self.mcp_guard.closing.is_set():
            try:
                previous = self.mcp_guard.external_status
                previous_stop_failed = self.mcp_guard.stop_failed
                blocked = self.mcp_guard.check()
                observation = self.mcp_guard.last_observation
                if observation.http_status == 403 and observation.regional:
                    if not self._region_notified:
                        self._region_notified = True
                        self._on_ui(lambda: self._notify(REGION_MESSAGE, force=True))
                elif self.mcp_guard.external_status == "available":
                    self._region_notified = False
                recovery = self.mcp_guard.recover_if_due()
                if recovery is not None:
                    self.coordinator.activity_record(
                        "mcp_connection_checked", "system", "success" if recovery else "failed",
                        reason=self.mcp_guard.last_retry_reason,
                        build_id=get_build_info().build_id,
                    )
                    self._on_ui(lambda: self._mcp_guard_changed(notify=False))
                if blocked:
                    self.coordinator.activity_record(
                        "mcp_region_blocked", "system", "required",
                        reason=REGION_REASON, build_id=get_build_info().build_id,
                    )
                if (
                    blocked or previous != self.mcp_guard.external_status
                    or previous_stop_failed != self.mcp_guard.stop_failed
                ):
                    def update_guard(notify: bool = False) -> None:
                        self._mcp_guard_changed(notify=notify)

                    self._on_ui(update_guard)
            except Exception:
                # Tunnel diagnostics must not interrupt Desktop or the scheduler.
                pass
            self.mcp_guard.closing.wait(5)

    def _mcp_guard_changed(self, *, notify: bool = True) -> None:
        if notify and self.mcp_guard.blocked:
            self._notify(
                REGION_MESSAGE if not self.mcp_guard.stop_failed else
                "Региональный отказ MCP. Не удалось остановить проверенный Tunnel."
                , force=True,
            )
        self._refresh_overview()
        label = getattr(self, "_mcp_settings_status", None)
        if label is not None and label.winfo_exists():
            label.configure(text=self._mcp_guard_message())

    def _mcp_guard_message(self) -> str:
        retry_reason = _MCP_RETRY_REASONS.get(self.mcp_guard.last_retry_reason)
        if retry_reason and self.mcp_guard.external_status != "available":
            return f"Переподключение MCP не подтверждено. {retry_reason}"
        if not self.mcp_guard.blocked:
            return {
                "rate_limited": "Внешний MCP: ограничение запросов HTTP 429.",
                "forbidden": "Внешний MCP: HTTP 403, причина не классифицирована.",
                "available": "Control plane: последний poll успешен.",
                "disconnected": "Control plane: соединение потеряно. Проверьте Tunnel.",
            }.get(self.mcp_guard.external_status, "Внешний MCP: доступность неизвестна.")
        if self.mcp_guard.stop_failed:
            return "Региональный отказ MCP. Не удалось остановить проверенный Tunnel."
        return REGION_MESSAGE

    def _check_mcp_connection(self, *, reconnect: bool = False) -> None:
        if self._mcp_retry_running or (not reconnect and not self.mcp_guard.blocked):
            return
        self._mcp_retry_running = True

        def run() -> None:
            try:
                success = self.mcp_guard.retry(reconnect=reconnect)
                self.coordinator.activity_record(
                    "mcp_connection_checked", "system", "success" if success else "failed",
                    reason=self.mcp_guard.last_retry_reason,
                    build_id=get_build_info().build_id,
                )
            except Exception:
                success = False
            def finish() -> None:
                self._mcp_retry_running = False
                self._notify(
                    "Control plane подтвердил успешный poll." if success else
                    "Не удалось подтвердить подключение MCP. Причина: "
                    + _MCP_RETRY_REASONS.get(
                        self.mcp_guard.last_retry_reason, "Проверьте состояние Tunnel."
                    ),
                    force=True,
                )
                self._refresh_overview()
                label = getattr(self, "_mcp_settings_status", None)
                if label is not None and label.winfo_exists():
                    label.configure(text=self._mcp_guard_message())
            self._on_ui(finish)

        threading.Thread(target=run, daemon=True).start()

    def _reconnect_mcp(self) -> None:
        self._check_mcp_connection(reconnect=True)

    def _start_telegram(self) -> None:
        try:
            self.telegram.start_with_desktop()
        except Exception:
            # Telegram is an optional interface and cannot block the Desktop stack.
            pass
        self._start_telegram_status_probe()
        self._refresh_telegram_status()
        self._schedule_telegram_status_tick()

    def _schedule_telegram_status_tick(self) -> None:
        if not self._closed:
            self._telegram_status_tick_id = self.root.after(
                5000, self._telegram_status_tick
            )

    def _telegram_status_tick(self) -> None:
        self._telegram_status_tick_id = None
        if self._closed:
            return
        self._start_telegram_status_probe()
        self._refresh_telegram_status()
        self._schedule_telegram_status_tick()

    def _start_telegram_status_probe(self) -> bool:
        if self._closed:
            return False
        with self._telegram_status_probe_lock:
            if (
                self._telegram_status_probe_thread is not None
                and self._telegram_status_probe_thread.is_alive()
            ):
                return False
            probe = threading.Thread(
                target=self._collect_telegram_status,
                name="EasyFinanceTelegramStatusProbe",
                daemon=True,
            )
            self._telegram_status_probe_thread = probe
            try:
                probe.start()
            except Exception:
                self._telegram_status_probe_thread = None
                return False
        return True

    def _collect_telegram_status(self) -> None:
        """Probe local components off Tk; publish only a cached immutable snapshot."""
        try:
            self.telegram.reconcile_bot_identity()
            self.telegram.scan_financial_notifications()
        except Exception:
            pass
        try:
            if self.settings.access_control_enabled():
                access = self.access.status()
                access_state = getattr(access.state, "value", access.state)
                remaining = access.remaining_seconds if access.pass_access_on else None
            else:
                access_state, remaining = "DISABLED", None
        except Exception:
            access_state, remaining = "UNKNOWN", None
        try:
            coordinator_state = self.coordinator.status(last_sync_at=None)
        except Exception:
            coordinator_state = {}
        try:
            tunnel_state = self.tunnel.check_health()
            mcp_ready: bool | None = bool(tunnel_state.health_ok and tunnel_state.ready)
        except Exception:
            mcp_ready = None
        last_sync_at = None
        completed = coordinator_state.get("last_sync_completed_at")
        if isinstance(completed, str):
            try:
                parsed = datetime.fromisoformat(completed)
                if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                    last_sync_at = parsed
            except ValueError:
                pass
        outcome = coordinator_state.get("last_sync_outcome")
        if not isinstance(outcome, str) or outcome not in {
            "success", "partial", "failed", "auth_required",
        }:
            outcome = None
        scheduler = self.scheduler.snapshot()
        self.telegram_status_provider.update(OperationalSnapshot(
            desktop_running=not self._closed,
            mcp_ready=mcp_ready,
            access_state=(access_state if isinstance(access_state, str) else "UNKNOWN"),
            access_remaining_seconds=remaining,
            last_sync_at=last_sync_at,
            last_sync_outcome=outcome,
            last_sync_notice=(
                sync_notice(coordinator_state["last_sync_notice"])
                if isinstance(coordinator_state.get("last_sync_notice"), dict) else None
            ),
            scheduler_state=scheduler.state,
            scheduler_reason=scheduler.last_reason,
            scheduler_consecutive_failures=scheduler.consecutive_failures,
            sync_mode=scheduler.mode,
            sync_interval_seconds=scheduler.interval_seconds,
            sync_paused=scheduler.paused,
            next_sync_at=scheduler.next_scheduled_sync_at,
        ))
    def _refresh_telegram_status(self) -> None:
        """Render current snapshots on Tk; this method performs no I/O or joins."""
        self._update_telegram_settings_labels()
        if self.icon is not None:
            self.icon.title = self._tray_access_tooltip()

    def _update_telegram_settings_labels(self) -> None:
        delivery_label = self._telegram_delivery_label
        if delivery_label is not None and delivery_label.winfo_exists():
            delivered, reason = self.telegram.delivery_status
            timestamp = (datetime.fromtimestamp(delivered).astimezone().strftime("%d.%m.%Y %H:%M")
                         if delivered else "нет данных")
            reasons = {"unknown": "результат отправки неизвестен", "failed": "ошибка доставки",
                       "rate_limited": "ограничение Telegram", "network_error": "ошибка сети",
                       "server_error": "ошибка сервера",
                       "binding_unconfirmed": "привязка счёта не подтверждена",
                       "snapshot_mismatch": "снимок баланса не совпал",
                       "snapshot_unavailable": "снимок баланса недоступен"}
            delivery_label.configure(
                text=f"Последняя доставка: {timestamp} · {reasons.get(reason or '', 'без ошибок')}"
            )
        status_label = self._telegram_status_label
        if status_label is not None and status_label.winfo_exists():
            snapshot = self.telegram.worker.snapshot()
            state_labels = {
                TelegramState.DISABLED: "Выключен",
                TelegramState.STOPPED: "Остановлен",
                TelegramState.STARTING: "Запускается",
                TelegramState.CONNECTED: "Подключён",
                TelegramState.RECONNECTING: "Переподключение",
                TelegramState.FAILED: "Ошибка",
                TelegramState.STOPPING: "Останавливается",
                TelegramState.STOP_FAILED: "Остановка не завершена",
            }
            healthy = snapshot.is_healthy()
            state_text = state_labels[snapshot.state]
            reason_value = snapshot.reason
            if snapshot.state is TelegramState.CONNECTED and not healthy:
                state_text = "Нет свежего ответа API"
                if reason_value is None:
                    reason_value = "health_stale"
            last_success = (
                snapshot.last_success_at.astimezone().strftime("%d.%m.%Y %H:%M:%S")
                if snapshot.last_success_at is not None else "нет"
            )
            reason = _activity_label(_ACTIVITY_REASON_LABELS, reason_value)
            status_label.configure(
                text=(
                    f"Статус: {state_text}\n"
                    f"Последнее обращение к API: {last_success}\n"
                    f"Причина: {reason}"
                )
            )
        pairing_label = self._telegram_pairing_label
        if pairing_label is not None and pairing_label.winfo_exists():
            user_id = self.telegram.pairing.pending_user_id
            bot_id = self.telegram.pairing.pending_bot_id
            if user_id is not None and bot_id is not None:
                text = f"Ожидает локального подтверждения: User ID {user_id}, Bot ID {bot_id}."
            elif self.telegram.pairing.owner_id is not None:
                text = "Состояние привязки: владелец подтверждён локально."
            else:
                text = "Состояние привязки: владелец не привязан."
            pairing_label.configure(text=text)

    def _run_telegram_control_action(
        self,
        action: Callable[[], object],
        on_complete: Callable[[bool, object | None], None],
    ) -> bool:
        """Run potentially blocking Telegram lifecycle work outside the Tk thread."""
        if self._closed or not self._telegram_control_lock.acquire(blocking=False):
            return False
        result: list[tuple[bool, object | None]] = []

        def run_action() -> None:
            try:
                result.append((True, action()))
            except Exception:
                # The UI receives only a safe success/failure flag, never exception text.
                result.append((False, None))
            finally:
                self._telegram_control_lock.release()

        worker = threading.Thread(
            target=run_action,
            name="EasyFinanceTelegramControl",
            daemon=True,
        )
        self._telegram_control_thread = worker
        try:
            worker.start()
        except Exception:
            self._telegram_control_thread = None
            self._telegram_control_lock.release()
            return False

        def poll_result() -> None:
            if self._closed:
                return
            if worker.is_alive():
                self.root.after(25, poll_result)
                return
            self._telegram_control_thread = None
            self._refresh_telegram_status()
            if result:
                on_complete(*result[0])

        self.root.after(25, poll_result)
        return True

    def _shutdown_telegram_in_background(self) -> None:
        """Finish Telegram shutdown without making Desktop close wait on its worker."""
        try:
            self.telegram.request_shutdown()
        except Exception:
            pass

        def stop_telegram() -> None:
            with self._telegram_control_lock:
                try:
                    self.telegram.shutdown(timeout=5.0)
                except Exception:
                    pass

        try:
            threading.Thread(
                target=stop_telegram,
                name="EasyFinanceTelegramShutdown",
                daemon=True,
            ).start()
        except Exception:
            pass

    def _start_tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("Обновить данные", lambda: self._on_ui(self._manual_refresh)),
            pystray.MenuItem("Состояние подключения", lambda: self._on_ui(self._show_connection)),
            pystray.MenuItem("Последняя синхронизация", lambda: self._on_ui(self._show_last_sync)),
            pystray.MenuItem("Состояние приложения", lambda: self._on_ui(self._show_overview)),
            pystray.MenuItem("Журнал активности", lambda: self._on_ui(self._show_activity)),
            pystray.MenuItem("Диагностика", lambda: self._on_ui(self._show_diagnostics)),
            pystray.MenuItem("Открыть панель туннеля", lambda: self._on_ui(self._open_panel)),
            pystray.MenuItem("Настройки", lambda: self._on_ui(self._show_settings)),
            pystray.MenuItem("Завершить работу", lambda: self._on_ui(self.close)),
        )
        self.icon = pystray.Icon(
            "easy-finance", self._make_icon(), self._tray_access_tooltip(), menu,
        )
        self.icon.run_detached()

    def _tray_access_tooltip(self) -> str:
        telegram = self.telegram.worker.snapshot()
        telegram_state = (
            "готов" if telegram.is_healthy()
            else "выкл" if not telegram.enabled
            else "не готов"
        )
        status = self.telegram_status_provider.snapshot()
        mcp_state = (
            "готов" if status.mcp_ready is True
            else "недоступен" if status.mcp_ready is False
            else "неизвестен"
        )
        access_label = _activity_label(_ACCESS_STATE_LABELS, status.access_state)
        return (
            f"Desktop: работает | Telegram: {telegram_state} | "
            f"MCP: {mcp_state} | Допуск: {access_label}"
        )[:127]

    @staticmethod
    def _tray_access_detail(status: Any) -> str:
        state_value = getattr(status.state, "value", status.state)
        if status.pass_access_on:
            if getattr(status, "indefinite", False):
                return "Допуск бессрочно до выхода"
            expires_at = getattr(status, "expires_at", None)
            if expires_at is not None:
                expiry = expires_at.astimezone().strftime("до %H:%M")
                remaining = _format_access_remaining(status.remaining_seconds)
                return f"Допуск {expiry}; осталось {remaining}"
            return "Допуск активен"
        reason_code = getattr(status, "reason_code", None)
        if isinstance(reason_code, str):
            reason = _ACCESS_REASON_LABELS.get(reason_code, "доступ закрыт")
        else:
            state = (
                AccessState(state_value)
                if isinstance(state_value, str) and state_value in AccessState._value2member_map_
                else AccessState.LOCKED
            )
            reason = {
                AccessState.LOCKED: "не выдан",
                AccessState.REVOKED: "отозван",
                AccessState.EXPIRED: "срок истёк",
                AccessState.AUTH_REQUIRED: "нужна авторизация",
            }.get(state, "доступ закрыт")
        return f"Причина: {reason}"

    def _access_summary(self) -> str:
        if not self.settings.access_control_enabled():
            return "Управление локальным доступом выключено"
        status = self.access.status()
        state_value = getattr(status.state, "value", status.state)
        state = _activity_label(_ACCESS_STATE_LABELS, state_value)
        pass_access_on = bool(getattr(status, "pass_access_on", False))
        indefinite = bool(getattr(status, "indefinite", False))
        expires_at = getattr(status, "expires_at", None)
        if pass_access_on and indefinite:
            return f"Локальный допуск: {state}, бессрочно до выхода"
        if pass_access_on and expires_at is not None:
            expiry = expires_at.astimezone().strftime("%d.%m.%Y %H:%M:%S")
            return (f"Локальный допуск: {state} до {expiry}; "
                    f"осталось {_format_access_remaining(status.remaining_seconds)}")
        reasons = {
            AccessState.LOCKED: "не выдан в текущем запуске",
            AccessState.REVOKED: "отозван пользователем",
            AccessState.EXPIRED: "срок истёк",
            AccessState.AUTH_REQUIRED: "банк требует повторную авторизацию",
        }
        reason_state: AccessState | None = None
        if isinstance(state_value, str) and state_value in AccessState._value2member_map_:
            reason_state = AccessState(state_value)
        reason_code = getattr(status, "reason_code", None)
        reason = (
            _ACCESS_REASON_LABELS.get(reason_code, "доступ закрыт")
            if isinstance(reason_code, str) else "доступ закрыт"
        )
        if reason_code is None and reason_state is not None:
            reason = reasons.get(reason_state, reason)
        return f"Локальный допуск: {state}; причина: {reason}"

    def _schedule_access_tick(self) -> None:
        if not self._closed:
            self._access_tick_id = self.root.after(1000, self._access_tick)

    def _access_tick(self) -> None:
        self._access_tick_id = None
        if self._closed:
            return
        if not self.settings.access_control_enabled():
            if (
                self._overview_access_label is not None
                and self._overview_access_label.winfo_exists()
            ):
                self._overview_access_label.configure(text=self._access_summary())
            if (
                self._settings_access_label is not None
                and self._settings_access_label.winfo_exists()
            ):
                self._settings_access_label.configure(text=self._access_summary())
            if self.icon is not None:
                try:
                    self.icon.title = (
                        f"{self._tray_access_tooltip()} | Управление доступом выключено"
                    )[:127]
                except Exception:
                    pass
            self._schedule_access_tick()
            return
        status = self.access.status()
        expiry_key = getattr(status, "grant_id", None)
        expiry = getattr(status, "expires_at", None)
        if expiry_key is not None and expiry is not None \
                and self.settings.access_expiry_notifications_enabled():
            if (status.pass_access_on and status.remaining_seconds <= 3600
                    and self._access_warning_sent_for != expiry_key):
                self._notify("Локальный допуск Easy Finance истечёт в течение 60 минут.")
                self._access_warning_sent_for = expiry_key
            if (status.state is AccessState.EXPIRED
                    and self._access_expiry_sent_for != expiry_key):
                self._notify("Локальный допуск Easy Finance истёк. Синхронизация закрыта.")
                self._access_expiry_sent_for = expiry_key
        summary = self._access_summary()
        if self._overview_access_label is not None and self._overview_access_label.winfo_exists():
            self._overview_access_label.configure(text=summary)
        if self._settings_access_label is not None and self._settings_access_label.winfo_exists():
            self._settings_access_label.configure(text=summary)
        if self.icon is not None:
            try:
                self.icon.title = (
                    f"{self._tray_access_tooltip()} | {self._tray_access_detail(status)}"
                )[:127]
            except Exception:
                pass
        self._schedule_access_tick()

    def _on_ui(self, callback: Callable[[], None]) -> None:
        if not self._closed:
            self.root.after(0, callback)

    @staticmethod
    def _make_icon() -> Image.Image:
        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, 60, 60), radius=13, fill="#176B55")
        draw.text((13, 19), "EF", fill="white", stroke_width=1)
        return image

    def _automatic_auth_policy(self) -> AuthorizationPolicy:
        """Determine automatic auth policy from fresh state after run reservation (fail-closed)."""
        try:
            if hasattr(self.coordinator, "is_credential_reentry_blocked"):
                blocked = self.coordinator.is_credential_reentry_blocked()
            else:
                fresh_state = self.coordinator.status(last_sync_at=None)
                blocked = bool(fresh_state.get("credential_reentry_blocked"))
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            blocked = True
        return (
            AuthorizationPolicy.EXISTING_SESSION_ONLY
            if blocked
            else AuthorizationPolicy.BANK_SUPPORTED_QUICK_ACCESS
        )

    def _try_clear_browser_close_barrier(
        self, *, profile_active: Callable[[], bool] | None = None
    ) -> bool:
        """Verify Firefox profile shutdown and clear coordinator + scheduler barriers together."""
        scheduler = getattr(self, "scheduler", None)
        memory_blocked = bool(scheduler is not None and scheduler.browser_close_blocked)
        try:
            cleared = self.coordinator.verify_and_clear_browser_close_barrier(
                profile_active=profile_active,
                force_verify=memory_blocked,
            )
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            return False
        if not cleared:
            if scheduler is not None and not scheduler.browser_close_blocked:
                scheduler.mark_browser_close_failed()
            return False
        if scheduler is not None and scheduler.browser_close_blocked:
            scheduler.confirm_browser_closed(verifier=lambda: False)
        return True

    def _manual_refresh(self) -> None:
        try:
            state = self.coordinator.status(last_sync_at=None)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            state = {}
        scheduler = getattr(self, "scheduler", None)
        if (
            bool(state.get("browser_close_blocked"))
            or (scheduler is not None and scheduler.browser_close_blocked)
        ) and not self._try_clear_browser_close_barrier():
            self._notify(
                "Запуск заблокирован: не подтверждено закрытие предыдущего экземпляра Firefox."
            )
            return
        if not self.coordinator.begin_manual_refresh():
            self._notify("Синхронизация уже выполняется или действует ограничение частоты.")
            return
        self._launch_sync_thread()

    def _request_telegram_sync(self) -> bool:
        try:
            state = self.coordinator.status(last_sync_at=None)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            state = {}
        scheduler = getattr(self, "scheduler", None)
        if (
            bool(state.get("browser_close_blocked"))
            or (scheduler is not None and scheduler.browser_close_blocked)
        ) and not self._try_clear_browser_close_barrier():
            self.telegram_status_provider.update_scheduler(self.scheduler.snapshot())
            return False
        accepted = self.scheduler.request_sync(clear_blocked=True)
        self.telegram_status_provider.update_scheduler(self.scheduler.snapshot())
        return accepted

    def _report_telegram_outage(self) -> None:
        # A failed or disabled desktop toast must not hide a later recovery.
        self._telegram_notifications.confirm_telegram_disconnect()
        self._try_notify("Связь Telegram потеряна.")

    def _scheduled_sync(self) -> bool | str:
        grant_id = ""
        if self.settings.access_control_enabled():
            access_status = self.access.status()
            if not access_status.pass_access_on or not access_status.grant_id:
                return "RETRY_LATER"
            grant_id = access_status.grant_id
        try:
            state = self.coordinator.status(last_sync_at=None)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            return "RETRY_LATER"
        if bool(state.get("browser_close_blocked")):
            if not self._try_clear_browser_close_barrier():
                return "BROWSER_CLOSE_FAILED"
            try:
                state = self.coordinator.status(last_sync_at=None)
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                return "RETRY_LATER"
        if state.get("pending_mcp_request"):
            try:
                self.coordinator.activity_record(
                    "scheduled_skipped", "scheduled", "skipped", reason="request_pending"
                )
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                return "RETRY_LATER"
            return "SKIPPED"
        try:
            started = self.coordinator.begin_scheduled_refresh(
                expected_access_id=grant_id or None
            )
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            return "RETRY_LATER"
        if not started:
            try:
                current_state = self.coordinator.status(last_sync_at=None)
                if bool(current_state.get("browser_close_blocked")):
                    return "BROWSER_CLOSE_FAILED"
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                return "RETRY_LATER"
            try:
                self.coordinator.activity_record(
                    "scheduled_skipped", "scheduled", "skipped", reason="already_running"
                )
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                return "RETRY_LATER"
            # The grant can change between the UI snapshot and the atomic begin.
            if self.settings.access_control_enabled():
                current_access = self.access.status()
                if not current_access.pass_access_on or current_access.grant_id != grant_id:
                    return "RETRY_LATER"
            return "SKIPPED"
        self._sync_result = None
        policy = self._automatic_auth_policy()
        self._run_manual_sync(
            authorization_policy=policy,
            authorization_source=AuthorizationSource.SCHEDULED,
            expected_grant_id=grant_id,
        )
        return _scheduled_outcome(self._sync_result)

    def _poll_bank_auth_notifications(self) -> None:
        if self._closed:
            return
        try:
            state = self.coordinator.status(last_sync_at=None)
            binding = self.settings.telegram_owner_binding()
            if binding != self._last_telegram_binding:
                self._telegram_notifications.reset()
                self._bank_auth_notifications.defer_telegram()
                self._last_telegram_binding = binding
            episode = state.get("bank_auth_episode")
            episode_id = episode if isinstance(episode, str) else None
            if episode_id != self._last_bank_auth_episode:
                self.telegram.cancel_bank_auth_notification()
                self._last_bank_auth_episode = episode_id
            desktop_due, telegram_due = self._bank_auth_notifications.due(
                episode_id,
                now=time.monotonic(),
                telegram_available=(
                    bool(episode_id)
                    and self.settings.telegram_notification_enabled(NotificationKind.BANK_AUTH)
                    and self.telegram.can_notify_bank_auth()
                ),
            )
            if desktop_due:
                self._notify(BANK_AUTH_MESSAGE, force=True)
            if telegram_due and episode_id is not None:
                if not self.telegram.queue_bank_auth_notification(episode_id):
                    self._bank_auth_notifications.defer_telegram()
            self._telegram_notifications.observe(
                state, authorized=self.access.status().pass_access_on,
            )
            telegram_outage = self._telegram_notifications.observe_channels(
                mcp_ready=self.telegram_status_provider.snapshot().mcp_ready,
                telegram_healthy=self.telegram.worker.snapshot().is_healthy(),
            )
            if telegram_outage:
                self._report_telegram_outage()
            self._telegram_notifications.dispatch_next(
                enabled=self.settings.telegram_notification_enabled,
                available=self.telegram.can_notify_bank_auth,
                enqueue=lambda kind: self.telegram.queue_notification(
                    kind, text=self._telegram_notifications.notice()
                    if kind is NotificationKind.SYNC_FAILED else None,
                ),
                sync_enqueue=lambda kind, sequence: self.telegram.queue_notification(
                    kind, text=self._telegram_notifications.notice(), notification_key=sequence,
                    sync_run_id=self._telegram_notifications.sync_run_id(),
                    balance_sync_id=self._telegram_notifications.balance_sync_id(),
                    new_sync_state=self._telegram_notifications.sync_state_changed(),
                    sync_outcome=self._telegram_notifications.sync_outcome(),
                ),
            )
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            pass
        except Exception:
            # Notification failures must not interrupt Desktop or synchronization.
            pass
        finally:
            if not self._closed:
                self.root.after(1500, self._poll_bank_auth_notifications)

    def _poll_mcp_request(self) -> None:
        if self._closed:
            return
        try:
            if self._sync_completed.is_set():
                self._sync_completed.clear()
                state = self.coordinator.status(last_sync_at=None)
                self._hide_sync_progress()
                if state.get("manual_authorization_required"):
                    is_invalid_credentials = (
                        self._sync_result is not None
                        and self._sync_result.get("last_error_code") == "invalid_credentials"
                    )
                    if not is_invalid_credentials and not state.get("bank_auth_episode"):
                        self._notify(
                            "Требуется ручной вход: запустите синхронизацию из трея. "
                            + self._completion_message(self._sync_result)
                        )
                elif should_notify_sync_result(self._sync_result):
                    self._notify(self._completion_message(self._sync_result))
            state = self.coordinator.status(last_sync_at=None)
            scheduler = getattr(self, "scheduler", None)
            if (
                bool(state.get("browser_close_blocked"))
                or (scheduler is not None and scheduler.browser_close_blocked)
            ) and self._try_clear_browser_close_barrier():
                state = self.coordinator.status(last_sync_at=None)
            request_id = state.get("request_id")
            if state.get("pending_mcp_request") and request_id != self._last_request_id:
                automatic_mode = self.settings.sync_mode() in {
                    SyncMode.HYBRID, SyncMode.ON_DEMAND,
                }
                access_status = (
                    self.access.status() if self.settings.access_control_enabled() else None
                )
                access_reason = getattr(access_status, "reason_code", None)
                access_allowed = access_status is None or (
                    access_status.pass_access_on and bool(access_status.grant_id)
                )
                automatic_allowed = (
                    automatic_mode
                    and self.settings.allow_mcp_refresh_requests()
                    and not self.settings.automatic_sync_paused()
                    and not state.get("manual_authorization_required")
                    and not state.get("browser_close_blocked")
                    and access_allowed
                )
                if not access_allowed and access_reason in {
                    "coordinator_busy", "state_unavailable",
                }:
                    # Preserve the queued request and retry it on the next UI poll.
                    return
                if automatic_allowed:
                    if self.coordinator.begin_manual_refresh(
                        approve_mcp_request=True,
                        expected_access_id=(
                            access_status.grant_id if access_status is not None else None
                        ),
                    ):
                        self._last_request_id = str(request_id)
                        mcp_policy = self._automatic_auth_policy()
                        self._launch_sync_thread(
                            authorization_policy=mcp_policy,
                            authorization_source=AuthorizationSource.MCP,
                        )
                else:
                    if state.get("browser_close_blocked"):
                        reason = "context_close_failed"
                    elif self.settings.automatic_sync_paused():
                        reason = "user_paused"
                    elif state.get("manual_authorization_required"):
                        reason = "auth_required"
                    elif not self.settings.allow_mcp_refresh_requests():
                        reason = "local_permission_disabled"
                    elif access_reason:
                        reason = access_reason
                    elif not access_allowed:
                        reason = "local_access_required"
                    else:
                        reason = "user_declined"
                    self.coordinator.decline_mcp_request(reason=reason)
                    self._last_request_id = str(request_id)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            # A transient coordinator failure must not mark a still-pending MCP
            # request as seen; retry it on the next poll.
            self._last_request_id = None
        finally:
            if not self._closed:
                self.root.after(1500, self._poll_mcp_request)

    def _show_activity(self) -> None:
        existing = self._activity_window
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            existing.focus_set()
            return
        window = Toplevel(self.root)
        self._activity_window = window
        window.title("Easy Finance — Журнал активности")
        window.geometry("1220x500")
        window.minsize(900, 360)
        columns = (
            "time", "source", "event", "action", "status", "reason", "duration",
            "request", "run",
        )
        table_frame = ttk.Frame(window)
        table_frame.pack(fill="both", expand=True, padx=12, pady=12)
        table = ttk.Treeview(
            table_frame, columns=columns, show="headings", height=16, selectmode="extended"
        )
        labels = (
            "Время", "Источник", "Событие", "Операция", "Результат", "Причина",
            "Длительность", "Request ID", "Run ID",
        )
        widths = (165, 105, 190, 160, 125, 190, 105, 170, 170)
        for column, label, width in zip(columns, labels, widths, strict=True):
            table.heading(column, text=label)
            table.column(column, width=width, minwidth=75, stretch=column in {"event", "reason"})
        table.tag_configure("success", foreground="#176b37")
        table.tag_configure("partial", foreground="#8a5a00")
        table.tag_configure("failed", foreground="#a61c1c")
        table.tag_configure("required", foreground="#8a3d8f")
        table.tag_configure("neutral", foreground="#333333")
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
        horizontal = ttk.Scrollbar(table_frame, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        table.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        filters = ttk.Frame(window, padding=(12, 0, 12, 12))
        filters.pack(fill="x")
        source = StringVar(value="Все источники")
        outcome = StringVar(value="Все результаты")
        limit = StringVar(value="100")
        source_values = {
            "Все источники": None, "Трей": "tray", "Планировщик": "scheduled",
            "Локальный CLI": "local_cli", "MCP": "mcp", "Система": "system",
            "Telegram": "telegram",
        }
        status_values = {
            "Все результаты": None, "Принято": "accepted", "Отклонено": "rejected",
            "Запущено": "started", "Успешно": "success", "Частично": "partial",
            "Ошибка": "failed", "Требуется действие": "required", "Пропуск": "skipped",
            "Завершено": "completed", "Повтор": "retrying", "Остановлен": "stopped",
        }
        ttk.Combobox(filters, textvariable=source, values=list(source_values),
                     state="readonly", width=18).pack(side="left", padx=(0, 8))
        ttk.Combobox(filters, textvariable=outcome, values=list(status_values),
                     state="readonly", width=20).pack(side="left", padx=(0, 8))
        ttk.Combobox(filters, textvariable=limit, values=("50", "100", "200", "500"),
                     state="readonly", width=6).pack(side="left", padx=(0, 8))
        actions = ttk.Frame(window, padding=(12, 0, 12, 12))
        actions.pack(fill="x")

        current_events: dict[str, dict[str, str | int | None]] = {}
        refresh_after_id: str | None = None

        def filtered_events(*, unbounded: bool = False) -> list[dict[str, str | int | None]]:
            return self.coordinator.activity_events(
                limit=None if unbounded else int(limit.get()),
                source=source_values[source.get()], status=status_values[outcome.get()],
            )

        def refresh() -> None:
            selected = table.selection()
            table.delete(*table.get_children())
            events = filtered_events()
            current_events.clear()
            for event in events:
                event_id = str(event.get("event_id") or "")
                if not event_id:
                    continue
                current_events[event_id] = event
                duration = event.get("duration_ms")
                duration_label = (
                    f"{duration / 1000:.2f} с" if isinstance(duration, int) else "—"
                )
                status_code = event.get("status")
                tag = (
                    status_code
                    if isinstance(status_code, str)
                    and status_code in {"success", "partial", "failed", "required"}
                    else "neutral"
                )
                table.insert("", "end", iid=event_id, tags=(tag,), values=(
                    _local_activity_timestamp(event.get("occurred_at")),
                    _activity_label(_ACTIVITY_SOURCE_LABELS, event.get("source")),
                    _activity_label(_ACTIVITY_EVENT_LABELS, event.get("event_type")),
                    _activity_label(_ACTIVITY_ACTION_LABELS, event.get("action")),
                    _activity_label(_ACTIVITY_STATUS_LABELS, event.get("status")),
                    _activity_label(_ACTIVITY_REASON_LABELS, event.get("reason")),
                    duration_label,
                    event.get("request_id") or "—",
                    event.get("run_id") or "—",
                ))
            retained = [event_id for event_id in selected if event_id in current_events]
            if retained:
                table.selection_set(retained)
                table.focus(retained[0])

        def copy_text(events: list[dict[str, str | int | None]]) -> None:
            content = _activity_export_text(events)
            try:
                window.clipboard_clear()
                window.clipboard_append(content)
                window.update_idletasks()
            except Exception:
                messagebox.showerror(
                    "Журнал активности", "Не удалось поместить журнал в буфер обмена.",
                    parent=window,
                )

        def copy_selection(_event: object = None) -> str:
            selected_events = _selected_activity_events(table.selection(), current_events)
            if selected_events:
                copy_text(selected_events)
            return "break"

        def select_all(_event: object = None) -> str:
            return _select_all_activity_rows(table)

        def export_events(*, filtered: bool) -> None:
            path = filedialog.asksaveasfilename(
                parent=window, title="Экспорт журнала активности",
                defaultextension=".txt", filetypes=(("Текстовые файлы", "*.txt"),),
            )
            if not path:
                return
            try:
                events = filtered_events(unbounded=True) if filtered else (
                    self.coordinator.activity_events(limit=None)
                )
                _write_activity_export(path, events)
            except (OSError, ValueError):
                messagebox.showerror(
                    "Журнал активности", "Не удалось сохранить выбранный экспорт.",
                    parent=window,
                )


        def show_details(_event: object = None) -> None:
            selection = table.selection()
            event = current_events.get(selection[0]) if selection else None
            if event is None:
                return
            duration = event.get("duration_ms")
            duration_text = f"{duration / 1000:.2f} с" if isinstance(duration, int) else "—"
            details = (
                f"Время: {_local_activity_timestamp(event.get('occurred_at'))}\n"
                f"Источник: {_activity_label(_ACTIVITY_SOURCE_LABELS, event.get('source'))}\n"
                f"Событие: {_activity_label(_ACTIVITY_EVENT_LABELS, event.get('event_type'))}\n"
                f"Операция: {event.get('action') or '—'}\n"
                f"Результат: {_activity_label(_ACTIVITY_STATUS_LABELS, event.get('status'))}\n"
                f"Причина: {_activity_label(_ACTIVITY_REASON_LABELS, event.get('reason'))}\n"
                f"Длительность: {duration_text}\n"
                f"Request ID: {event.get('request_id') or '—'}\n"
                f"Run ID: {event.get('run_id') or '—'}"
            )
            messagebox.showinfo("Подробности события", details, parent=window)

        table.bind("<Double-1>", show_details)
        table.bind("<Control-a>", select_all)
        table.bind("<Control-A>", select_all)
        table.bind("<Control-c>", copy_selection)
        table.bind("<Control-C>", copy_selection)
        ttk.Button(actions, text="Обновить", command=refresh).pack(side="left")
        ttk.Button(actions, text="Подробности", command=show_details).pack(side="left", padx=8)
        ttk.Button(
            actions, text="Копировать всё",
            command=lambda: copy_text(filtered_events(unbounded=True)),
        ).pack(side="left", padx=4)
        ttk.Button(
            actions, text="Экспорт всего журнала",
            command=lambda: export_events(filtered=False),
        ).pack(side="left", padx=4)
        ttk.Button(
            actions, text="Экспорт фильтра",
            command=lambda: export_events(filtered=True),
        ).pack(side="left", padx=4)
        refresh()

        def schedule_refresh() -> None:
            nonlocal refresh_after_id
            if window.winfo_exists():
                refresh_after_id = window.after(_ACTIVITY_REFRESH_INTERVAL_MS, auto_refresh)

        def auto_refresh() -> None:
            nonlocal refresh_after_id
            refresh_after_id = None
            if not window.winfo_exists():
                return
            refresh()
            schedule_refresh()

        def cancel_refresh() -> None:
            nonlocal refresh_after_id
            if refresh_after_id is not None:
                try:
                    window.after_cancel(refresh_after_id)
                except Exception:
                    pass
                refresh_after_id = None
            if self._activity_window is window:
                self._activity_window = None

        def close_window() -> None:
            cancel_refresh()
            window.destroy()

        def on_destroy(event: object) -> None:
            if getattr(event, "widget", None) is window:
                cancel_refresh()

        window.protocol("WM_DELETE_WINDOW", close_window)
        window.bind("<Destroy>", on_destroy, add="+")
        schedule_refresh()

    def _show_overview(self) -> None:
        existing = self._overview_window
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            existing.focus_set()
            self._refresh_overview()
            return
        window = Toplevel(self.root)
        self._overview_window = window
        window.title("Easy Finance — Состояние")
        window.geometry("840x620")
        window.minsize(740, 400)
        window.resizable(True, True)
        window.bind("<Destroy>", lambda event: setattr(self, "_overview_window", None)
                    if event.widget is window else None)
        window.bind("<Configure>", self._resize_overview_label)
        body = ttk.Frame(window)
        body.pack(fill="both", expand=True)
        canvas = Canvas(body, highlightthickness=0)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        self._overview_label = ttk.Label(canvas, justify="left", padding=16, wraplength=760)
        item = canvas.create_window(0, 0, anchor="nw", window=self._overview_label)
        self._overview_label.bind(
            "<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(item, width=event.width))
        self._overview_access_label = ttk.Label(window, justify="left", padding=(16, 0, 16, 12))
        self._overview_access_label.pack(fill="x")
        controls = ttk.Frame(window, padding=(12, 0, 12, 12))
        controls.pack(fill="x")
        ttk.Button(controls, text="Обновить", command=self._refresh_overview).pack(side="left")
        ttk.Button(controls, text="Итог месяца", command=self._show_monthly_financial_summary).pack(
            side="left", padx=8
        )
        self._overview_pause_button = ttk.Button(controls, command=self._toggle_scheduler_pause)
        self._overview_pause_button.pack(side="left", padx=8)
        self._mcp_check_button = ttk.Button(
            controls, text="Проверить подключение", command=self._check_mcp_connection,
        )
        self._mcp_check_button.pack(side="left", padx=8)
        ttk.Button(controls, text="Переподключить MCP", command=self._reconnect_mcp).pack(
            side="left", padx=8,
        )
        self._refresh_overview()

    def _show_monthly_financial_summary(self) -> None:
        """Calculate a read-only classified summary away from the Tk thread."""
        window = Toplevel(self.root)
        window.title("Easy Finance — Итог месяца")
        label = ttk.Label(window, text="Рассчитываю итог…", padding=16, justify="left")
        label.pack(fill="both", expand=True)
        results: Queue[str] = Queue(maxsize=1)
        zone = self.settings.telegram_preferences()[3]

        def calculate() -> None:
            try:
                today = datetime.now(ZoneInfo(zone)).date()
                query = FlowQuery(today.replace(day=1), today + timedelta(days=1), zone)
                batch = FinancialSQLiteReader(self.database).load_flows((query,))[0]
                results.put(format_financial_overview(analyze_flows(batch)))
            except Exception:
                results.put("Финансовый итог временно недоступен.")

        def display() -> None:
            if not window.winfo_exists():
                return
            try:
                label.configure(text=results.get_nowait())
            except Empty:
                window.after(100, display)

        threading.Thread(target=calculate, name="EasyFinanceMonthlySummary", daemon=True).start()
        window.after(100, display)

    def _resize_overview_label(self, event: object) -> None:
        if getattr(event, "widget", None) is not self._overview_window:
            return
        label = self._overview_label
        if label is not None and label.winfo_exists():
            width = getattr(event, "width", 700)
            label.configure(wraplength=max(420, int(width) - 48))

    def _refresh_overview(self) -> None:
        label = getattr(self, "_overview_label", None)
        if label is None or not label.winfo_exists():
            return
        state = self.coordinator.status(last_sync_at=None)
        connection = self.tunnel.check_health()
        try:
            repository = SQLiteRepository(self.database, read_only=True)
            accounts = repository.latest_dataset_sync("accounts")
            operations = repository.latest_dataset_sync("operations")
        except Exception:
            accounts = operations = None
        build = get_build_info()
        def receipt(item: dict[str, Any] | None, dataset: str) -> str:
            if item is None:
                return "нет записей"
            status = _activity_label(_SYNC_STATE_LABELS, item.get(f"{dataset}_status"))
            stamp = _local_activity_timestamp(item.get(f"{dataset}_received_at"))
            if stamp == "—":
                stamp = "время не записано"
            return f"{status} · {stamp}"

        next_sync = state.get("next_scheduled_sync_epoch")
        next_text = (
            time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(float(next_sync)))
            if isinstance(next_sync, (int, float)) and scheduled_time_available(
                state, mode=self.settings.sync_mode().value,
                paused=self.settings.automatic_sync_paused(),
            ) else "не назначен"
        )
        mcp_history = self.coordinator.activity_events(limit=100, source="mcp")
        last_mcp = next(
            (item for item in mcp_history if item.get("event_type") == "mcp_handler_completed"),
            None,
        )
        browser_diagnostic = safe_browser_diagnostic(state.get("last_sync_browser_diagnostic"))
        navigation_error = browser_diagnostic.get("navigation_error")
        browser_line = (
            f"Навигация Firefox: {navigation_error} "
            f"({browser_diagnostic.get('stage', 'этап неизвестен')})"
            if navigation_error else "Навигация Firefox: ошибок не записано"
        )
        last_source = _activity_label(_ACTIVITY_SOURCE_LABELS, state.get("last_sync_source"))
        last_outcome = _activity_label(
            _SYNC_STATE_LABELS, state.get("last_sync_outcome") or state.get("sync_state")
        )
        explanation = scheduler_explanation(state)
        notice = state.get("last_sync_notice")
        notice_text = sync_notice(notice) if isinstance(notice, dict) else ""
        summary = format_overview_summary(
            sync=f"Последний запуск: {last_source} / {last_outcome}" + (
                "\n" + notice_text if notice_text else ""
            ),
            browser=browser_line,
            scheduler=(
                "Планировщик: "
                + _activity_label(_SYNC_STATE_LABELS, state.get("scheduler_state"))
                + (f" · {explanation}" if explanation else "")
            ),
            next_sync=f"Следующий запуск: {next_text}",
            accounts=f"Счета: {receipt(accounts, 'accounts')}",
            operations=f"Операции: {receipt(operations, 'operations')}",
            tunnel="Локальный Tunnel: " + _activity_label(
                _TRANSPORT_LABELS, connection.status,
            ),
            local_mcp="Локальный MCP: " + ("готов" if connection.ready else "не готов"),
            external_mcp="Внешний доступ MCP: подтверждается вызовом из клиента.",
            guard=self._mcp_guard_message(),
            last_mcp="Последний MCP handler: " + (
                f"{_local_activity_timestamp(last_mcp.get('occurred_at'))}; "
                f"результат={last_mcp.get('status')} (не подтверждает доставку ответа)"
                if last_mcp else "нет записей"
            ),
            build=f"Build ID: {build.build_id}",
        )
        label.configure(text=summary)
        check_button = getattr(self, "_mcp_check_button", None)
        if check_button is not None and check_button.winfo_exists():
            check_button.configure(state="normal" if self.mcp_guard.blocked else "disabled")
        access_label = getattr(self, "_overview_access_label", None)
        if access_label is not None and access_label.winfo_exists():
            access_label.configure(text=self._access_summary())
        button = getattr(self, "_overview_pause_button", None)
        if button is not None and button.winfo_exists():
            button.configure(
                text="Возобновить синхронизацию" if self.settings.automatic_sync_paused()
                else "Приостановить синхронизацию"
            )

    def _toggle_scheduler_pause(self) -> None:
        paused = not self.settings.automatic_sync_paused()
        self.settings.set_automatic_sync_paused(paused)
        self.scheduler.set_paused(paused)
        self._scheduler_state_changed(
            SchedulerStatus("paused" if paused else "waiting")
        )
        self._refresh_overview()

    def _launch_sync_thread(
        self,
        *,
        authorization_policy: AuthorizationPolicy = (
            AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT
        ),
        authorization_source: AuthorizationSource = AuthorizationSource.TRAY,
    ) -> None:
        if self._sync_thread is not None and self._sync_thread.is_alive():
            self._notify("Синхронизация уже выполняется.")
            return
        background = uses_background_browser(authorization_policy, authorization_source)
        if not background:
            self._show_sync_progress()
        self._sync_result = None
        grant_id = self.access.status().grant_id or ""
        thread = threading.Thread(
            target=lambda: self._run_manual_sync(
                authorization_policy=authorization_policy,
                authorization_source=authorization_source,
                expected_grant_id=grant_id,
            ),
            name="easy-finance-sync", daemon=False
        )
        self._sync_thread = thread
        thread.start()
        if not background:
            self._notify(
                "Синхронизация запущена. Если банк запросит вход или проверку, "
                "выполните её в Firefox."
            )

    def _show_sync_progress(self) -> None:
        window = Toplevel(self.root)
        window.title("Синхронизация Easy Finance")
        window.resizable(False, False)
        window.geometry("420x125")
        window.protocol("WM_DELETE_WINDOW", window.withdraw)
        self._progress_window = window
        self._progress_label = ttk.Label(
            window, text="Подготовка синхронизации…", wraplength=380
        )
        self._progress_label.pack(padx=18, pady=(20, 10), anchor="w")
        self._progress_bar = ttk.Progressbar(window, mode="indeterminate", length=380)
        self._progress_bar.pack(padx=18, pady=(0, 16))
        self._progress_bar.start(12)

    def _hide_sync_progress(self) -> None:
        if self._progress_bar is not None:
            self._progress_bar.stop()
        if self._progress_window is not None:
            try:
                self._progress_window.destroy()
            except Exception:
                pass
        self._progress_window = None
        self._progress_label = None
        self._progress_bar = None

    def _show_sync_stage(self, message: str) -> None:
        text = localize_sync_stage(message)
        if self._progress_label is not None:
            self._progress_label.configure(text=text)
        if self.icon is not None:
            self.icon.title = f"Easy Finance — {text[:64]}"
        if message.startswith((
            "Authorization:", "Navigation diagnostic", "Browser capture failed"
        )):
            self._notify(text)

    @staticmethod
    def _completion_message(result: dict[str, object] | None) -> str:
        if not result:
            return "Синхронизация не завершилась. Запустите её повторно вручную."
        status = result.get("status")
        accounts = result.get("accounts", 0)
        operations = result.get("operations_received_this_sync", 0)
        error = _safe_error_message(result.get("last_error_code"))
        if status == "success":
            return f"Синхронизация завершена: счета — {accounts}, операций — {operations}."
        if (
            not accounts and not operations
            and not result.get("accounts_response_received")
            and not result.get("operations_response_received")
        ):
            suffix = f" Причина: {error}" if error else " Откройте «Диагностика» для деталей."
            return f"Данные не получены. Сохранённые данные доступны.{suffix}"
        if status == "partial":
            suffix = f" Причина: {error}" if error else " Откройте пункт «Диагностика» для деталей."
            return (
                f"Данные обновлены частично: счета — {accounts}, "
                f"операций — {operations}.{suffix}"
            )
        suffix = f" Причина: {error}" if error else " Подробности смотрите в пункте «Диагностика»."
        return f"Синхронизация завершилась с ошибкой.{suffix}"

    def _run_manual_sync(
        self,
        *,
        authorization_policy: AuthorizationPolicy = (
            AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT
        ),
        authorization_source: AuthorizationSource = AuthorizationSource.TRAY,
        expected_grant_id: str = "",
    ) -> None:
        result: dict[str, object] | None = None
        capture_ref: object | None = None
        failed = False
        monitor = SyncResourceMonitor()
        try:
            monitor.start()
            from easy_finance.services.tbank_capture import capture_with_browser
            from easy_finance.storage.sync import persist_capture

            repository = SQLiteRepository(self.database)
            saved: dict[str, object] = {}

            def save_capture(capture: Any) -> None:
                nonlocal capture_ref
                capture_ref = capture
                saved.update(persist_capture(repository, capture, component="desktop"))

            background = uses_background_browser(authorization_policy, authorization_source)
            active_run_id: str | None = None
            try:
                active_state = self.coordinator.status(last_sync_at=None)
                raw_run_id = active_state.get("current_run_id")
                if isinstance(raw_run_id, str) and raw_run_id:
                    active_run_id = raw_run_id
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                active_run_id = None
            mark_started = getattr(self.coordinator, "mark_credential_entry_started", None)
            mark_confirmed = getattr(self.coordinator, "mark_credential_entry_confirmed", None)
            summary = capture_with_browser(
                prompt=_desktop_sync_prompt,
                on_notice=None if background else lambda message: self._on_ui(
                    lambda: self._show_sync_stage(message)
                ),
                on_capture=save_capture,
                automated=True,
                authorization_policy=authorization_policy,
                authorization_source=authorization_source,
                on_credential_entry_start=(
                    (lambda: mark_started(run_id=active_run_id or ""))
                    if callable(mark_started)
                    else None
                ),
                on_credential_entry_confirmed=(
                    (lambda: mark_confirmed(run_id=active_run_id or ""))
                    if callable(mark_confirmed)
                    else None
                ),
            )
            result = {
                **saved,
                "browser_runtime": summary.get("browser_runtime"),
                "stop_reason": summary.get("stop_reason"),
                "capture_stopped": summary.get("capture_stopped", False),
                "authorization_diagnostics": summary.get("authorization_diagnostics", []),
            }
            if summary.get("stop_reason") == "invalid_credentials":
                result["last_error_code"] = "invalid_credentials"
            failed = not saved or saved.get("status") == "failed" or bool(
                summary.get("capture_stopped")
            )
        except Exception:
            failed = True
            result = {
                "status": "failed",
                "last_error_code": "local_capture_error",
                "last_error_message": (
                    "Локальная ошибка запуска сбора; чувствительные подробности скрыты."
                ),
                "sync_lifecycle": (
                    capture_ref.sync_lifecycle.as_dict()
                    if capture_ref is not None
                    and hasattr(capture_ref, "sync_lifecycle")
                    else {}
                ),
            }
        finally:
            if result is None:
                result = {}
            try:
                try:
                    metrics = monitor.stop()
                    self.coordinator.set_resource_metrics(
                        peak_ram_mb=metrics.peak_ram_mb,
                        average_cpu_percent=metrics.average_cpu_percent,
                        peak_process_count=metrics.peak_process_count,
                    )
                except Exception:
                    # Monitoring is diagnostic; it must never strand a run as active.
                    pass
                try:
                    self.coordinator.finish_manual_refresh(result, failed=failed)
                except CoordinatorBusy:
                    # The coordinator lock is expected to be short-lived. One bounded
                    # retry avoids leaving in_progress behind after ordinary contention.
                    try:
                        self.coordinator.finish_manual_refresh(result, failed=failed)
                    except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                        pass
                except (CoordinatorStateUnavailable, OSError):
                    pass
                classification = classify_sync_result(result, failed=failed)
                if classification.browser_close_failed:
                    self.scheduler.mark_browser_close_failed()
                elif failed and result and result.get("stop_reason") == "invalid_credentials":
                    handle_authentication_outcome(
                        AuthenticationOutcome.INVALID_CREDENTIALS,
                        access=self.access,
                        scheduler=self.scheduler,
                        expected_grant_id=expected_grant_id,
                        notify=lambda message: self._on_ui(
                            lambda: self._notify(message, force=True)
                        ),
                    )
                elif failed and _requires_manual_auth(result):
                    # Bank expiry leaves the independent local grant unchanged.
                    self.scheduler.require_auth()
                elif _confirmed_operations_sync(result):
                    # Bank authorization does not renew or recreate local consent.
                    if hasattr(self.scheduler, "record_confirmed_success"):
                        self.scheduler.record_confirmed_success()
                    else:
                        self.scheduler.clear_auth_required()
                        self.scheduler.clear_blocked()
            finally:
                self._sync_result = result
                self._sync_completed.set()

    def _show_connection(self) -> None:
        state = self.tunnel.check_health()
        self._notify(
            f"Туннель: {state.status}; healthz={'доступен' if state.health_ok else 'недоступен'}, "
            f"readyz={'готов' if state.ready else 'не готов'}."
        )

    def _show_last_sync(self) -> None:
        try:
            latest = SQLiteRepository(self.database, read_only=True).latest_sync()
        except Exception:
            self._notify("Локальная база финансовых данных недоступна.")
            return
        if latest is None:
            self._notify("Синхронизаций пока нет.")
            return
        self._notify(
            f"Последняя синхронизация: {latest['completed_at']} ({latest['status']}); "
            f"операции полные={bool(latest['operations_complete'])}."
        )

    def _show_diagnostics(self) -> None:
        build = get_build_info()
        runtime = self.coordinator.status(last_sync_at=None)
        lifecycle = runtime.get("last_sync_lifecycle", {})
        lifecycle_lines = [
            f"{name}: {value}"
            for name, value in lifecycle.items()
            if isinstance(name, str) and isinstance(value, str)
        ] if isinstance(lifecycle, dict) else []
        authorization_events = runtime.get("last_sync_authorization_diagnostics", [])
        authorization_lines = []
        if isinstance(authorization_events, list):
            for event in authorization_events[-12:]:
                if not isinstance(event, dict):
                    continue
                event_code = event.get("event")
                if not isinstance(event_code, str) or event_code not in _AUTH_DIAGNOSTIC_LABELS:
                    continue
                values = [
                    _AUTH_DIAGNOSTIC_LABELS[event_code],
                    *(
                        _AUTH_VALUE_LABELS[item]
                        for key in (
                            "state", "form", "policy", "source", "provider", "outcome", "reason"
                        )
                        if isinstance((item := event.get(key)), str) and item in _AUTH_VALUE_LABELS
                    ),
                ]
                duration = event.get("duration_ms")
                suffix = f" — {duration} мс" if isinstance(duration, int) else ""
                authorization_lines.append("; ".join(values) + suffix)
        performance = runtime.get("last_sync_performance_timings_ms", {})
        performance_lines = [
            f"{name}: {value:.3f} мс"
            for name, value in performance.items()
            if isinstance(name, str) and isinstance(value, (int, float))
        ] if isinstance(performance, dict) else []
        identity_lines = [
            f"Версия: {build.package_version}",
            f"Исходники: {build.source_version}",
            f"Сборка: {build.build_id}",
        ]
        try:
            repository = SQLiteRepository(self.database, read_only=True)
            latest = repository.latest_sync()
            accounts = repository.latest_dataset_sync("accounts")
            operations = repository.latest_dataset_sync("operations")
        except Exception:
            messagebox.showinfo(
                "Диагностика Easy Finance", "Локальная база диагностики недоступна.",
                parent=self.root,
            )
            return
        if latest is None:
            messagebox.showinfo(
                "Диагностика Easy Finance",
                "Сохранённых синхронизаций пока нет.\n"
                "Состояние координатора: "
                f"{runtime['sync_state']}.\n" + "\n".join(identity_lines)
                + ("\nАвторизация: " + " | ".join(authorization_lines)
                   if authorization_lines else "")
                + ("\nФазы цикла: " + ", ".join(lifecycle_lines) if lifecycle_lines else ""),
                parent=self.root,
            )
            return

        def counts(name: str) -> str:
            raw = latest.get(name, "{}")
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else {}
            except ValueError:
                parsed = {}
            if not isinstance(parsed, dict):
                return "нет данных"
            safe = [
                f"{key}: {value}"
                for key, value in sorted(parsed.items())
                if isinstance(key, str) and key.replace("_", "").isalnum()
                and isinstance(value, int) and not isinstance(value, bool) and value >= 0
            ]
            return ", ".join(safe) if safe else "нет отклонённых строк"

        error = _safe_error_message(latest.get("last_error_code"))
        code = latest.get("last_error_code")
        if not isinstance(code, str) or code not in _UI_ERROR_MESSAGES:
            code = None
        stage = latest.get("last_error_stage")
        allowed_stages = {
            "start_playwright", "launch_firefox_context", "install_network_guard",
            "open_sync_login", "open_bank_homepage", "automated_auth_and_navigation",
            "close_browser_context", "accounts", "operations", "authorization", "capture",
            "authorization_check", "credential_authentication", "accounts_navigation",
            "operations_navigation", "accounts_response_wait", "operations_response_wait",
            "authorization_form_detection", "manual_authorization",
        }
        if not isinstance(stage, str) or stage not in allowed_stages:
            stage = None
        lines = [
            *identity_lines,
            *( ["Авторизация: " + " | ".join(authorization_lines)]
               if authorization_lines else [] ),
            *( ["Фазы цикла: " + ", ".join(lifecycle_lines)] if lifecycle_lines else [] ),
            *( ["Этапы сохранения: " + ", ".join(performance_lines)]
               if performance_lines else [] ),
            f"Последняя попытка: {latest['completed_at']}",
            f"Результат: {latest['status']}",
            f"Счета: {latest['accounts_status']}; строк получено "
            f"{latest['account_rows_received']}, разобрано {latest['accounts_parsed']}",
            f"Операции: {latest['operations_status']}; строк получено "
            f"{latest['operation_rows_received']}, разобрано {latest['operations_parsed']}",
            "Последний ответ счетов: "
            f"{accounts.get('accounts_received_at') if accounts else 'нет'}",
            "Последний ответ операций: "
            f"{operations.get('operations_received_at') if operations else 'нет'}",
            f"Отклонения счетов: {counts('account_rejection_counts')}",
            f"Отклонения операций: {counts('operation_rejection_counts')}",
            f"Длительность: {latest.get('sync_duration_seconds', 0)} сек.",
        ]
        browser_diagnostic = safe_browser_diagnostic(runtime.get("last_sync_browser_diagnostic"))
        if navigation_error := browser_diagnostic.get("navigation_error"):
            lines.append(f"Навигация Firefox: {navigation_error}")
        if error:
            lines.append(f"Код ошибки: {code or 'неизвестен'}; этап: {stage or 'неизвестен'}")
            lines.append(f"Причина: {error}")
        messagebox.showinfo("Диагностика Easy Finance", "\n".join(lines), parent=self.root)

    def _open_panel(self) -> None:
        state = self.tunnel.check_health()
        if not (state.health_ok and state.ready):
            self._notify("Локальная панель туннеля недоступна, пока readyz не готов.")
            return
        self.tunnel.open_local_panel(webbrowser.open)

    def _show_settings(self) -> None:
        existing = self._settings_window
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            existing.focus_set()
            return
        window = Toplevel(self.root)
        self._settings_window = window
        def settings_destroyed(event: Any) -> None:
            if event.widget is window:
                self._settings_window = None
                self._telegram_status_label = None
                self._telegram_delivery_label = None
                self._telegram_pairing_label = None
                self._mcp_settings_status = None

        window.bind("<Destroy>", settings_destroyed)
        window.title("Easy Finance — Настройки")
        window.resizable(False, False)
        header = ttk.Frame(window, padding=(18, 14))
        header.pack(fill="x")
        ttk.Label(header, text="Easy Finance", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(header, text="Управление синхронизацией и подключением").pack(anchor="w")
        notebook = ttk.Notebook(window)
        notebook.pack(padx=16, pady=(0, 8), fill="both", expand=True)
        sync_tab = ttk.Frame(notebook, padding=12)
        access_tab = ttk.Frame(notebook, padding=12)
        connection_tab = ttk.Frame(notebook, padding=12)
        advanced_tab = ttk.Frame(notebook, padding=12)
        telegram_tab = ttk.Frame(notebook, padding=12)
        notebook.add(sync_tab, text="Синхронизация")
        notebook.add(access_tab, text="Доступ")
        notebook.add(connection_tab, text="Подключение")
        notebook.add(advanced_tab, text="Дополнительно")
        notebook.add(telegram_tab, text="Telegram")
        telegram_canvas = Canvas(telegram_tab, width=520, height=440, highlightthickness=0)
        telegram_scroll = ttk.Scrollbar(
            telegram_tab, orient="vertical", command=telegram_canvas.yview
        )
        telegram_canvas.configure(yscrollcommand=telegram_scroll.set)
        telegram_scroll.pack(side="right", fill="y")
        telegram_canvas.pack(side="left", fill="both", expand=True)
        telegram_content = ttk.Frame(telegram_canvas)
        telegram_canvas.create_window((0, 0), window=telegram_content, anchor="nw")
        telegram_content.bind(
            "<Configure>",
            lambda _event: telegram_canvas.configure(scrollregion=telegram_canvas.bbox("all")),
        )
        telegram_tab = telegram_content

        telegram_enabled = BooleanVar(value=self.settings.telegram_enabled())
        telegram_secret = StringVar()
        try:
            telegram_token_saved = self.credentials.has(CredentialPurpose.TELEGRAM_BOT_TOKEN)
            telegram_token_state = "сохранён" if telegram_token_saved else "не задан"
        except Exception:
            telegram_token_state = "Credential Manager недоступен"
        ttk.Checkbutton(
            telegram_tab,
            text="Включить Telegram Interface (запускается вместе с Easy Finance)",
            variable=telegram_enabled,
            command=lambda: toggle_telegram(),
        ).pack(anchor="w", padx=8, pady=(0, 8))
        self._telegram_status_label = ttk.Label(telegram_tab, text="Статус: проверяется")
        self._telegram_status_label.pack(anchor="w", padx=8, pady=4)
        ttk.Label(telegram_tab, text="Уведомления владельцу").pack(anchor="w", padx=8, pady=(8, 2))
        notification_labels = {
            NotificationKind.BANK_AUTH: "Повторный вход в Т-Банк",
            NotificationKind.SYNC_SUCCESS: "Успешная синхронизация",
            NotificationKind.BALANCE: "Уведомлять о балансе",
            NotificationKind.SYNC_FAILED: "Частичная синхронизация или ошибка",
            NotificationKind.ACCESS_CLOSED: "Закрытие локального допуска",
            NotificationKind.PURCHASE: "Покупки и списания",
            NotificationKind.INCOMING: "Поступления",
            NotificationKind.TRANSFER: "Переводы и накопления",
            NotificationKind.REFUND: "Возвраты",
            NotificationKind.TECHNICAL: "Технические операции",
            NotificationKind.MCP: "Проблемы MCP",
            NotificationKind.TELEGRAM: "Проблемы Telegram",
        }
        for kind, label in notification_labels.items():
            enabled = BooleanVar(value=self.settings.telegram_notification_enabled(kind))

            def save_notification(
                selected: NotificationKind = kind, variable: BooleanVar = enabled,
            ) -> None:
                try:
                    self.settings.set_telegram_notification_enabled(selected, variable.get())
                except OSError:
                    variable.set(self.settings.telegram_notification_enabled(selected))
                    messagebox.showerror(
                        "Telegram", "Не удалось сохранить настройку.", parent=window,
                    )

            ttk.Checkbutton(
                telegram_tab, text=label, variable=enabled, command=save_notification,
            ).pack(anchor="w", padx=8)
        threshold, quiet_start, quiet_end, timezone = self.settings.telegram_preferences()
        preference_vars = [StringVar(value=v) for v in
                           (threshold, quiet_start, quiet_end, timezone)]
        for label, variable in zip(
            ("Порог суммы в валюте операции", "Тихие часы с (ЧЧ:ММ)",
             "Тихие часы до (ЧЧ:ММ)", "Часовой пояс IANA"), preference_vars, strict=True,
        ):
            row = ttk.Frame(telegram_tab)
            row.pack(anchor="w", padx=8, pady=2)
            ttk.Label(row, text=label, width=30).pack(side="left")
            ttk.Entry(row, textvariable=variable, width=20).pack(side="left")

        def save_telegram_preferences() -> None:
            try:
                self.settings.set_telegram_preferences(*(v.get().strip() for v in preference_vars))
            except (OSError, ValueError):
                messagebox.showerror(
                    "Telegram", "Проверьте порог, часы и часовой пояс.", parent=window
                )

        ttk.Button(telegram_tab, text="Сохранить параметры",
                   command=save_telegram_preferences).pack(anchor="w", padx=8)
        ttk.Button(telegram_tab, text="Тестовое уведомление",
                   command=lambda: self.telegram.scan_financial_notifications(test=True)
                   or messagebox.showinfo("Telegram", "Telegram не готов или доставка занята.",
                                          parent=window)).pack(anchor="w", padx=8)
        self._telegram_delivery_label = ttk.Label(
            telegram_tab, text="Последняя доставка: нет данных"
        )
        self._telegram_delivery_label.pack(anchor="w", padx=8)
        ttk.Label(telegram_tab, text=f"Bot API Token: {telegram_token_state}").pack(
            anchor="w", padx=8, pady=(8, 2)
        )
        ttk.Entry(telegram_tab, textvariable=telegram_secret, show="*", width=48).pack(
            anchor="w", padx=8, pady=4
        )
        telegram_token_buttons = ttk.Frame(telegram_tab)
        telegram_token_buttons.pack(anchor="w", padx=8, pady=4)
        ttk.Button(
            telegram_token_buttons, text="Сохранить / заменить токен",
            command=lambda: save_telegram_token(),
        ).pack(side="left")
        ttk.Button(
            telegram_token_buttons, text="Удалить токен",
            command=lambda: delete_telegram_token(),
        ).pack(side="left", padx=6)
        ttk.Button(
            telegram_token_buttons, text="Перезапустить Telegram",
            command=lambda: restart_telegram(),
        ).pack(side="left", padx=6)
        self._telegram_pairing_label = ttk.Label(
            telegram_tab, text="Состояние привязки: владелец не привязан.", wraplength=500
        )
        self._telegram_pairing_label.pack(anchor="w", padx=8, pady=(12, 4))
        telegram_pairing_buttons = ttk.Frame(telegram_tab)
        telegram_pairing_buttons.pack(anchor="w", padx=8, pady=4)
        ttk.Button(
            telegram_pairing_buttons, text="Создать код привязки",
            command=lambda: issue_telegram_pairing(),
        ).pack(side="left")
        ttk.Button(
            telegram_pairing_buttons, text="Подтвердить привязку",
            command=lambda: confirm_telegram_pairing(),
        ).pack(side="left", padx=6)
        ttk.Button(
            telegram_pairing_buttons, text="Отменить запрос",
            command=lambda: cancel_telegram_pairing(),
        ).pack(side="left", padx=6)
        ttk.Button(
            telegram_pairing_buttons, text="Отвязать владельца",
            command=lambda: unbind_telegram_owner(),
        ).pack(side="left", padx=6)

        def rebind_priority_account(key: str, name: str) -> None:
            if not messagebox.askyesno(
                "Привязка счёта", f"Выбрать заново счёт {name} по точному совпадению?",
                parent=window,
            ):
                return
            try:
                bound = self.telegram.rebind_priority_account(key)
            except (OSError, sqlite3.Error):
                bound = False
            if bound:
                messagebox.showinfo("Telegram", f"Привязка {name} сохранена.", parent=window)
            else:
                messagebox.showwarning(
                    "Telegram", "Единственное точное совпадение не найдено.", parent=window,
                )

        priority_buttons = ttk.Frame(telegram_tab)
        priority_buttons.pack(anchor="w", padx=8, pady=4)
        for target in PRIORITY_ACCOUNTS:
            key, name = target.key, target.name
            ttk.Button(
                priority_buttons, text=f"Выбрать заново · {name}",
                command=partial(rebind_priority_account, key, name),
            ).pack(side="left", padx=3)

        def toggle_telegram() -> None:
            enabled = bool(telegram_enabled.get())

            def completed(success: bool, result: object | None) -> None:
                if not success:
                    telegram_enabled.set(self.settings.telegram_enabled())
                    messagebox.showerror(
                        "Telegram", "Не удалось изменить настройку Telegram.", parent=window
                    )
                elif enabled and result is not True:
                    messagebox.showwarning(
                        "Telegram", "Telegram не запущен. Проверьте токен и состояние компонента.",
                        parent=window,
                    )

            if not self._run_telegram_control_action(
                lambda: self.telegram.set_enabled(enabled), completed,
            ):
                telegram_enabled.set(self.settings.telegram_enabled())
                messagebox.showwarning(
                    "Telegram", "Дождитесь завершения текущего действия Telegram.",
                    parent=window,
                )

        def save_telegram_token() -> None:
            token = telegram_secret.get()
            if not token:
                messagebox.showinfo("Telegram", "Введите Bot API Token.", parent=window)
                return
            telegram_secret.set("")

            def completed(success: bool, result: object | None) -> None:
                if success and result is True:
                    messagebox.showinfo(
                        "Telegram", "Токен сохранён в Windows Credential Manager.", parent=window
                    )
                else:
                    messagebox.showerror(
                        "Telegram", "Не удалось сохранить токен или безопасно остановить polling.",
                        parent=window,
                    )

            if not self._run_telegram_control_action(
                lambda: self.telegram.replace_token(token), completed,
            ):
                messagebox.showwarning(
                    "Telegram", "Дождитесь завершения текущего действия Telegram.",
                    parent=window,
                )

        def delete_telegram_token() -> None:
            if not messagebox.askyesno(
                "Удалить Telegram Token",
                "Удалить Bot API Token из Windows Credential Manager?",
                parent=window,
            ):
                return
            def completed(success: bool, result: object | None) -> None:
                if not success or result is not True:
                    messagebox.showerror(
                        "Telegram", "Не удалось удалить токен или безопасно остановить polling.",
                        parent=window,
                    )

            if not self._run_telegram_control_action(self.telegram.delete_token, completed):
                messagebox.showwarning(
                    "Telegram", "Дождитесь завершения текущего действия Telegram.",
                    parent=window,
                )

        def restart_telegram() -> None:
            def completed(success: bool, result: object | None) -> None:
                if not success or result is not True:
                    messagebox.showwarning(
                        "Telegram", "Перезапуск невозможен: предыдущий worker ещё не завершён.",
                        parent=window,
                    )

            if not self._run_telegram_control_action(self.telegram.restart, completed):
                messagebox.showwarning(
                    "Telegram", "Дождитесь завершения текущего действия Telegram.",
                    parent=window,
                )

        def issue_telegram_pairing() -> None:
            code = self.telegram.issue_pairing()
            if code is None:
                messagebox.showinfo(
                    "Telegram", "Код сейчас нельзя выдать. Проверьте привязку и повторите позже.",
                    parent=window,
                )
                return
            messagebox.showinfo(
                "Код привязки Telegram",
                f"Отправьте боту команду /bind {code}. Код покажется один раз, срок — 5 минут.",
                parent=window,
            )
            self._refresh_telegram_status()

        def confirm_telegram_pairing() -> None:
            try:
                confirmed = self.telegram.confirm_pairing()
            except Exception:
                messagebox.showerror(
                    "Telegram", "Не удалось атомарно сохранить привязку владельца.", parent=window
                )
                return
            if not confirmed:
                messagebox.showinfo(
                    "Telegram", "Нет ожидающего запроса привязки.", parent=window
                )
            self._refresh_telegram_status()

        def cancel_telegram_pairing() -> None:
            self.telegram.cancel_pairing()
            self._telegram_pending_prompt_user = None
            self._refresh_telegram_status()

        def unbind_telegram_owner() -> None:
            if not messagebox.askyesno(
                "Отвязать Telegram",
                "Отозвать привязку владельца? Новый доступ потребует локального подтверждения.",
                parent=window,
            ):
                return
            try:
                self.telegram.unbind_owner()
            except Exception:
                messagebox.showerror(
                    "Telegram", "Не удалось сохранить отвязку владельца.", parent=window
                )
            self._refresh_telegram_status()
        allow_requests = BooleanVar(value=self.settings.allow_mcp_refresh_requests())
        suspend_mcp = BooleanVar(value=self.settings.suspend_mcp_on_region_rejection())
        ttl_seconds = StringVar(value=str(self.settings.ttl_seconds()))
        mode_labels = {
            SyncMode.SCHEDULED: "По расписанию",
            SyncMode.HYBRID: "По расписанию и запросу MCP",
            SyncMode.ON_DEMAND: "По запросу MCP",
            SyncMode.MANUAL: "Только вручную",
        }
        label_modes = {label: mode for mode, label in mode_labels.items()}
        sync_mode = StringVar(value=mode_labels[self.settings.sync_mode()])
        interval = StringVar(value=str(self.settings.sync_interval_seconds()))
        paused = BooleanVar(value=self.settings.automatic_sync_paused())
        notifications = BooleanVar(value=self.settings.notifications_enabled())
        access_notifications = BooleanVar(
            value=self.settings.access_expiry_notifications_enabled()
        )
        access_duration_labels = {
            "1_hour": "1 час", "6_hours": "6 часов", "12_hours": "12 часов",
            "24_hours": "24 часа (по умолчанию)", "72_hours": "72 часа",
            "7_days": "7 дней", "custom": "Пользовательский период",
            "indefinite": "Бессрочно до завершения приложения",
        }
        access_label_to_key = {label: key for key, label in access_duration_labels.items()}
        access_duration = StringVar(
            value=access_duration_labels[self.settings.access_duration()]
        )
        custom_access_hours = StringVar(value=str(self.settings.custom_access_hours()))
        access_control = BooleanVar(value=self.settings.access_control_enabled())
        autostart = BooleanVar(value=is_autostart_enabled())
        ttk.Checkbutton(
            sync_tab,
            text="Разрешить MCP запрашивать обновление (нужно подтверждение в трее)",
            variable=allow_requests,
        ).pack(padx=14, pady=10, anchor="w")
        ttk.Label(sync_tab, text="Режим синхронизации").pack(padx=14, anchor="w")
        ttk.Combobox(
            sync_tab, textvariable=sync_mode,
            values=list(label_modes), state="readonly", width=32,
        ).pack(padx=14, pady=4, anchor="w")
        ttk.Label(
            sync_tab,
            text=f"Интервал, секунд (60–86400; по умолчанию {DEFAULT_SYNC_INTERVAL_SECONDS})",
        ).pack(padx=14, anchor="w")
        ttk.Entry(sync_tab, textvariable=interval, width=12).pack(padx=14, pady=4, anchor="w")
        ttk.Checkbutton(sync_tab, text="Приостановить автоматическую синхронизацию",
                        variable=paused).pack(padx=14, pady=4, anchor="w")
        ttk.Checkbutton(sync_tab, text="Уведомлять о результатах синхронизации",
                        variable=notifications).pack(padx=14, pady=4, anchor="w")
        ttk.Checkbutton(
            sync_tab,
            text="Запускать Easy Finance при входе в Windows (для этой учётной записи)",
            variable=autostart,
        ).pack(padx=14, pady=4, anchor="w")
        def update_access_controls() -> None:
            def set_state(widget: Any) -> None:
                if isinstance(widget, (ttk.Button, ttk.Entry, ttk.Combobox, ttk.Checkbutton)):
                    widget.state(["!disabled"] if access_control.get() else ["disabled"])
                for child in widget.winfo_children():
                    set_state(child)

            set_state(access_options)

        def toggle_access_control() -> None:
            try:
                self.coordinator.set_access_control_enabled(access_control.get())
            except (OSError, CoordinatorBusy, CoordinatorStateUnavailable):
                access_control.set(self.settings.access_control_enabled())
                messagebox.showerror(
                    "Локальный доступ", "Не удалось сохранить режим.", parent=window
                )
            update_access_controls()
            if self._settings_access_label is not None:
                self._settings_access_label.configure(text=self._access_summary())

        ttk.Checkbutton(
            access_tab, text="Включить управление доступом", variable=access_control,
            command=toggle_access_control,
        ).pack(padx=14, pady=4, anchor="w")
        self._settings_access_label = ttk.Label(
            access_tab, text=self._access_summary(), wraplength=460
        )
        self._settings_access_label.pack(padx=14, pady=4, anchor="w")
        access_options = ttk.Frame(access_tab)
        access_options.pack(fill="x")
        ttk.Label(access_options, text="Срок нового допуска").pack(padx=14, anchor="w")
        ttk.Combobox(
            access_options, textvariable=access_duration,
            values=list(access_label_to_key), state="readonly", width=38,
        ).pack(padx=14, pady=4, anchor="w")
        ttk.Label(access_options, text="Пользовательский срок, часов (1–168)").pack(
            padx=14, anchor="w"
        )
        ttk.Entry(access_options, textvariable=custom_access_hours, width=8).pack(
            padx=14, pady=4, anchor="w"
        )
        ttk.Checkbutton(
            access_options, text="Уведомлять за 60 минут и при истечении допуска",
            variable=access_notifications,
        ).pack(padx=14, pady=4, anchor="w")
        access_buttons = ttk.Frame(access_options)
        access_buttons.pack(padx=14, pady=4, anchor="w")
        ttk.Button(access_buttons, text="Разрешить доступ",
                   command=lambda: grant_selected_access()).pack(side="left")
        ttk.Button(access_buttons, text="Продлить доступ",
                   command=lambda: grant_selected_access()).pack(side="left", padx=6)
        ttk.Button(access_buttons, text="Изменить срок",
                   command=lambda: save_access_preferences(show_notice=True)).pack(
                       side="left", padx=6
                   )
        ttk.Button(access_buttons, text="Отозвать допуск",
                   command=self._revoke_access).pack(side="left", padx=6)
        ttk.Label(
            access_options,
            text="Смена выбранного срока влияет только на следующие явные действия и не "
                 "продлевает активный допуск. Бессрочный режим действует лишь до выхода "
                 "из приложения и требует отдельного подтверждения. Он не заменяет "
                 "банковский вход, OTP, CAPTCHA, PIN или другие проверки.",
            wraplength=420,
        ).pack(padx=14, pady=8, anchor="w")
        update_access_controls()
        ttk.Label(sync_tab, text="Срок актуальности данных, секунд (30–86400)").pack(
            padx=14, anchor="w"
        )
        ttk.Entry(sync_tab, textvariable=ttl_seconds, width=12).pack(padx=14, pady=5, anchor="w")
        secret = StringVar()
        ttk.Label(connection_tab, text="Новый Tunnel API Key (необязательно)").pack(
            padx=14, anchor="w"
        )
        ttk.Entry(connection_tab, textvariable=secret, show="*", width=48).pack(padx=14, pady=5)
        ttk.Checkbutton(
            connection_tab, text="Приостанавливать MCP при региональном отказе",
            variable=suspend_mcp,
        ).pack(padx=14, pady=5, anchor="w")
        self._mcp_settings_status = ttk.Label(
            connection_tab, text=self._mcp_guard_message(), wraplength=420,
        )
        self._mcp_settings_status.pack(padx=14, pady=5, anchor="w")
        ttk.Button(
            connection_tab, text="Проверить подключение", command=self._check_mcp_connection,
        ).pack(padx=14, pady=5, anchor="w")
        local_test_secret = StringVar()
        local_test_saved = self.credentials.has(CredentialPurpose.LOCAL_TEST)
        ttk.Label(
            advanced_tab,
            text=(
                "Локальные тестовые credentials: "
                f"{'сохранены' if local_test_saved else 'не заданы'}"
            ),
        ).pack(padx=14, anchor="w")
        ttk.Entry(
            advanced_tab, textvariable=local_test_secret, show="*", width=48
        ).pack(padx=14, pady=4)
        ttk.Button(
            advanced_tab, text="Удалить локальные тестовые credentials",
            command=lambda: self._delete_credential(CredentialPurpose.LOCAL_TEST, window),
        ).pack(padx=14, pady=2, anchor="w")
        external_secret = StringVar()
        external_saved = self.credentials.has(CredentialPurpose.AUTHORIZED_EXTERNAL)
        ttk.Label(
            advanced_tab,
            text=(
                "Credential для разрешённого внешнего механизма (не банковский PIN): "
                f"{'сохранён' if external_saved else 'не задан'}"
            ),
        ).pack(padx=14, anchor="w")
        ttk.Entry(
            advanced_tab, textvariable=external_secret, show="*", width=48
        ).pack(padx=14, pady=4)
        ttk.Button(
            advanced_tab, text="Удалить внешний credential",
            command=lambda: self._delete_credential(CredentialPurpose.AUTHORIZED_EXTERNAL, window),
        ).pack(padx=14, pady=2, anchor="w")

        def selected_access_settings() -> tuple[str, int, int | None, bool]:
            key = access_label_to_key[access_duration.get()]
            hours = self.settings.custom_access_hours()
            if key == "custom":
                hours = int(custom_access_hours.get())
                if not 1 <= hours <= 168:
                    raise ValueError("custom access duration must be between 1 and 168 hours")
            fixed_seconds = {
                "1_hour": 3600, "6_hours": 21600, "12_hours": 43200,
                "24_hours": 86400, "72_hours": 259200, "7_days": 604800,
            }
            seconds = fixed_seconds.get(key, hours * 3600 if key == "custom" else 86400)
            return key, hours, None if key == "indefinite" else seconds, key == "indefinite"

        def save_access_preferences(*, show_notice: bool = False) -> bool:
            try:
                key, hours, _seconds, _indefinite = selected_access_settings()
                self.settings.set_access_duration(key, custom_hours=hours)
                self.settings.set_access_expiry_notifications_enabled(access_notifications.get())
            except (KeyError, OSError, ValueError):
                messagebox.showerror(
                    "Локальный допуск", "Проверьте выбранный срок и доступность файла настроек.",
                    parent=window,
                )
                return False
            if show_notice:
                messagebox.showinfo(
                    "Локальный допуск",
                    "Срок сохранён для следующего явного разрешения. Текущий допуск не изменён.",
                    parent=window,
                )
            return True

        def grant_selected_access() -> None:
            try:
                _key, _hours, seconds, indefinite = selected_access_settings()
            except (KeyError, ValueError):
                messagebox.showerror(
                    "Локальный допуск", "Проверьте выбранный срок (1–168 часов).",
                    parent=window,
                )
                return
            if not save_access_preferences():
                return
            if indefinite:
                self._grant_access(window, indefinite=True)
            elif seconds is not None:
                self._grant_access(window, duration_seconds=seconds)

        def save() -> None:
            replacement = secret.get()
            was_region_blocked = self.mcp_guard.blocked
            try:
                duration_key, custom_hours, _duration_seconds, _indefinite = (
                    selected_access_settings()
                )
                mode = label_modes[sync_mode.get()]
                seconds = int(interval.get())
                ttl = int(ttl_seconds.get())
                self.settings.update(
                    allow_mcp_refresh_requests=allow_requests.get(), ttl_seconds=ttl,
                    sync_mode=mode, sync_interval_seconds=seconds,
                    automatic_sync_paused=paused.get(),
                    notifications_enabled=notifications.get(),
                    access_duration=duration_key,
                    custom_access_hours=custom_hours,
                    access_expiry_notifications_enabled=access_notifications.get(),
                    suspend_mcp_on_region_rejection=suspend_mcp.get(),
                )
            except (KeyError, ValueError):
                messagebox.showerror(
                    "Настройки", "Проверьте режим, интервал 60–86400 и TTL 30–86400.",
                    parent=window,
                )
                return
            try:
                configure_autostart(autostart.get())
                self.scheduler.configure(mode, seconds)
                self.scheduler.set_paused(paused.get())
                scheduler_label = "paused" if paused.get() else "waiting"
                self._scheduler_state_changed(SchedulerStatus(scheduler_label))
                if replacement:
                    self.credentials.set(replacement)
                if local_test_secret.get():
                    self.credentials.set_for(
                        CredentialPurpose.LOCAL_TEST, local_test_secret.get()
                    )
                if external_secret.get():
                    self.credentials.set_for(
                        CredentialPurpose.AUTHORIZED_EXTERNAL, external_secret.get()
                    )
                self.coordinator.ttl_seconds = self.settings.ttl_seconds()
            except (OSError, ValueError, RuntimeError):
                messagebox.showerror(
                    "Настройки", "Не удалось сохранить настройки или ключ.", parent=window
                )
                return
            if was_region_blocked and not suspend_mcp.get():
                threading.Thread(target=self.mcp_guard.resume_when_disabled, daemon=True).start()
            if replacement:
                externally_started = self.tunnel.process is None
                self.mcp_guard.restart()
                if externally_started:
                    self._notify(
                        "Ключ заменён в Диспетчере учётных данных. Перезапустите внешний "
                        "процесс туннеля, чтобы он использовал новый ключ."
                    )
            secret.set("")
            local_test_secret.set("")
            external_secret.set("")
            window.destroy()

        def delete_key() -> None:
            if messagebox.askyesno(
                "Удалить ключ", "Удалить Tunnel API Key из Диспетчера учётных данных?",
                parent=window
            ):
                externally_started = (
                    self.tunnel.process is None and self.tunnel.check_health().ready
                )
                self.credentials.delete()
                secret.set("")
                self.mcp_guard.stop()
                window.destroy()
                if externally_started:
                    self._notify(
                        "Ключ удалён. Остановите внешний процесс туннеля, чтобы очистить "
                        "его окружение в памяти."
                    )

        ttk.Button(connection_tab, text="Удалить ключ", command=delete_key).pack(
            padx=14, pady=8, anchor="w"
        )
        buttons = ttk.Frame(window)
        buttons.pack(padx=16, pady=(4, 14), fill="x")
        ttk.Button(buttons, text="Отмена", command=window.destroy).pack(side="right")
        ttk.Button(buttons, text="Сохранить", command=save).pack(side="right", padx=8)
        self._update_telegram_settings_labels()

    def _grant_access(
        self, parent: Toplevel, *, duration_seconds: int | None = None,
        indefinite: bool = False,
    ) -> None:
        if indefinite:
            confirmed = messagebox.askyesno(
                "Бессрочный локальный допуск",
                "Разрешить Easy Finance запрашивать синхронизацию до завершения этого "
                "процесса приложения? Допуск не переживёт перезапуск, но будет действовать "
                "до выхода и не отменяет банковский вход, OTP, CAPTCHA, PIN или другие "
                "проверки. Подтвердите отдельно, что принимаете эти последствия.",
                parent=parent,
            )
            if not confirmed:
                return
            if not messagebox.askyesno(
                "Подтверждение бессрочного допуска",
                "Включить бессрочный локальный допуск до завершения приложения?",
                parent=parent,
            ):
                return
        else:
            seconds = duration_seconds or self.settings.access_duration_seconds()
            if seconds is None:
                return
            duration_text = _format_access_remaining(seconds)
            if not messagebox.askyesno(
                "Локальный допуск",
                f"Разрешить Easy Finance запрашивать синхронизацию на {duration_text}? "
                "Текущий срок начнётся заново только после этого подтверждения. "
                "Это не заменяет банковскую авторизацию.",
                parent=parent,
            ):
                return
        self.scheduler.clear_auth_required()
        self.access.grant(
            duration_seconds=duration_seconds or self.settings.access_duration_seconds()
            or 24 * 60 * 60,
            indefinite=indefinite,
        )
        self._access_warning_sent_for = None
        self._access_expiry_sent_for = None
        self.scheduler.wake()
        self._access_tick()
        self._notify(
            "Локальный допуск действует до завершения приложения."
            if indefinite else "Локальный допуск выдан с подтверждения пользователя."
        )

    def _revoke_access(self) -> None:
        self.access.revoke(AccessState.REVOKED)
        self.scheduler.wake()
        self._access_tick()

    def _delete_credential(self, purpose: CredentialPurpose, parent: Toplevel) -> None:
        if not messagebox.askyesno(
            "Удаление credentials", "Удалить выбранную запись из Windows Credential Manager?",
            parent=parent,
        ):
            return
        try:
            self.credentials.delete_for(purpose)
        except RuntimeError:
            messagebox.showerror("Настройки", "Не удалось удалить запись.", parent=parent)

    def _notify(self, message: str, *, force: bool = False) -> None:
        self._try_notify(message, force=force)

    def _try_notify(self, message: str, *, force: bool = False) -> bool:
        if not force and not self.settings.notifications_enabled():
            return False
        if self.icon is not None:
            try:
                self.icon.notify(message, "Easy Finance")
                return True
            except Exception:
                self.icon.title = message[:80]
        return False

    def close(self, *, reason: str = "user_requested") -> None:
        if self._closed:
            return
        state = self.coordinator.status(last_sync_at=None)
        if bool(state.get("in_progress")):
            if not self._close_when_idle:
                self._close_when_idle = messagebox.askyesno(
                    "Синхронизация выполняется",
                    "Идёт работа с браузерной сессией банка. Дождаться завершения?",
                    parent=self.root,
                )
            if self._close_when_idle:
                self.root.after(500, lambda: self._finish_close_when_idle(reason))
            return
        self._finish_close(reason)

    def _finish_close_when_idle(self, reason: str) -> None:
        state = self.coordinator.status(last_sync_at=None)
        if bool(state.get("in_progress")):
            self.root.after(500, lambda: self._finish_close_when_idle(reason))
            return
        self._finish_close(reason)

    def _finish_close(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        self.mcp_guard.closing.set()
        if self._access_tick_id is not None:
            try:
                self.root.after_cancel(self._access_tick_id)
            except Exception:
                pass
            self._access_tick_id = None
        if self._telegram_status_tick_id is not None:
            try:
                self.root.after_cancel(self._telegram_status_tick_id)
            except Exception:
                pass
            self._telegram_status_tick_id = None
        self._shutdown_telegram_in_background()
        record_runtime_event(
            self._runtime_events_path,
            phase="exited",
            build_id=get_build_info().build_id,
            reason=reason,
        )
        self.scheduler.close()
        if self.settings.access_control_enabled():
            self.access.revoke(AccessState.REVOKED)
        self.mcp_guard.close()
        if self.icon is not None:
            self.icon.stop()
        self.root.quit()
        try:
            self.root.destroy()
        except Exception:
            pass


def main() -> None:
    runtime_path = database_path().parent / "desktop-runtime-events.json"
    try:
        singleton = WindowsSingleton()
        if not singleton.acquire():
            record_runtime_event(
                runtime_path,
                phase="startup_failed",
                build_id=get_build_info().build_id,
                reason="duplicate_instance",
            )
            return
        try:
            refresh_autostart_registration()
        except OSError:
            # A registry permission issue must not prevent the desktop from opening.
            pass
        record_runtime_event(
            runtime_path,
            phase="started",
            build_id=get_build_info().build_id,
        )
        root = Tk()
        application = DesktopApplication(root)
        try:
            application.start()
        finally:
            application.close(reason="mainloop_returned")
            singleton.release()
    except Exception:
        record_runtime_event(
            runtime_path,
            phase="startup_failed",
            build_id=get_build_info().build_id,
            reason="startup_exception",
        )
        # GUI scripts have no console. Never surface exception strings that might contain data.
        try:
            root = Tk()
            root.withdraw()
            messagebox.showerror(
                "Easy Finance", "Не удалось запустить launcher. Проверьте локальные настройки."
            )
            root.destroy()
        except Exception:
            return

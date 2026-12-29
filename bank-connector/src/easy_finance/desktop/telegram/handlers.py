"""Owner-gated Telegram commands and read-only operational status presentation."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from easy_finance.account_targets import PRIORITY_ACCOUNTS
from easy_finance.desktop.sync_classification import format_reason_label
from easy_finance.desktop.sync_scheduler import SYNC_INTERVAL_PRESETS, SyncMode
from easy_finance.desktop.telegram.activity import (
    ActivityRecorder,
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.finance import TelegramFinanceReader
from easy_finance.desktop.telegram.notifications import NotificationKind
from easy_finance.desktop.telegram.pairing import PairingManager, PairingResult
from easy_finance.desktop.telegram.presentation import TEXT_ROUTES
from easy_finance.desktop.telegram.security import may_claim_pairing, owner_is_authorized

if TYPE_CHECKING:
    from aiogram import Router


@dataclass(frozen=True)
class OperationalSnapshot:
    desktop_running: bool
    mcp_ready: bool | None
    access_state: str
    access_remaining_seconds: int | None
    last_sync_at: datetime | None
    last_sync_outcome: str | None
    last_sync_notice: str | None = None
    scheduler_state: str | None = None
    scheduler_reason: str | None = None
    scheduler_consecutive_failures: int = 0
    sync_mode: SyncMode | None = None
    sync_interval_seconds: int | None = None
    sync_paused: bool = False
    next_sync_at: datetime | None = None


class OperationalStatusProvider(Protocol):
    def snapshot(self) -> OperationalSnapshot:
        """Return a cached immutable snapshot without I/O or Tk calls."""


@dataclass(frozen=True)
class TelegramReply:
    text: str
    show_menu: bool = False
    section: str = "menu"
    page: int = 0
    previous: bool = False
    next: bool = False
    persistent_keyboard: bool = False
    notification_buttons: tuple[tuple[str, str], ...] = ()
    settings_buttons: tuple[tuple[str, str], ...] = ()
    priority_account_buttons: tuple[tuple[str, str], ...] = ()


_ACCESS_LABELS = {
    "DISABLED": "Управление выключено",
    "AUTHORIZED": "Разрешён",
    "LOCKED": "Закрыт",
    "EXPIRED": "Истёк",
    "REVOKED": "Отозван",
    "AUTH_REQUIRED": "Требуется авторизация",
}
_SYNC_LABELS = {
    "success": "Успешно",
    "partial": "Частично",
    "failed": "Ошибка",
    "auth_required": "Требуется авторизация",
    "skipped": "Пропущена",
}
_MODE_LABELS = {
    SyncMode.SCHEDULED: "По расписанию",
    SyncMode.HYBRID: "Гибридный",
    SyncMode.ON_DEMAND: "По запросу",
    SyncMode.MANUAL: "Только вручную",
}
_SCHEDULER_LABELS = {
    "waiting": "Ожидание", "idle": "Готов", "running": "Выполняется",
    "paused": "На паузе", "waiting_access": "Ожидает локального допуска",
    "degraded": "Деградация (редкие повторы)",
    "AUTH_REQUIRED": "Требуется вход в банк", "blocked": "Заблокирован после ошибки",
}
_INTERVAL_LABELS = dict(zip(
    SYNC_INTERVAL_PRESETS, ("15 мин", "30 мин", "1 ч", "2 ч", "6 ч", "12 ч", "24 ч"), strict=True,
))


def _interval_label(seconds: int | None) -> str:
    if seconds is None:
        return "не задан"
    return _INTERVAL_LABELS.get(seconds, f"{seconds // 60} мин")


class TelegramCommandService:
    def __init__(
        self,
        *,
        pairing: PairingManager,
        status_provider: OperationalStatusProvider,
        activity_recorder: ActivityRecorder | None = None,
        finance: TelegramFinanceReader | None = None,
        preferences: Callable[[], str] | None = None,
        notification_states: Callable[[], tuple[tuple[NotificationKind, bool], ...]] | None = None,
        set_notification: Callable[[NotificationKind, bool], None] | None = None,
        sync_preferences: Callable[[], tuple[SyncMode, int, bool]] | None = None,
        set_sync_preferences: Callable[[SyncMode, int], None] | None = None,
        set_sync_paused: Callable[[bool], None] | None = None,
        request_sync: Callable[[], bool] | None = None,
        priority_account_ids: Callable[[], dict[str, str]] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pairing = pairing
        self._status_provider = status_provider
        self._activity_recorder = activity_recorder
        self._finance = finance
        self._preferences = preferences
        self._notification_states = notification_states
        self._set_notification = set_notification
        self._sync_preferences = sync_preferences
        self._set_sync_preferences = set_sync_preferences
        self._set_sync_paused = set_sync_paused
        self._request_sync = request_sync
        self._priority_account_ids = priority_account_ids or (lambda: {})
        self._monotonic_clock = monotonic_clock
        self._last_owner_denied_at: float | None = None

    def handle_message(
        self,
        command: str,
        *,
        chat_type: str,
        chat_id: int | None,
        user_id: int | None,
        bot_id: int | None = None,
        sender_chat_id: int | None = None,
        argument: str = "",
    ) -> TelegramReply | None:
        if command == "bind":
            if not self._pairing.may_accept_claim or not may_claim_pairing(
                chat_type=chat_type,
                chat_id=chat_id,
                user_id=user_id,
                sender_chat_id=sender_chat_id,
            ):
                return None
            if not isinstance(user_id, int) or isinstance(user_id, bool):
                return None
            result = self._pairing.claim(
                argument,
                user_id=user_id,
                chat_id=chat_id if isinstance(chat_id, int) else 0,
                chat_type=chat_type,
                bot_id=bot_id,
                sender_chat_id=sender_chat_id,
            )
            if result is PairingResult.PENDING_LOCAL_APPROVAL:
                emit_telegram_event(
                    self._activity_recorder,
                    TelegramEventType.PAIRING_REQUESTED,
                    TelegramEventStatus.STARTED,
                    reason=TelegramEventReason.USER_APPROVAL_REQUIRED,
                )
                return TelegramReply("Запрос привязки передан в Desktop для подтверждения.")
            reason = (
                TelegramEventReason.CHALLENGE_EXPIRED
                if result is PairingResult.EXPIRED
                else TelegramEventReason.ATTEMPTS_EXHAUSTED
                if result is PairingResult.LOCKED
                else TelegramEventReason.CHALLENGE_INVALID
            )
            emit_telegram_event(
                self._activity_recorder,
                TelegramEventType.PAIRING_REJECTED,
                TelegramEventStatus.REJECTED,
                reason=reason,
            )
            return None

        if not owner_is_authorized(
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            owner_id=self._pairing.owner_id_for_bot(bot_id),
            sender_chat_id=sender_chat_id,
        ):
            self._record_owner_denied()
            return None

        if command in {"start", "menu"}:
            greeting = (
                "👋 Добро пожаловать в Easy Finance!" if command == "start" else "🏠 Главное меню"
            )
            return TelegramReply(
                greeting + "\nВыберите раздел на клавиатуре.", True, persistent_keyboard=True
            )
        if command == "help":
            return TelegramReply(
                "Команды: /start, /menu, /today, /week, /month, /transactions, /accounts, "
                "/balance, /status, /help.\n"
                "Выберите раздел в меню. Управление доступом выполняется в Easy Finance.",
                show_menu=True,
            )
        if command == "status":
            try:
                status = self._status_provider.snapshot()
            except Exception:
                return TelegramReply("Состояние компонентов временно недоступно.")
            return TelegramReply(self.format_status(status), True, "status")
        if command in {"today", "week", "month", "transactions", "accounts", "balance"}:
            return self._finance_view(command, 0)
        return None

    def handle_text(
        self,
        text: str,
        *,
        chat_type: str,
        chat_id: int | None,
        user_id: int | None,
        bot_id: int | None = None,
        sender_chat_id: int | None = None,
    ) -> TelegramReply | None:
        route = TEXT_ROUTES.get(text.strip())
        if route:
            return self.handle_callback(
                f"v1:{route}:0",
                chat_type=chat_type,
                chat_id=chat_id,
                user_id=user_id,
                bot_id=bot_id,
                sender_chat_id=sender_chat_id,
            )
        if (
            self.handle_message(
                "help",
                chat_type=chat_type,
                chat_id=chat_id,
                user_id=user_id,
                bot_id=bot_id,
                sender_chat_id=sender_chat_id,
            )
            is None
        ):
            return None
        return TelegramReply(
            "Не понял сообщение. Выберите раздел на клавиатуре или откройте /menu.", True
        )

    def _finance_view(self, section: str, page: int) -> TelegramReply:
        if self._finance is None:
            return TelegramReply("Локальные данные недоступны.", True, section)
        view = self._finance.view(section, page)
        return TelegramReply(view.text, True, section, view.page, view.previous, view.next)

    def handle_callback(
        self,
        action: str,
        *,
        chat_type: str,
        chat_id: int | None,
        user_id: int | None,
        bot_id: int | None = None,
        sender_chat_id: int | None = None,
        current_text: str = "",
    ) -> TelegramReply | None:
        if not owner_is_authorized(
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            owner_id=self._pairing.owner_id_for_bot(bot_id),
            sender_chat_id=sender_chat_id,
        ):
            self._record_owner_denied()
            return None
        if action == "menu":
            return TelegramReply("Easy Finance — главное меню", True)
        parts = action.split(":")
        if parts[:2] == ["v1", "sync"]:
            if parts == ["v1", "sync", "refresh"]:
                try:
                    accepted = self._request_sync is not None and self._request_sync()
                except (OSError, ValueError):
                    return self._sync_view(message="Не удалось запросить синхронизацию.")
                status = self._status_provider.snapshot()
                if accepted:
                    message = "Запрос синхронизации принят."
                elif status.scheduler_state == "AUTH_REQUIRED":
                    message = "Требуется вход в банк в Desktop."
                elif status.sync_mode not in {SyncMode.HYBRID, SyncMode.ON_DEMAND}:
                    message = "Текущий режим не поддерживает запуск из Telegram."
                else:
                    message = "Синхронизация уже выполняется или ожидает запуска."
                return self._sync_view(message=message)
            if parts == ["v1", "sync", "intervals"]:
                return self._sync_intervals_view()
            if len(parts) == 5 and parts[2] == "interval":
                if not all(p.isascii() and p.isdigit() and len(p) <= 6 for p in parts[3:]):
                    return None
                if self._sync_preferences is None or self._set_sync_preferences is None:
                    return self._sync_view(message="Настройки синхронизации недоступны.")
                try:
                    mode, interval, _ = self._sync_preferences()
                    expected, new_interval = map(int, parts[3:])
                    if interval != expected or new_interval not in SYNC_INTERVAL_PRESETS:
                        return self._sync_view(message="Кнопка устарела. Настройки обновлены.")
                    self._set_sync_preferences(mode, new_interval)
                except (OSError, ValueError):
                    return self._sync_view(message="Не удалось сохранить интервал.")
                return self._sync_view(message="Интервал сохранён.")
            if len(parts) == 4 and parts[2] == "pause" and parts[3] in {"on", "off"}:
                if self._sync_preferences is None or self._set_sync_paused is None:
                    return self._sync_view(message="Управление паузой недоступно.")
                try:
                    _, _, paused = self._sync_preferences()
                    if paused != (parts[3] == "on"):
                        return self._sync_view(message="Кнопка устарела. Настройки обновлены.")
                    self._set_sync_paused(not paused)
                except (OSError, ValueError):
                    return self._sync_view(message="Не удалось сохранить паузу.")
                return self._sync_view()
        if len(parts) == 3 and parts[:2] == ["v1", "p"]:
            target = next(
                (item for item in PRIORITY_ACCOUNTS if item.key == parts[2]), None
            )
            if target is None or self._finance is None:
                return None
            marker = f"🧾 Последние сохранённые операции · {target.name}"
            expanded_marker = next(
                (
                    f"🧾 Последние сохранённые операции · {item.name}"
                    for item in PRIORITY_ACCOUNTS
                    if f"🧾 Последние сохранённые операции · {item.name}" in current_text
                ),
                None,
            )
            base_text = (
                current_text.split("\n\n" + expanded_marker, 1)[0]
                if expanded_marker else current_text
            )
            if expanded_marker == marker:
                expanded = False
                rendered = base_text
            else:
                account_id = self._priority_account_ids().get(target.key)
                if account_id is None:
                    detail = "Локальные операции недоступны."
                else:
                    try:
                        operations = self._finance.priority_operations(account_id)
                        detail = "\n\n".join(operations) if operations else "Операций нет."
                    except (OSError, sqlite3.Error):
                        detail = "Локальные операции недоступны."
                rendered = f"{base_text}\n\n{marker}\n{detail}"
                expanded = True
            buttons = tuple(
                (
                    (
                        f"Свернуть · {item.name}"
                        if expanded and item.key == target.key
                        else f"Операции: {item.name}"
                    ),
                    f"v1:p:{item.key}",
                )
                for item in PRIORITY_ACCOUNTS
            )
            return TelegramReply(
                rendered, priority_account_buttons=buttons
            )
        if parts[:2] == ["v1", "s"] and len(parts) == 3 and parts[2] == "refresh":
            if self._request_sync is None:
                return TelegramReply(
                    "Запрос синхронизации недоступен. Проверьте настройки в Desktop.",
                    True,
                    "settings",
                    settings_buttons=self._settings_view().settings_buttons,
                )
            try:
                accepted = self._request_sync()
            except (OSError, ValueError):
                accepted = False
            message = (
                "Запрос синхронизации принят очередью. Локальная проверка доступа сохранена."
                if accepted
                else (
                    "Запрос не поставлен в очередь: текущий режим, доступ или состояние "
                    "синхронизации не разрешают его."
                )
            )
            view = self._settings_view()
            return TelegramReply(
                message,
                True,
                "settings",
                settings_buttons=view.settings_buttons,
            )
        if parts[:2] == ["v1", "s"] and len(parts) == 5 and parts[2] == "pause":
            if (
                self._sync_preferences is None
                or self._set_sync_paused is None
                or parts[3] not in {"on", "off"}
                or parts[4] not in {"on", "off"}
            ):
                return None
            try:
                _, _, paused = self._sync_preferences()
                if paused != (parts[3] == "on"):
                    return self._settings_view(stale=True)
                self._set_sync_paused(parts[4] == "on")
            except (OSError, ValueError):
                return TelegramReply(
                    "Настройку не удалось сохранить. Проверьте Desktop.", True, "settings"
                )
            return self._settings_view()
        if parts[:2] == ["v1", "s"] and len(parts) == 5 and parts[2] in {"mode", "interval"}:
            if self._sync_preferences is None or self._set_sync_preferences is None:
                return None
            try:
                mode, interval, _ = self._sync_preferences()
                if parts[2] == "mode":
                    requested_mode = SyncMode(parts[4])
                    if mode.value != parts[3]:
                        return self._settings_view(stale=True)
                    new_mode, new_interval = requested_mode, interval
                else:
                    expected_interval = int(parts[3])
                    new_interval = int(parts[4])
                    if (interval != expected_interval
                            or new_interval not in (300, *SYNC_INTERVAL_PRESETS[:3])):
                        return self._settings_view(stale=True)
                    new_mode = mode
                self._set_sync_preferences(new_mode, new_interval)
            except (ValueError, OSError):
                return TelegramReply(
                    "Настройку не удалось сохранить. Проверьте Desktop.", True, "settings"
                )
            return self._settings_view()
        if (
            len(parts) == 5
            and parts[0] == "v1"
            and parts[1] == "n"
            and parts[3] in {"on", "off"}
            and parts[4] in {"on", "off"}
            and self._set_notification is not None
        ):
            try:
                kind = NotificationKind(parts[2])
            except ValueError:
                return None
            if kind not in {
                NotificationKind.BALANCE,
                NotificationKind.SYNC_SUCCESS,
                NotificationKind.SYNC_FAILED,
                NotificationKind.PURCHASE,
                NotificationKind.INCOMING,
                NotificationKind.TRANSFER,
                NotificationKind.REFUND,
                NotificationKind.TECHNICAL,
                NotificationKind.MCP,
                NotificationKind.TELEGRAM,
            }:
                return None
            current_states = self._notification_states() if self._notification_states else ()
            current = next((value for item, value in current_states if item is kind), None)
            if current is None or current != (parts[3] == "on"):
                return TelegramReply(
                    "Кнопка устарела. Настройки перечитаны.", True, "notifications",
                    notification_buttons=self._notification_view().notification_buttons,
                )
            try:
                self._set_notification(kind, parts[4] == "on")
            except (OSError, ValueError):
                return TelegramReply(
                    "Настройку не удалось сохранить. Проверьте Desktop.", True, "notifications"
                )
            return self._notification_view()
        if (
            len(parts) == 3
            and parts[0] == "v1"
            and parts[1]
            in {
                "today",
                "week",
                "month",
                "transactions",
                "accounts",
                "balance",
                "status",
                "sync",
                "access",
                "help",
                "notifications",
                "settings",
            }
            and parts[2].isascii()
            and parts[2].isdigit()
            and len(parts[2]) <= 5
        ):
            section, page = parts[1], int(parts[2])
            if section in {"today", "week", "month", "transactions", "accounts", "balance"}:
                return self._finance_view(section, page)
            if section == "notifications":
                return self._notification_view()
            if section == "settings":
                return self._settings_view()
            action = section
        if action == "status":
            try:
                status = self._status_provider.snapshot()
            except Exception:
                return TelegramReply("Состояние компонентов временно недоступно.")
            return TelegramReply(self.format_status(status), show_menu=True, section="status")
        if action == "help":
            return self.handle_message(
                "help",
                chat_type=chat_type,
                chat_id=chat_id,
                user_id=user_id,
                bot_id=bot_id,
                sender_chat_id=sender_chat_id,
            )
        if action in {"sync", "access"}:
            if action == "sync":
                return self._sync_view()
            try:
                status = self._status_provider.snapshot()
            except Exception:
                return TelegramReply("Состояние компонентов временно недоступно.", show_menu=True)
            return TelegramReply(
                "Локальный допуск: " + _ACCESS_LABELS.get(status.access_state, "Неизвестно"),
                show_menu=True,
            )
        return None

    def _sync_view(self, *, message: str | None = None) -> TelegramReply:
        try:
            status = self._status_provider.snapshot()
        except Exception:
            return TelegramReply("Состояние синхронизации временно недоступно.", True, "sync")
        mode, interval, paused = status.sync_mode, status.sync_interval_seconds, status.sync_paused
        if (mode is None or interval is None) and self._sync_preferences is not None:
            try:
                mode, interval, paused = self._sync_preferences()
            except (OSError, ValueError):
                pass
        state = status.scheduler_state
        if state == "running":
            next_run = "выполняется сейчас"
        elif paused or state == "paused":
            next_run = "на паузе"
        elif state == "AUTH_REQUIRED":
            next_run = "требуется вход в банк"
        elif state == "blocked":
            next_run = "заблокирован после ошибки"
        elif mode in {SyncMode.MANUAL, SyncMode.ON_DEMAND}:
            next_run = "только вручную"
        elif status.next_sync_at is None:
            next_run = "не запланирован"
        else:
            zone = self._finance.zone if self._finance else None
            next_run = status.next_sync_at.astimezone(zone).strftime("%d.%m %H:%M")
        last = "пока нет данных"
        if status.last_sync_at is not None:
            last = (f"{self._local_time(status.last_sync_at)} · "
                    f"{_SYNC_LABELS.get(status.last_sync_outcome or '', 'Неизвестно')}")
        mode_label = _MODE_LABELS[mode] if mode is not None else "неизвестен"
        lines = ["🔄 Синхронизация", f"Режим: {mode_label}",
                 f"Интервал: {_interval_label(interval)}",
                 f"Планировщик: {_SCHEDULER_LABELS.get(state or '', 'неизвестно')}",
                 f"Следующий запуск: {next_run}"]
        if status.scheduler_consecutive_failures > 0:
            lines.append(
                f"Последовательных ошибок: {status.scheduler_consecutive_failures}"
            )
        if status.scheduler_reason:
            reason_text = format_reason_label(status.scheduler_reason) or status.scheduler_reason
            lines.append(f"Причина ожидания: {reason_text}")
        lines.append(f"Последняя синхронизация: {last}")
        if status.last_sync_notice:
            lines.append(status.last_sync_notice)
        if message:
            lines.insert(0, message + "\n")
        buttons = (("▶️ Запустить сейчас", "v1:sync:refresh"),
                   (f"⏱ Интервал: {_interval_label(interval)}", "v1:sync:intervals"),
                   ("▶️ Продолжить" if paused else "⏸ Пауза",
                    f"v1:sync:pause:{'on' if paused else 'off'}"))
        return TelegramReply("\n".join(lines), True, "sync", settings_buttons=buttons)

    def _sync_intervals_view(self) -> TelegramReply:
        interval = self._status_provider.snapshot().sync_interval_seconds
        if self._sync_preferences is not None:
            try:
                _, interval, _ = self._sync_preferences()
            except (OSError, ValueError):
                return TelegramReply("Настройки синхронизации недоступны.", True, "sync_intervals")
        if interval is None:
            return TelegramReply("Интервал неизвестен.", True, "sync_intervals")
        buttons = tuple(
            (f"{'✓ ' if seconds == interval else ''}{_interval_label(seconds)}",
             f"v1:sync:interval:{interval}:{seconds}")
            for seconds in SYNC_INTERVAL_PRESETS
        )
        return TelegramReply(f"⏱ Интервал синхронизации\nТекущий: {_interval_label(interval)}",
                             True, "sync_intervals", settings_buttons=buttons)

    def _settings_view(self, *, stale: bool = False) -> TelegramReply:
        if self._sync_preferences is None or self._set_sync_preferences is None:
            return TelegramReply(
                "Управление синхронизацией недоступно; откройте настройки в Desktop.",
                True,
                "settings",
            )
        try:
            mode, interval, paused = self._sync_preferences()
        except (OSError, ValueError):
            return TelegramReply("Настройки синхронизации временно недоступны.", True, "settings")
        mode_labels = _MODE_LABELS
        lines = [
            "⚙️ Настройки интеграций",
            f"Синхронизация: {mode_labels[mode]}",
            f"Интервал: {interval // 60} мин.",
            f"Автосинхронизация: {'приостановлена' if paused else 'включена'}",
            "Токен, привязка владельца и локальные права остаются в Desktop.",
        ]
        if stale:
            lines.insert(1, "Кнопка устарела; показаны текущие настройки.")
        if self._preferences is not None:
            lines.append(self._preferences())
        buttons = [
            (
                "Возобновить автосинхронизацию" if paused else "Приостановить автосинхронизацию",
                f"v1:s:pause:{'on' if paused else 'off'}:{'off' if paused else 'on'}",
            ),
            ("Запросить синхронизацию", "v1:s:refresh"),
        ]
        for option in SyncMode:
            buttons.append(
                (
                    f"Режим: {mode_labels[option]}",
                    f"v1:s:mode:{mode.value}:{option.value}",
                )
            )
        for seconds in (300, *SYNC_INTERVAL_PRESETS[:3]):
            buttons.append(
                (
                    f"Интервал {seconds // 60} мин.",
                    f"v1:s:interval:{interval}:{seconds}",
                )
            )
        return TelegramReply(
            "\n".join(lines),
            True,
            "settings",
            settings_buttons=tuple(buttons),
        )

    def _notification_view(self) -> TelegramReply:
        if self._notification_states is None or self._set_notification is None:
            return TelegramReply(
                "Управление уведомлениями недоступно; откройте настройки Telegram в Desktop.",
                True,
                "notifications",
            )
        states = self._notification_states()
        labels = {
            NotificationKind.BALANCE: "Баланс",
            NotificationKind.SYNC_SUCCESS: "Успешная синхронизация",
            NotificationKind.SYNC_FAILED: "Ошибки синхронизации",
            NotificationKind.PURCHASE: "Покупки",
            NotificationKind.INCOMING: "Поступления",
            NotificationKind.TRANSFER: "Переводы",
            NotificationKind.REFUND: "Возвраты",
            NotificationKind.TECHNICAL: "Технические",
            NotificationKind.MCP: "MCP",
            NotificationKind.TELEGRAM: "Telegram",
        }
        editable = tuple((kind, enabled) for kind, enabled in states if kind in labels)
        lines = ["🔔 Уведомления · настройки", "Нажмите кнопку, чтобы изменить категорию."]
        buttons = []
        for kind, enabled in editable:
            label = labels[kind]
            marker = "✅" if enabled else "⏸"
            state = "включены" if enabled else "выключены"
            lines.append(f"{marker} {label}: {state}")
            desired = "off" if enabled else "on"
            buttons.append(
                (
                    f"{label}: {'выключить' if enabled else 'включить'}",
                    f"v1:n:{kind.value}:{'on' if enabled else 'off'}:{desired}",
                )
            )
        return TelegramReply(
            "\n".join(lines),
            True,
            "notifications",
            notification_buttons=tuple(buttons),
        )

    def _record_owner_denied(self) -> None:
        now = self._monotonic_clock()
        if self._last_owner_denied_at is not None and now - self._last_owner_denied_at < 60:
            return
        self._last_owner_denied_at = now
        emit_telegram_event(
            self._activity_recorder,
            TelegramEventType.OWNER_DENIED,
            TelegramEventStatus.REJECTED,
            reason=TelegramEventReason.OWNER_UNBOUND,
        )

    def _local_time(self, stamp: datetime) -> str:
        zone = self._finance.zone if self._finance else None
        return stamp.astimezone(zone).strftime("%d.%m.%Y %H:%M")

    def format_status(self, status: OperationalSnapshot) -> str:
        desktop = "Работает" if status.desktop_running else "Не запущен"
        if status.mcp_ready is True:
            mcp = "локальный MCP/Tunnel готов"
        elif status.mcp_ready is False:
            mcp = "локальный MCP/Tunnel не готов"
        else:
            mcp = "локальный MCP/Tunnel: состояние неизвестно"
        access = _ACCESS_LABELS.get(status.access_state, "Неизвестно")
        if status.access_remaining_seconds is not None and status.access_state == "AUTHORIZED":
            seconds = max(0, status.access_remaining_seconds)
            access += f" ({seconds // 3600} ч {(seconds % 3600) // 60:02d} мин)"
        if status.last_sync_at is None:
            last_sync = "нет данных"
        else:
            outcome = _SYNC_LABELS.get(status.last_sync_outcome or "", "Неизвестно")
            timestamp = self._local_time(status.last_sync_at)
            last_sync = f"{timestamp} — {outcome}"
        status_lines = [
            "📍 Статус",
            f"Desktop: {desktop}",
            f"MCP: {mcp}",
            f"Локальный допуск: {access}",
            f"Последняя синхронизация: {last_sync}",
        ]
        if status.scheduler_state == "degraded" or status.scheduler_consecutive_failures > 0:
            sched_label = _SCHEDULER_LABELS.get(status.scheduler_state or "", "неизвестно")
            status_lines.append(f"Планировщик: {sched_label}")
            if status.scheduler_consecutive_failures > 0:
                status_lines.append(
                    f"Последовательных ошибок: {status.scheduler_consecutive_failures}"
                )
            if status.scheduler_reason:
                reason_text = (
                    format_reason_label(status.scheduler_reason) or status.scheduler_reason
                )
                status_lines.append(f"Причина ожидания: {reason_text}")
            if status.next_sync_at is not None and status.scheduler_state in {
                "waiting", "idle", "degraded",
            }:
                zone = self._finance.zone if self._finance else None
                next_retry = status.next_sync_at.astimezone(zone).strftime("%d.%m %H:%M")
                status_lines.append(f"Следующий повтор: {next_retry}")
        return "\n".join(status_lines)


async def send_with_rate_limit_retry(
    send: Callable[[], Awaitable[object]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Retry one response once after the complete Bot API RetryAfter delay."""
    from aiogram.exceptions import TelegramRetryAfter

    try:
        await send()
    except TelegramRetryAfter as error:
        delay = error.retry_after
        if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
            raise
        await sleep(float(delay))
        await send()


def build_router(service: TelegramCommandService) -> Router:
    """Build aiogram handlers; every update passes the service's private owner gate."""
    from aiogram import F, Router
    from aiogram.filters import Command
    from aiogram.types import (
        CallbackQuery,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Message,
    )

    from easy_finance.desktop.telegram.presentation import persistent_keyboard

    router = Router(name="easy-finance-telegram")

    def keyboard(reply: TelegramReply) -> InlineKeyboardMarkup | None:
        if not reply.show_menu and not reply.priority_account_buttons:
            return None
        if reply.section == "menu" and not reply.priority_account_buttons:
            groups = (
                (("Сегодня", "today"), ("Неделя", "week"), ("Месяц", "month")),
                (("Операции", "transactions"), ("Счета", "accounts"), ("Баланс", "balance")),
                (("Синхронизация", "sync"), ("Статус", "status")),
                (("Уведомления", "notifications"), ("Настройки", "settings")),
                (("Помощь", "help"),),
            )
            return InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text=label, callback_data=f"v1:{section}:0")
                        for label, section in row
                    ]
                    for row in groups
                ]
            )
        rows = []
        if reply.section == "notifications" and reply.notification_buttons:
            for index in range(0, len(reply.notification_buttons), 2):
                rows.append([
                    InlineKeyboardButton(text=label[:64], callback_data=callback)
                    for label, callback in reply.notification_buttons[index:index + 2]
                ])
        if reply.priority_account_buttons:
            rows.append([
                InlineKeyboardButton(text=label[:64], callback_data=callback)
                for label, callback in reply.priority_account_buttons
            ])
        if reply.section in {"settings", "sync", "sync_intervals"} and reply.settings_buttons:
            width = 1 if reply.section == "sync" else 2
            for index in range(0, len(reply.settings_buttons), width):
                rows.append([
                    InlineKeyboardButton(text=label[:64], callback_data=callback)
                    for label, callback in reply.settings_buttons[index:index + width]
                ])
        if reply.previous:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="← Назад",
                        callback_data=f"v1:{reply.section}:{max(0, reply.page - 1)}",
                    )
                ]
            )
        if reply.next:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="Далее →", callback_data=f"v1:{reply.section}:{reply.page + 1}"
                    )
                ]
            )
        if reply.section == "sync_intervals":
            rows.append([InlineKeyboardButton(text="◀️ Назад", callback_data="v1:sync:0")])
        else:
            rows.append([InlineKeyboardButton(text="◀️ В меню", callback_data="menu")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def reply_to_message(message: Message, command: str) -> None:
        chat = message.chat
        user = message.from_user
        text = message.text or ""
        parts = text.split(maxsplit=1)
        argument = parts[1] if len(parts) == 2 else ""
        bot = message.bot
        response = await asyncio.to_thread(
            service.handle_message,
            command,
            chat_type=chat.type,
            chat_id=chat.id,
            user_id=user.id if user else None,
            bot_id=bot.id if bot is not None else None,
            sender_chat_id=message.sender_chat.id if message.sender_chat else None,
            argument=argument,
        )
        if response is not None:
            await send_with_rate_limit_retry(
                lambda: message.answer(
                    response.text,
                    reply_markup=persistent_keyboard()
                    if response.persistent_keyboard
                    else keyboard(response),
                    parse_mode=None,
                )
            )

    @router.message(Command("start"))
    async def start_handler(message: Message) -> None:
        await reply_to_message(message, "start")

    @router.message(Command("menu"))
    async def menu_handler(message: Message) -> None:
        await reply_to_message(message, "menu")

    @router.message(Command("help"))
    async def help_handler(message: Message) -> None:
        await reply_to_message(message, "help")

    @router.message(Command("status"))
    async def status_handler(message: Message) -> None:
        await reply_to_message(message, "status")

    @router.message(Command("bind"))
    async def bind_handler(message: Message) -> None:
        await reply_to_message(message, "bind")

    @router.message(Command("today", "week", "month", "transactions", "accounts", "balance"))
    async def finance_handler(message: Message) -> None:
        command = (message.text or "").split()[0].split("@")[0].removeprefix("/")
        await reply_to_message(message, command)

    @router.message(F.text)
    async def text_handler(message: Message) -> None:
        bot = message.bot
        response = await asyncio.to_thread(
            service.handle_text,
            message.text or "",
            chat_type=message.chat.type,
            chat_id=message.chat.id,
            user_id=message.from_user.id if message.from_user else None,
            bot_id=bot.id if bot is not None else None,
            sender_chat_id=message.sender_chat.id if message.sender_chat else None,
        )
        if response is not None:
            await send_with_rate_limit_retry(
                lambda: message.answer(
                    response.text, reply_markup=keyboard(response), parse_mode=None
                )
            )

    @router.callback_query()
    async def callback_handler(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message):
            return
        bot = message.bot
        response = await asyncio.to_thread(
            service.handle_callback,
            query.data or "",
            chat_type=message.chat.type,
            chat_id=message.chat.id,
            user_id=query.from_user.id if query.from_user else None,
            bot_id=bot.id if bot is not None else None,
            sender_chat_id=None,
            current_text=message.text or "",
        )
        from aiogram.exceptions import TelegramBadRequest

        try:
            await query.answer()
        except TelegramBadRequest:
            return  # Expired callback.
        if response is None:
            return
        try:
            await message.edit_text(response.text, reply_markup=keyboard(response), parse_mode=None)
        except TelegramBadRequest:
            # Unchanged, expired and non-editable messages must not flood the chat.
            return

    return router

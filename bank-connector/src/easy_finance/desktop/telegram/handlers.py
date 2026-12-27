"""Owner-gated Telegram commands and read-only operational status presentation."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from easy_finance.desktop.telegram.activity import (
    ActivityRecorder,
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.pairing import PairingManager, PairingResult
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


class OperationalStatusProvider(Protocol):
    def snapshot(self) -> OperationalSnapshot:
        """Return a cached immutable snapshot without I/O or Tk calls."""


@dataclass(frozen=True)
class TelegramReply:
    text: str
    show_menu: bool = False


_ACCESS_LABELS = {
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


class TelegramCommandService:
    def __init__(
        self,
        *,
        pairing: PairingManager,
        status_provider: OperationalStatusProvider,
        activity_recorder: ActivityRecorder | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._pairing = pairing
        self._status_provider = status_provider
        self._activity_recorder = activity_recorder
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
            return TelegramReply("Easy Finance — меню", show_menu=True)
        if command == "help":
            return TelegramReply(
                "Команды: /start, /menu, /help, /status. "
                "Бот показывает только состояние компонентов."
            )
        if command == "status":
            try:
                status = self._status_provider.snapshot()
            except Exception:
                return TelegramReply("Состояние компонентов временно недоступно.")
            return TelegramReply(self.format_status(status))
        return None

    def handle_callback(
        self,
        action: str,
        *,
        chat_type: str,
        chat_id: int | None,
        user_id: int | None,
        bot_id: int | None = None,
        sender_chat_id: int | None = None,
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
        if action == "status":
            try:
                status = self._status_provider.snapshot()
            except Exception:
                return TelegramReply("Состояние компонентов временно недоступно.")
            return TelegramReply(self.format_status(status))
        if action == "help":
            return self.handle_message(
                "help", chat_type=chat_type, chat_id=chat_id, user_id=user_id,
                bot_id=bot_id,
                sender_chat_id=sender_chat_id,
            )
        return None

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

    @staticmethod
    def format_status(status: OperationalSnapshot) -> str:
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
            timestamp = status.last_sync_at.astimezone().isoformat(timespec="minutes")
            last_sync = f"{timestamp} — {outcome}"
        return (
            f"Desktop: {desktop}\nMCP: {mcp}\nЛокальный допуск: {access}\n"
            f"Последняя синхронизация: {last_sync}"
        )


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
    from aiogram import Router
    from aiogram.filters import Command
    from aiogram.types import (
        CallbackQuery,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Message,
    )

    router = Router(name="easy-finance-telegram")
    menu = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Статус", callback_data="status"),
            InlineKeyboardButton(text="Помощь", callback_data="help"),
        ]
    ])

    async def reply_to_message(message: Message, command: str) -> None:
        chat = message.chat
        user = message.from_user
        text = message.text or ""
        parts = text.split(maxsplit=1)
        argument = parts[1] if len(parts) == 2 else ""
        bot = message.bot
        response = service.handle_message(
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
                    response.text, reply_markup=menu if response.show_menu else None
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

    @router.callback_query()
    async def callback_handler(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message):
            return
        bot = message.bot
        response = service.handle_callback(
            query.data or "",
            chat_type=message.chat.type,
            chat_id=message.chat.id,
            user_id=query.from_user.id if query.from_user else None,
            bot_id=bot.id if bot is not None else None,
            sender_chat_id=None,
        )
        if response is not None:
            await send_with_rate_limit_retry(query.answer)
            await send_with_rate_limit_retry(lambda: message.answer(response.text))

    return router

"""aiogram 3.34 adapter without Dispatcher.start_polling's nested retry loop."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from typing import Any

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramConflictError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import InlineKeyboardMarkup, Update

from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.policy import API_REQUEST_TIMEOUT_SECONDS
from easy_finance.desktop.telegram.polling import run_polling_loop
from easy_finance.desktop.telegram.presentation import (
    BOT_DESCRIPTION,
    BOT_SHORT_DESCRIPTION,
    bot_commands,
)
from easy_finance.desktop.telegram.runtime import TelegramState


def classify_aiogram_error(error: Exception) -> ApiError:
    """Convert library exceptions to allowlisted categories without formatting them."""
    if isinstance(error, TelegramUnauthorizedError):
        return ApiError(ApiErrorKind.UNAUTHORIZED)
    if isinstance(error, TelegramConflictError):
        return ApiError(ApiErrorKind.CONFLICT)
    if isinstance(error, TelegramRetryAfter):
        return ApiError(ApiErrorKind.RATE_LIMITED, retry_after=error.retry_after)
    if isinstance(error, TelegramNetworkError):
        return ApiError(ApiErrorKind.NETWORK)
    if isinstance(error, TelegramServerError):
        return ApiError(ApiErrorKind.SERVER)
    if isinstance(error, TelegramAPIError):
        return ApiError(ApiErrorKind.OTHER)
    raise TypeError("exception is not an aiogram API error")


class AiogramPollingApi:
    def __init__(self, bot: Bot, *, configure_metadata: bool = False) -> None:
        self._bot = bot
        self._configure_metadata = configure_metadata

    async def get_me(self) -> object:
        identity = await self._call(self._bot.get_me)
        if self._configure_metadata:
            self._configure_metadata = False
            await configure_bot_metadata(self._bot)
        return identity

    async def get_updates(self, *, offset: int | None, timeout: int) -> list[Update]:
        return await self._call(
            lambda: self._bot.get_updates(
                offset=offset,
                timeout=timeout,
                allowed_updates=["message", "callback_query"],
            )
        )

    async def close(self) -> None:
        await self._bot.session.close()

    @staticmethod
    async def _call[Result](
        call: Callable[[], Coroutine[Any, Any, Result]],
    ) -> Result:
        try:
            return await call()
        except TelegramAPIError as error:
            safe_error = classify_aiogram_error(error)
        # Raise only after leaving the handler so Python cannot retain the raw
        # aiogram exception (which can include the token-bearing request URL).
        raise safe_error


async def configure_bot_metadata(bot: Bot) -> None:
    """Best effort, once per worker start. Never log raw Bot API errors."""
    calls: tuple[Callable[[], Awaitable[object]], ...] = (
        lambda: bot.set_my_commands(bot_commands()),
        lambda: bot.set_my_description(description=BOT_DESCRIPTION),
        lambda: bot.set_my_short_description(short_description=BOT_SHORT_DESCRIPTION),
    )
    for call in calls:
        try:
            await asyncio.wait_for(call(), timeout=3)
        except Exception:
            continue


class _SecretLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = "Telegram library event suppressed"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        return True


_SECRET_LOG_FILTER = _SecretLogFilter()


def suppress_sensitive_library_logs() -> None:
    """Scrub transport-library messages that could contain token-bearing URLs."""

    loggers = logging.Logger.manager.loggerDict
    for prefix in ("aiogram", "aiohttp"):
        root = logging.getLogger(prefix)
        if _SECRET_LOG_FILTER not in root.filters:
            root.addFilter(_SECRET_LOG_FILTER)
        root.propagate = False
        if not root.handlers:
            null_handler = logging.NullHandler()
            null_handler.addFilter(_SECRET_LOG_FILTER)
            root.addHandler(null_handler)
        for handler in root.handlers:
            if _SECRET_LOG_FILTER not in handler.filters:
                handler.addFilter(_SECRET_LOG_FILTER)
        for name, value in tuple(loggers.items()):
            if isinstance(value, logging.Logger) and name.startswith(f"{prefix}."):
                if _SECRET_LOG_FILTER not in value.filters:
                    value.addFilter(_SECRET_LOG_FILTER)
                value.propagate = False
                for handler in value.handlers:
                    if _SECRET_LOG_FILTER not in handler.filters:
                        handler.addFilter(_SECRET_LOG_FILTER)


def run_aiogram_worker(
    token: str,
    stop_requested: threading.Event,
    dispatcher: Any,
    publish: Callable[[TelegramState, datetime | None, str | None], None],
    on_bot_identity: Callable[[int], None] | None = None,
) -> None:
    """Run aiogram in the owning worker thread; all interaction uses its asyncio loop."""
    suppress_sensitive_library_logs()
    bot = Bot(token=token, session=AiohttpSession(timeout=API_REQUEST_TIMEOUT_SECONDS))
    api = AiogramPollingApi(bot, configure_metadata=True)

    async def run() -> None:
        stop = asyncio.Event()

        async def watch_stop_request() -> None:
            await asyncio.to_thread(stop_requested.wait)
            stop.set()

        watcher = asyncio.create_task(watch_stop_request())
        try:
            await run_polling_loop(
                api,
                dispatch=lambda update: dispatcher.feed_update(bot, update),
                stop=stop,
                publish=publish,
                on_bot_identity=on_bot_identity,
            )
        finally:
            stop_requested.set()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    asyncio.run(run())


async def send_bank_auth_message(
    token: str,
    owner_id: int,
    bot_id: int,
    text: str,
    *,
    cancelled: Callable[[], bool] = lambda: False,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Send only to the locally approved owner of this exact bot."""
    suppress_sensitive_library_logs()
    bot = Bot(token=token, session=AiohttpSession(timeout=5))
    try:
        safe_error: ApiError | None = None
        try:
            identity = await bot.get_me()
        except TelegramAPIError as error:
            safe_error = classify_aiogram_error(error)
        if safe_error is not None:
            raise safe_error
        if identity.id != bot_id or cancelled():
            return False
        try:
            await bot.send_message(
                chat_id=owner_id, text=text, reply_markup=reply_markup, parse_mode=None
            )
        except TelegramRetryAfter as error:
            safe_error = classify_aiogram_error(error)
        except Exception:
            # The server may have accepted the message before a timeout.
            return False
        if safe_error is not None:
            raise safe_error
        return True
    except ApiError:
        raise
    except Exception:
        return False
    finally:
        await bot.session.close()

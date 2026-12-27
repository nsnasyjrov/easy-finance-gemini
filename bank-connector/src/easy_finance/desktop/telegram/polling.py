"""One-level controlled getUpdates loop; aiogram's internal retry loop is not used."""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind, retry_delay
from easy_finance.desktop.telegram.policy import (
    POLLING_TIMEOUT_SECONDS,
    UPDATE_HANDLER_MAX_ATTEMPTS,
    UPDATE_HANDLER_RETRY_MAX_SECONDS,
)
from easy_finance.desktop.telegram.runtime import TelegramState


class PollingApi[Update](Protocol):
    async def get_me(self) -> object: ...

    async def get_updates(self, *, offset: int | None, timeout: int) -> Sequence[Update]: ...

    async def close(self) -> None: ...


async def _await_or_stop[Result](
    awaitable: Coroutine[Any, Any, Result], stop: asyncio.Event
) -> Result:
    operation = asyncio.create_task(awaitable)
    stopped = asyncio.create_task(stop.wait())
    done, _ = await asyncio.wait(
        (operation, stopped), return_when=asyncio.FIRST_COMPLETED
    )
    if stopped in done:
        operation.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await operation
        raise asyncio.CancelledError
    stopped.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopped
    return operation.result()


async def _interruptible_sleep(delay: float, stop: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        return


async def run_polling_loop[Update](
    api: PollingApi[Update],
    *,
    dispatch: Callable[[Update], Coroutine[Any, Any, None]],
    stop: asyncio.Event,
    publish: Callable[[TelegramState, datetime | None, str | None], None],
    on_bot_identity: Callable[[int], None] | None = None,
    sleep: Callable[[float, asyncio.Event], Awaitable[None]] = _interruptible_sleep,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    jitter: Callable[[], float] = random.random,
    polling_timeout: int = POLLING_TIMEOUT_SECONDS,
    close_timeout: float = 3.0,
) -> None:
    """Run API polling with terminal auth/conflict handling and stop-aware waits."""
    last_success: datetime | None = None
    offset: int | None = None
    attempt = 0
    failed_update_id: int | None = None
    failed_update_attempts = 0
    connected = False
    try:
        publish(TelegramState.STARTING, None, None)
        while not stop.is_set():
            try:
                bot_identity = await _await_or_stop(api.get_me(), stop)
                if on_bot_identity is not None:
                    bot_id = getattr(bot_identity, "id", None)
                    if (
                        not isinstance(bot_id, int) or isinstance(bot_id, bool) or bot_id < 1
                    ):
                        raise ApiError(ApiErrorKind.OTHER)
                    on_bot_identity(bot_id)
                last_success = clock()
                attempt = 0
                break
            except asyncio.CancelledError:
                return
            except ApiError as error:
                if error.terminal:
                    publish(TelegramState.FAILED, last_success, error.safe_reason)
                    return
                reason = error.safe_reason
                delay = retry_delay(error, attempt=attempt, random_value=jitter())
                attempt += 1
                publish(TelegramState.RECONNECTING, last_success, reason)
                await sleep(delay, stop)
        while not stop.is_set():
            try:
                updates = await _await_or_stop(
                    api.get_updates(offset=offset, timeout=polling_timeout), stop
                )
                last_success = clock()
                attempt = 0
                connected = True
                publish(TelegramState.CONNECTED, last_success, None)
                for update in updates:
                    if stop.is_set():
                        break
                    update_id = getattr(update, "update_id", None)
                    if (
                        isinstance(update_id, int)
                        and not isinstance(update_id, bool)
                        and offset is not None
                        and update_id < offset
                    ):
                        continue
                    try:
                        await _await_or_stop(dispatch(update), stop)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Do not expose details; retry this update with bounded delay.
                        if not isinstance(update_id, int) or isinstance(update_id, bool):
                            failed_update_attempts += 1
                        else:
                            if failed_update_id != update_id:
                                failed_update_id = update_id
                                failed_update_attempts = 0
                            failed_update_attempts += 1
                        if failed_update_attempts >= UPDATE_HANDLER_MAX_ATTEMPTS:
                            publish(TelegramState.CONNECTED, last_success, "update_skipped")
                            if not isinstance(update_id, int) or isinstance(update_id, bool):
                                # Telegram updates always carry an ID. If this contract
                                # is violated, fail closed instead of spinning forever.
                                publish(TelegramState.FAILED, last_success, "handler_error")
                                return
                            offset = max(offset or 0, update_id + 1)
                            failed_update_id = None
                            failed_update_attempts = 0
                            continue
                        publish(TelegramState.CONNECTED, last_success, "handler_error")
                        retry_delay_seconds = min(
                            2 ** (failed_update_attempts - 1),
                            UPDATE_HANDLER_RETRY_MAX_SECONDS,
                        )
                        await sleep(float(retry_delay_seconds), stop)
                        break
                    if isinstance(update_id, int) and not isinstance(update_id, bool):
                        offset = max(offset or 0, update_id + 1)
                    failed_update_id = None
                    failed_update_attempts = 0
            except asyncio.CancelledError:
                break
            except ApiError as error:
                if error.terminal:
                    publish(TelegramState.FAILED, last_success, error.safe_reason)
                    return
                if error.kind is ApiErrorKind.RATE_LIMITED:
                    attempt = 0
                delay = retry_delay(error, attempt=attempt, random_value=jitter())
                if error.kind is not ApiErrorKind.RATE_LIMITED:
                    attempt += 1
                publish(TelegramState.RECONNECTING, last_success, error.safe_reason)
                await sleep(delay, stop)
        if connected:
            publish(TelegramState.STOPPING, last_success, None)
    finally:
        try:
            await asyncio.wait_for(api.close(), timeout=close_timeout)
        except Exception:
            publish(TelegramState.STOP_FAILED, last_success, "shutdown_error")

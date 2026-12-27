"""Bounded notification delivery. Ambiguous sends are never retried."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind

MAX_DELIVERY_ATTEMPTS = 3
MAX_RETRY_DELAY = 4


async def deliver_notification(
    send: Callable[[], Awaitable[bool]],
    *,
    cancelled: Callable[[], bool],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> bool:
    """Retry only explicitly safe failures reported by the transport."""
    for attempt in range(MAX_DELIVERY_ATTEMPTS):
        if cancelled():
            return False
        try:
            return await send()
        except ApiError as error:
            if attempt == MAX_DELIVERY_ATTEMPTS - 1:
                return False
            if error.kind is ApiErrorKind.RATE_LIMITED:
                delay = error.retry_after
                if (not isinstance(delay, int) or isinstance(delay, bool)
                        or not 0 <= delay <= MAX_RETRY_DELAY):
                    return False
            elif error.kind in {ApiErrorKind.NETWORK, ApiErrorKind.SERVER}:
                delay = 2 ** attempt
            else:
                return False
        except Exception:
            return False
        # Check ownership and shutdown during backoff as well.
        for _ in range(delay * 10):
            if cancelled():
                return False
            await sleep(0.1)
    return False

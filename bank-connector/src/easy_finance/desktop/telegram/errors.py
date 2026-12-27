"""Safe Telegram API failure classification and bounded retry policy."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from easy_finance.desktop.telegram.policy import NETWORK_BACKOFF_MAX_SECONDS


class ApiErrorKind(StrEnum):
    NETWORK = "network"
    SERVER = "server"
    UNAUTHORIZED = "unauthorized"
    CONFLICT = "conflict"
    RATE_LIMITED = "rate_limited"
    OTHER = "other"


@dataclass(frozen=True)
class ApiError(Exception):
    """An API error with only allowlisted metadata; never retain raw exception text."""

    kind: ApiErrorKind
    retry_after: int | None = None

    @property
    def terminal(self) -> bool:
        return self.kind in {
            ApiErrorKind.UNAUTHORIZED,
            ApiErrorKind.CONFLICT,
            ApiErrorKind.OTHER,
        }

    @property
    def safe_reason(self) -> str:
        return {
            ApiErrorKind.NETWORK: "network_error",
            ApiErrorKind.SERVER: "server_error",
            ApiErrorKind.UNAUTHORIZED: "invalid_token",
            ApiErrorKind.CONFLICT: "polling_conflict",
            ApiErrorKind.RATE_LIMITED: "rate_limited",
            ApiErrorKind.OTHER: "telegram_api_error",
        }[self.kind]


def retry_delay(
    error: ApiError,
    *,
    attempt: int,
    random_value: float,
    maximum: float = NETWORK_BACKOFF_MAX_SECONDS,
) -> float:
    """Return a jittered network delay or the exact Telegram RetryAfter duration."""
    if error.kind is ApiErrorKind.RATE_LIMITED:
        if (
            not isinstance(error.retry_after, int)
            or isinstance(error.retry_after, bool)
            or error.retry_after < 0
        ):
            raise ValueError("rate limit response has no valid retry_after")
        return float(error.retry_after)
    if error.terminal:
        raise ValueError("terminal Telegram errors are not retried")
    if (
        attempt < 0
        or not math.isfinite(maximum)
        or maximum <= 0
        or not 0 <= random_value <= 1
    ):
        raise ValueError("invalid retry parameters")
    exponent_limit = max(0, math.ceil(math.log2(maximum)))
    base = min(2.0 ** min(attempt, exponent_limit), maximum)
    return min(maximum, base * (0.8 + random_value * 0.4))

"""Bank authorization episodes and per-channel reminder timing."""

from __future__ import annotations

from uuid import UUID, uuid4

from easy_finance.desktop.sync_classification import (
    ACCOUNT_PARTIAL_REASONS as _ACCOUNT_PARTIAL_REASONS,
)
from easy_finance.desktop.sync_classification import AUTH_REMINDER_REASONS as _REMINDER_REASONS

BANK_AUTH_MESSAGE = "Требуется повторный вход в Т-Банк. Открой Easy Finance"
REMINDER_SECONDS = 30 * 60


def bank_auth_episode_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def update_bank_auth_episode(
    state: dict[str, object], result: dict[str, object] | None, *, failed: bool = False,
) -> None:
    """Update under the coordinator lock after a run finishes."""
    if not result:
        return
    reason = result.get("stop_reason")
    if isinstance(reason, str) and reason in _REMINDER_REASONS:
        if bank_auth_episode_id(state.get("bank_auth_episode")) is None:
            state["bank_auth_episode"] = str(uuid4())
        return
    status = result.get("status")
    account_partial = isinstance(reason, str) and reason in _ACCOUNT_PARTIAL_REASONS
    if (
        status not in ("success", "partial")
        or (failed and not (status == "partial" and account_partial))
        or (reason is not None and not account_partial)
    ):
        return
    lifecycle = result.get("sync_lifecycle")
    if not isinstance(lifecycle, dict) or any(
        lifecycle.get(key) != expected
        for key, expected in {
            "authorization_state": "authenticated",
            "operations_response_state": "received",
            "persistence_state": "saved",
        }.items()
    ):
        return
    saved = result.get("operations")
    received = result.get("operations_received_this_sync")
    conflicts = result.get("identity_conflicts")
    if (
        not isinstance(saved, int) or isinstance(saved, bool) or saved <= 0
        or not isinstance(received, int) or isinstance(received, bool) or received <= 0
        or not isinstance(conflicts, int) or isinstance(conflicts, bool)
        or conflicts < 0 or conflicts >= saved
    ):
        return
    state["bank_auth_episode"] = None


class AuthNotificationPolicy:
    """Deduplicate reminders independently for Desktop and Telegram."""

    def __init__(self) -> None:
        self._episode: str | None = None
        self._desktop_at: float | None = None
        self._telegram_at: float | None = None

    def due(
        self, episode: str | None, *, now: float, telegram_available: bool,
    ) -> tuple[bool, bool]:
        if episode != self._episode:
            self._episode = episode
            self._desktop_at = self._telegram_at = None
        if episode is None:
            return False, False
        desktop = self._desktop_at is None or now - self._desktop_at >= REMINDER_SECONDS
        telegram = telegram_available and (
            self._telegram_at is None or now - self._telegram_at >= REMINDER_SECONDS
        )
        if desktop:
            self._desktop_at = now
        if telegram:
            self._telegram_at = now
        return desktop, telegram

    def defer_telegram(self) -> None:
        self._telegram_at = None

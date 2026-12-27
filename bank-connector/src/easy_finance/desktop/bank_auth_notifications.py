"""Bank authorization episodes and per-channel reminder timing."""

from __future__ import annotations

from uuid import UUID, uuid4

BANK_AUTH_MESSAGE = "Требуется повторный вход в Т-Банк. Открой Easy Finance"
REMINDER_SECONDS = 30 * 60
# Only these stop reasons establish a bank sign-in step. The missing T-ID
# credential is reported after the exact bank form was detected. Invalid
# credentials are reported only for an explicit rejection by the provider.
_REMINDER_REASONS = frozenset({
    "session_expired",
    "auth_required",
    "pin_required",
    "invalid_credentials",
    "t_id_credential_missing",
})
# Timeouts, unconfirmed authorization, missing/unready forms and provider
# errors do not establish that the bank requires a new sign-in. An additional
# OTP/captcha challenge may require user action without requiring a new login.
_ACCOUNT_PARTIAL_REASONS = {"accounts_navigation_unavailable", "accounts_response_timeout"}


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

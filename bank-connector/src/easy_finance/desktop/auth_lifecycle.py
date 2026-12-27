"""Application-layer wiring from provider outcomes to local access and scheduling."""

from __future__ import annotations

from collections.abc import Callable

from easy_finance.auth.provider import AuthenticationOutcome
from easy_finance.desktop.access_manager import AccessManager
from easy_finance.desktop.sync_scheduler import AutonomousSyncScheduler

_USER_MESSAGES = {
    AuthenticationOutcome.INVALID_CREDENTIALS: (
        "Тестовые credentials отклонены. Исправьте их в настройках и подтвердите "
        "локальный допуск повторно. Автоматические попытки остановлены."
    ),
    AuthenticationOutcome.AUTH_REQUIRED: (
        "Требуется локальная авторизация. Автоматическая синхронизация остановлена."
    ),
    AuthenticationOutcome.NOT_CONFIRMED: (
        "Банк не подтвердил вход после ввода. Повторных попыток не будет."
    ),
    AuthenticationOutcome.PROVIDER_ERROR: (
        "Не удалось проверить тестовые credentials. Автоматическая синхронизация остановлена."
    ),
}


def handle_authentication_outcome(
    outcome: AuthenticationOutcome,
    *,
    access: AccessManager,
    scheduler: AutonomousSyncScheduler,
    notify: Callable[[str], None],
    expected_grant_id: str | None = None,
) -> bool:
    """Stop retries and revoke local permission on any unsuccessful auth outcome."""
    if outcome is AuthenticationOutcome.AUTHENTICATED:
        try:
            scheduler.clear_auth_required()
        except Exception:
            return False
        return True
    try:
        scheduler.require_auth()
    except Exception:
        pass
    try:
        access.mark_auth_required(expected_grant_id=expected_grant_id)
    except Exception:
        pass
    try:
        notify(_USER_MESSAGES[outcome])
    except Exception:
        pass
    return False

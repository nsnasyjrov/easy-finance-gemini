"""Local Telegram notification preferences and operational event deduplication."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime, time
from decimal import Decimal
from enum import StrEnum
from time import monotonic
from zoneinfo import ZoneInfo

from easy_finance.desktop.sync_summary import telegram_sync_notice
from easy_finance.financial_domain.engine import Kind


class NotificationKind(StrEnum):
    BANK_AUTH = "bank_auth"
    SYNC_SUCCESS = "sync_success"
    BALANCE = "balance"
    SYNC_FAILED = "sync_failed"
    ACCESS_CLOSED = "access_closed"
    PURCHASE = "purchase"
    INCOMING = "incoming"
    TRANSFER = "transfer"
    REFUND = "refund"
    TECHNICAL = "technical"
    MCP = "mcp"
    TELEGRAM = "telegram"


DEFAULT_DISABLED = {NotificationKind.TECHNICAL, NotificationKind.SYNC_SUCCESS}


def operation_notification(kind: Kind) -> NotificationKind | None:
    if kind in {Kind.PURCHASE, Kind.FEE, Kind.INTEREST_EXPENSE}:
        return NotificationKind.PURCHASE
    if kind in {
        Kind.SALARY,
        Kind.BONUS,
        Kind.FAMILY_SUPPORT,
        Kind.OTHER_INCOME,
        Kind.CASHBACK,
        Kind.INTEREST_INCOME,
    }:
        return NotificationKind.INCOMING
    if kind in {Kind.INTERNAL_TRANSFER, Kind.TRANSFER, Kind.SAVINGS, Kind.INVESTMENT}:
        return NotificationKind.TRANSFER
    if kind == Kind.REFUND:
        return NotificationKind.REFUND
    if kind == Kind.TECHNICAL:
        return NotificationKind.TECHNICAL
    return None


def in_quiet_hours(now: datetime, start: str, end: str, timezone: str) -> bool:
    if not start or not end or start == end:
        return False
    current = now.astimezone(ZoneInfo(timezone)).strftime("%H:%M")
    return start <= current < end if start < end else current >= start or current < end


def valid_notification_preferences(threshold: str, start: str, end: str, timezone: str) -> None:
    amount = Decimal(threshold)
    if not amount.is_finite() or amount < 0:
        raise ValueError("invalid threshold")
    for value in (start, end):
        if value and (len(value) != 5 or time.fromisoformat(value).strftime("%H:%M") != value):
            raise ValueError("invalid quiet hours")
    if bool(start) != bool(end):
        raise ValueError("both quiet hours are required")
    ZoneInfo(timezone)


NOTIFICATION_MESSAGES = {
    NotificationKind.BANK_AUTH: "Требуется повторный вход в Т-Банк. Открой Easy Finance",
    NotificationKind.SYNC_SUCCESS: "Синхронизация завершена.",
    NotificationKind.SYNC_FAILED: (
        "Синхронизация завершена частично или с ошибкой. Открой Easy Finance."
    ),
    NotificationKind.ACCESS_CLOSED: "Локальный допуск закрыт. Синхронизация приостановлена.",
    NotificationKind.MCP: "Локальный MCP недоступен. Проверь Easy Finance.",
    NotificationKind.TELEGRAM: "Связь Telegram восстановлена.",
}


class OperationalNotifications:
    """Observe completed runs and access transitions without replaying old events."""

    def __init__(self) -> None:
        self._initialized = False
        self._run_id: str | None = None
        self._authorized = False
        self._pending: deque[
            tuple[NotificationKind, str | None, str | None, str | None, str | None]
        ] = deque(maxlen=32)
        self._sequence = 0
        self._mcp_ready: bool | None = None
        self._telegram_was_healthy = False
        self._telegram_healthy: bool | None = None
        self._telegram_down_since: float | None = None
        self._telegram_disconnect_notified = False
        self._last_telegram_recovery: float | None = None
        self._last_sync_outcome: str | None = None
        self._changed_sync_states: set[str] = set()

    def observe_channels(
        self, *, mcp_ready: bool | None, telegram_healthy: bool, now: float | None = None
    ) -> bool:
        """Return whether a sustained Telegram outage should be reported locally."""
        current = monotonic() if now is None else now
        if self._mcp_ready is True and mcp_ready is False:
            self._pending.append((NotificationKind.MCP, None, None, None, None))
        if mcp_ready is not None:
            self._mcp_ready = mcp_ready
        if self._telegram_was_healthy and not telegram_healthy:
            if self._telegram_down_since is None:
                self._telegram_down_since = current
        elif telegram_healthy and self._telegram_down_since is not None:
            if self._telegram_disconnect_notified and (
                self._last_telegram_recovery is None
                or current - self._last_telegram_recovery >= 1800
            ):
                self._pending.append((NotificationKind.TELEGRAM, None, None, None, None))
                self._last_telegram_recovery = current
            self._telegram_down_since = None
            self._telegram_disconnect_notified = False
        self._telegram_was_healthy |= telegram_healthy
        self._telegram_healthy = telegram_healthy
        return bool(
            self._telegram_down_since is not None
            and current - self._telegram_down_since >= 90
            and not self._telegram_disconnect_notified
        )

    def confirm_telegram_disconnect(self) -> None:
        """Record a sustained outage independently of local notification delivery."""
        if self._telegram_down_since is not None:
            self._telegram_disconnect_notified = True

    def observe(self, state: dict[str, object], *, authorized: bool) -> None:
        run = state.get("last_sync_run_id")
        run_id = run if isinstance(run, str) else None
        outcome = state.get("last_sync_outcome")
        if self._initialized:
            if run_id is not None and run_id != self._run_id:
                if isinstance(outcome, str) and self._last_sync_outcome not in (None, outcome):
                    self._changed_sync_states.add(run_id)
                # The local run identifies the event; the persistence run names the
                # snapshot. They belong to different identifier spaces and are never
                # substituted for one another.
                balance_id = state.get("last_balance_sync_id")
                balance_sync_id = balance_id if isinstance(balance_id, str) else None
                summary = state.get("last_sync_telegram_summary")
                if not isinstance(summary, dict):
                    summary = state.get("last_sync_notice")
                if isinstance(outcome, str) and outcome in {
                    "success", "partial", "failed", "auth_required",
                }:
                    kind = (NotificationKind.SYNC_SUCCESS if outcome == "success"
                            else NotificationKind.SYNC_FAILED)
                    self._pending.append((
                        kind, telegram_sync_notice(
                            outcome, summary if isinstance(summary, dict) else None
                        ), run_id, balance_sync_id, outcome,
                    ))
            if self._authorized and not authorized:
                self._pending.append((NotificationKind.ACCESS_CLOSED, None, None, None, None))
        self._initialized = True
        self._run_id = run_id
        self._last_sync_outcome = outcome if isinstance(outcome, str) else None
        self._authorized = authorized

    def sync_state_changed(self) -> bool:
        return self.sync_run_id() in self._changed_sync_states

    def peek(self) -> NotificationKind | None:
        return self._pending[0][0] if self._pending else None

    def notice(self) -> str | None:
        return self._pending[0][1] if self._pending else None

    def sync_run_id(self) -> str | None:
        """Local run ID of the queued event; never a stored persistence run ID."""
        return self._pending[0][2] if self._pending else None

    def balance_sync_id(self) -> str | None:
        """Stored persistence run ID of the queued event, when the run was saved."""
        return self._pending[0][3] if self._pending else None

    def sync_outcome(self) -> str | None:
        return self._pending[0][4] if self._pending else None

    def acknowledge(self) -> None:
        if self._pending:
            run_id = self._pending[0][2]
            if run_id is not None:
                self._changed_sync_states.discard(run_id)
            self._pending.popleft()
            self._sequence += 1

    def dispatch_next(
        self,
        *,
        enabled: Callable[[NotificationKind], bool],
        available: Callable[[], bool],
        enqueue: Callable[[NotificationKind], bool],
        sync_enqueue: Callable[[NotificationKind, int], bool] | None = None,
    ) -> None:
        """Retain the event until the worker accepts it or the type is disabled."""
        kind = self.peek()
        if kind in {NotificationKind.SYNC_SUCCESS, NotificationKind.SYNC_FAILED} and sync_enqueue:
            accepted = sync_enqueue(kind, self._sequence)
            if accepted or not enabled(kind):
                self.acknowledge()
            return
        if kind is not None and (not enabled(kind) or (available() and enqueue(kind))):
            self.acknowledge()

    def reset(self) -> None:
        """Discard events intended for a previous owner."""
        self._pending.clear()
        self._sequence += 1
        self._initialized = False
        self._changed_sync_states.clear()
        self._last_sync_outcome = None

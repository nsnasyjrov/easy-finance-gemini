"""Thread-safe, privacy-limited adapters from Telegram to existing Desktop services."""

from __future__ import annotations

import threading
from dataclasses import replace
from typing import Protocol

from easy_finance.desktop.sync_scheduler import SchedulerSnapshot
from easy_finance.desktop.telegram.activity import TelegramActivityEvent
from easy_finance.desktop.telegram.handlers import OperationalSnapshot


class CoordinatorActivitySink(Protocol):
    def activity_record(
        self,
        event_type: str,
        source: str,
        status: str,
        *,
        reason: str | None = None,
        duration_ms: int | None = None,
    ) -> None: ...


class TelegramActivityJournalRecorder:
    """Adapt allowlisted events to the existing shared ActivityJournal."""

    def __init__(self, coordinator: CoordinatorActivitySink) -> None:
        self._coordinator = coordinator

    def record_telegram_event(self, event: TelegramActivityEvent) -> None:
        self._coordinator.activity_record(
            event.event_type.value,
            "telegram",
            event.status.value,
            reason=event.reason.value if event.reason is not None else None,
            duration_ms=event.duration_ms,
        )


class CachedOperationalStatusProvider:
    """Immutable snapshots for Telegram handlers; reads never touch Tk or services."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot = OperationalSnapshot(
            desktop_running=False,
            mcp_ready=None,
            access_state="LOCKED",
            access_remaining_seconds=None,
            last_sync_at=None,
            last_sync_outcome=None,
        )

    def snapshot(self) -> OperationalSnapshot:
        with self._lock:
            return self._snapshot

    def update(self, snapshot: OperationalSnapshot) -> None:
        with self._lock:
            self._snapshot = snapshot

    def update_scheduler(self, scheduler: SchedulerSnapshot) -> None:
        with self._lock:
            self._snapshot = replace(
                self._snapshot,
                scheduler_state=scheduler.state,
                scheduler_reason=scheduler.last_reason,
                scheduler_consecutive_failures=scheduler.consecutive_failures,
                sync_mode=scheduler.mode,
                sync_interval_seconds=scheduler.interval_seconds,
                sync_paused=scheduler.paused,
                next_sync_at=scheduler.next_scheduled_sync_at,
            )

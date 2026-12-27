"""Event-driven sync policy. This module never starts browser or network work itself."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import NamedTuple

from easy_finance.desktop.sync_coordinator import CoordinatorBusy, CoordinatorStateUnavailable

DEFAULT_SYNC_INTERVAL_SECONDS = 23 * 60
SYNC_INTERVAL_PRESETS = (900, 1800, 3600, 7200, 21600, 43200, 86400)


class SyncMode(StrEnum):
    SCHEDULED = "scheduled"
    HYBRID = "hybrid"
    ON_DEMAND = "on_demand"
    MANUAL = "manual"


class SchedulerStatus(NamedTuple):
    state: str
    reason: str | None = None


class SchedulerSnapshot(NamedTuple):
    state: str
    mode: SyncMode
    interval_seconds: int
    paused: bool
    next_scheduled_sync_at: datetime


class AutonomousSyncScheduler:
    def __init__(
        self,
        *,
        sync_action: Callable[[], bool | str],
        access_allowed: Callable[[], bool],
        mode: SyncMode = SyncMode.SCHEDULED,
        interval_seconds: int = DEFAULT_SYNC_INTERVAL_SECONDS,
        on_state: Callable[[SchedulerStatus], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if interval_seconds < 60:
            raise ValueError("sync interval must be at least 60 seconds")
        self.sync_action = sync_action
        self.access_allowed = access_allowed
        self.mode = mode
        self.interval_seconds = interval_seconds
        self.on_state = on_state or (lambda _state: None)
        self.clock = clock
        self.next_scheduled_sync_at = datetime.fromtimestamp(clock() + interval_seconds, UTC)
        self.state = "waiting"
        self._pending = False
        self._running = False
        self._closed = False
        self._paused = False
        # The access check may read a snapshot while run_due holds the lock.
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def configure(self, mode: SyncMode, interval_seconds: int) -> None:
        if interval_seconds < 60:
            raise ValueError("sync interval must be at least 60 seconds")
        with self._lock:
            self.mode, self.interval_seconds = mode, interval_seconds
            self.next_scheduled_sync_at = datetime.fromtimestamp(
                self.clock() + interval_seconds, UTC
            )
        self._wake.set()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = paused
            if not paused and self.state == "paused":
                self.state = "waiting"
        self._wake.set()

    def _emit(self, status: SchedulerStatus) -> None:
        try:
            self.on_state(status)
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            # A diagnostic write must not terminate the scheduling loop.
            return

    def wake(self) -> None:
        self._wake.set()

    def snapshot(self) -> SchedulerSnapshot:
        """Return a consistent, read-only view without starting any work."""
        with self._lock:
            return SchedulerSnapshot(
                self.state, self.mode, self.interval_seconds, self._paused,
                self.next_scheduled_sync_at,
            )

    def request_sync(self, *, clear_blocked: bool = False) -> bool:
        with self._lock:
            if (
                self.mode not in {SyncMode.HYBRID, SyncMode.ON_DEMAND}
                or self._closed or self._running or self._pending
                or self.state == "AUTH_REQUIRED"
                or (self.state == "blocked" and not clear_blocked)
            ):
                return False
            was_blocked = self.state == "blocked"
            if was_blocked:
                self.state = "idle"
            self._pending = True
        if was_blocked:
            self._emit(SchedulerStatus("idle"))
        self._wake.set()
        return True

    def run_due(self, *, now: float | None = None) -> None:
        current = self.clock() if now is None else now
        skipped: SchedulerStatus | None = None
        with self._lock:
            if self.state in {"blocked", "AUTH_REQUIRED"}:
                if self._pending:
                    self._pending = False
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        current + self.interval_seconds, UTC
                    )
                    skipped = SchedulerStatus(
                        self.state, "auth_required" if self.state == "AUTH_REQUIRED"
                        else "sync_blocked"
                    )
                else:
                    return
            elif self._paused:
                if current >= self.next_scheduled_sync_at.timestamp():
                    self.state = "paused"
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        current + self.interval_seconds, UTC
                    )
                    skipped = SchedulerStatus("paused", "user_paused")
                else:
                    return
            if skipped is not None:
                pass
            else:
                scheduled = self.mode in {SyncMode.SCHEDULED, SyncMode.HYBRID}
                due = scheduled and current >= self.next_scheduled_sync_at.timestamp()
                if due:
                    self._pending = True
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        current + self.interval_seconds, UTC
                    )
                if not self._pending or self._running or self._closed:
                    return
                try:
                    allowed = self.access_allowed()
                except CoordinatorBusy:
                    self.state = "waiting_access"
                    self._pending = True
                    skipped = SchedulerStatus(self.state, "coordinator_busy")
                except (CoordinatorStateUnavailable, OSError):
                    self.state = "waiting_access"
                    self._pending = True
                    skipped = SchedulerStatus(self.state, "state_unavailable")
                else:
                    if not allowed:
                        self.state = "waiting_access"
                        self._pending = True
                        skipped = SchedulerStatus(self.state, "local_access_required")
                    else:
                        if scheduled:
                            self.next_scheduled_sync_at = datetime.fromtimestamp(
                                current + self.interval_seconds, UTC
                            )
                        self._pending = False
                        self._running = True
                        self.state = "running"
        if skipped is not None:
            self._emit(skipped)
            return
        self._emit(SchedulerStatus(self.state))
        try:
            outcome = self.sync_action()
        except Exception:
            outcome = False
        with self._lock:
            self._running = False
            self.state = (
                "AUTH_REQUIRED"
                if self.state == "AUTH_REQUIRED" or outcome == "AUTH_REQUIRED"
                else "waiting" if outcome == "RETRY_LATER"
                else "idle" if outcome is True
                else "blocked"
            )
            if outcome == "RETRY_LATER" and self.state == "waiting":
                # Reuse the ordinary interval and retain the normal consent gate.
                self._pending = False
                self.next_scheduled_sync_at = datetime.fromtimestamp(
                    max(current, self.clock()) + self.interval_seconds, UTC
                )
        reason = (
            "sync_blocked" if self.state == "blocked" else
            "auth_required" if self.state == "AUTH_REQUIRED" else None
        )
        self._emit(SchedulerStatus(self.state, reason))

    def require_auth(self) -> None:
        with self._lock:
            self._pending = False
            self.state = "AUTH_REQUIRED"
        self._emit(SchedulerStatus(self.state))

    def clear_auth_required(self) -> None:
        with self._lock:
            if self.state == "AUTH_REQUIRED":
                self.state = "idle"
        self._emit(SchedulerStatus(self.state))

    def clear_blocked(self) -> bool:
        """Allow an explicit retry after a failed run, without scheduling a retry loop."""
        with self._lock:
            if self.state != "blocked" or self._running or self._closed:
                return False
            self.state = "idle"
        self._emit(SchedulerStatus("idle"))
        self._wake.set()
        return True

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._closed = False
        self._thread = threading.Thread(
            target=self._run, name="easy-finance-scheduler", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._closed:
            with self._lock:
                scheduled = self.mode in {SyncMode.SCHEDULED, SyncMode.HYBRID}
                timeout = (
                    1.0 if self.state == "waiting_access" and self._pending else
                    max(0.1, self.next_scheduled_sync_at.timestamp() - self.clock())
                    if scheduled else None
                )
            self._wake.wait(timeout)
            self._wake.clear()
            if self._closed:
                break
            # Re-anchor after sleep/wake; never replay missed intervals.
            now = self.clock()
            if now >= self.next_scheduled_sync_at.timestamp():
                self.request_scheduled()
            self.run_due(now=now)

    def request_scheduled(self) -> None:
        with self._lock:
            if self.mode in {SyncMode.SCHEDULED, SyncMode.HYBRID} and not self._closed:
                self._pending = True

    def close(self) -> None:
        self._closed = True
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2)


"""Event-driven sync policy. This module never starts browser or network work itself."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import NamedTuple

from easy_finance.auth.browser import is_app_firefox_profile_active
from easy_finance.desktop.sync_coordinator import CoordinatorBusy, CoordinatorStateUnavailable

DEFAULT_SYNC_INTERVAL_SECONDS = 23 * 60
SYNC_INTERVAL_PRESETS = (900, 1800, 3600, 7200, 21600, 43200, 86400)
RETRY_BACKOFF_SECONDS = (5 * 60, 15 * 60, 30 * 60)
DEGRADED_RETRY_INTERVAL_SECONDS = 60 * 60


class SyncMode(StrEnum):
    SCHEDULED = "scheduled"
    HYBRID = "hybrid"
    ON_DEMAND = "on_demand"
    MANUAL = "manual"


class SchedulerStatus(NamedTuple):
    state: str
    reason: str | None = None
    consecutive_failures: int = 0
    next_retry_at: datetime | None = None


class SchedulerSnapshot(NamedTuple):
    state: str
    mode: SyncMode
    interval_seconds: int
    paused: bool
    next_scheduled_sync_at: datetime
    consecutive_failures: int = 0
    last_reason: str | None = None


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
        self.consecutive_failures = 0
        self.last_failure_reason: str | None = None
        self.browser_close_blocked = False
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
                self.state,
                self.mode,
                self.interval_seconds,
                self._paused,
                self.next_scheduled_sync_at,
                self.consecutive_failures,
                self.last_failure_reason,
            )

    def _backoff_seconds_for(self, failure_count: int) -> tuple[int, bool]:
        """Return (delay_seconds, degraded_mode) for consecutive transient failures."""
        if failure_count <= len(RETRY_BACKOFF_SECONDS):
            return RETRY_BACKOFF_SECONDS[failure_count - 1], False
        return max(self.interval_seconds, DEGRADED_RETRY_INTERVAL_SECONDS), True

    def request_sync(self, *, clear_blocked: bool = False) -> bool:
        with self._lock:
            if (
                self.mode not in {SyncMode.HYBRID, SyncMode.ON_DEMAND}
                or self._closed or self._running or self._pending
                or self.state == "AUTH_REQUIRED"
                or self.browser_close_blocked
                or (self.state == "blocked" and not clear_blocked)
            ):
                return False
            was_blocked = self.state == "blocked"
            if was_blocked:
                self.state = "idle"
            self._pending = True
        if was_blocked:
            self._emit(SchedulerStatus("idle", consecutive_failures=self.consecutive_failures))
        self._wake.set()
        return True

    def run_due(self, *, now: float | None = None) -> None:
        current = self.clock() if now is None else now
        skipped: SchedulerStatus | None = None
        previous_state = "waiting"
        with self._lock:
            if self.state in {"blocked", "AUTH_REQUIRED"} or self.browser_close_blocked:
                if self._pending:
                    self._pending = False
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        current + self.interval_seconds, UTC
                    )
                    reason = (
                        "context_close_failed"
                        if self.browser_close_blocked
                        else "auth_required"
                        if self.state == "AUTH_REQUIRED"
                        else self.last_failure_reason or "sync_blocked"
                    )
                    skipped = SchedulerStatus(
                        self.state,
                        reason,
                        self.consecutive_failures,
                    )
                else:
                    return
            elif self._paused:
                if current >= self.next_scheduled_sync_at.timestamp():
                    self.state = "paused"
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        current + self.interval_seconds, UTC
                    )
                    skipped = SchedulerStatus(
                        "paused", "user_paused", self.consecutive_failures
                    )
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
                    skipped = SchedulerStatus(
                        self.state, "coordinator_busy", self.consecutive_failures
                    )
                except (CoordinatorStateUnavailable, OSError):
                    self.state = "waiting_access"
                    self._pending = True
                    skipped = SchedulerStatus(
                        self.state, "state_unavailable", self.consecutive_failures
                    )
                else:
                    if not allowed:
                        self.state = "waiting_access"
                        self._pending = True
                        skipped = SchedulerStatus(
                            self.state, "local_access_required", self.consecutive_failures
                        )
                    else:
                        if scheduled:
                            self.next_scheduled_sync_at = datetime.fromtimestamp(
                                current + self.interval_seconds, UTC
                            )
                        previous_state = self.state
                        self._pending = False
                        self._running = True
                        self.state = "running"
        if skipped is not None:
            self._emit(skipped)
            return
        self._emit(SchedulerStatus(self.state, consecutive_failures=self.consecutive_failures))
        try:
            outcome = self.sync_action()
        except Exception:
            outcome = False
        final_reason: str | None = None
        next_retry_at: datetime | None = None
        with self._lock:
            self._running = False
            finished_at = max(current, self.clock())
            if self.state == "AUTH_REQUIRED" or outcome == "AUTH_REQUIRED":
                self.state = "AUTH_REQUIRED"
                self.last_failure_reason = "auth_required"
                final_reason = "auth_required"
            elif outcome == "BROWSER_CLOSE_FAILED" or self.browser_close_blocked:
                self.browser_close_blocked = True
                self.state = "blocked"
                self.last_failure_reason = "context_close_failed"
                final_reason = "context_close_failed"
            elif outcome is True:
                self.state = "idle"
                self.consecutive_failures = 0
                self.last_failure_reason = None
            elif outcome == "SKIPPED":
                # A skipped run must not reset failure counters or leave degraded/retry state.
                self._pending = False
                self.state = (
                    previous_state
                    if previous_state in {"degraded", "waiting", "idle"}
                    else "waiting"
                )
                if self.next_scheduled_sync_at.timestamp() <= finished_at:
                    self.next_scheduled_sync_at = datetime.fromtimestamp(
                        finished_at + self.interval_seconds, UTC
                    )
                final_reason = self.last_failure_reason
            elif outcome == "RETRY_TRANSIENT" or (
                isinstance(outcome, str) and outcome.startswith("RETRY_TRANSIENT:")
            ):
                if isinstance(outcome, str) and ":" in outcome:
                    final_reason = outcome.split(":", 1)[1] or "browser_error"
                else:
                    final_reason = "browser_error"
                self.consecutive_failures += 1
                self.last_failure_reason = final_reason
                delay, degraded = self._backoff_seconds_for(self.consecutive_failures)
                self._pending = False
                next_retry_at = datetime.fromtimestamp(finished_at + delay, UTC)
                self.next_scheduled_sync_at = next_retry_at
                self.state = "degraded" if degraded else "waiting"
            elif outcome == "RETRY_LATER":
                self.state = "waiting"
                self._pending = False
                next_retry_at = datetime.fromtimestamp(
                    finished_at + self.interval_seconds, UTC
                )
                self.next_scheduled_sync_at = next_retry_at
            else:
                self.state = "blocked"
                self.consecutive_failures += 1
                self.last_failure_reason = (
                    outcome.split(":", 1)[1]
                    if isinstance(outcome, str) and outcome.startswith("BLOCKED:")
                    else "sync_blocked"
                )
                final_reason = self.last_failure_reason
            count = self.consecutive_failures
            current_state = self.state
        self._emit(SchedulerStatus(current_state, final_reason, count, next_retry_at))

    def require_auth(self) -> None:
        with self._lock:
            self._pending = False
            self.state = "AUTH_REQUIRED"
            self.last_failure_reason = "auth_required"
        self._emit(
            SchedulerStatus(
                self.state, "auth_required", self.consecutive_failures
            )
        )

    def clear_auth_required(self) -> None:
        with self._lock:
            if self.state == "AUTH_REQUIRED":
                self.state = "idle"
                self.last_failure_reason = None
        self._emit(SchedulerStatus(self.state, consecutive_failures=self.consecutive_failures))

    def mark_browser_close_failed(self) -> None:
        """Block any new browser context until the prior instance is confirmed closed."""
        with self._lock:
            self._pending = False
            self.browser_close_blocked = True
            self.state = "blocked"
            self.last_failure_reason = "context_close_failed"
        self._emit(
            SchedulerStatus(
                self.state, "context_close_failed", self.consecutive_failures
            )
        )

    def record_confirmed_success(self) -> None:
        """Close any recovery episode after a confirmed sync from any channel."""
        with self._lock:
            self.consecutive_failures = 0
            self.last_failure_reason = None
            if not self.browser_close_blocked:
                self.state = "idle"
            current_state = self.state
            reason = self.last_failure_reason
        self._emit(SchedulerStatus(current_state, reason, 0))

    def restore_barrier_state(
        self,
        *,
        browser_close_blocked: bool,
        scheduler_state: str | None = None,
        scheduler_reason: str | None = None,
        consecutive_failures: int = 0,
    ) -> None:
        """Restore persisted failure/barrier state on Desktop restart."""
        with self._lock:
            if isinstance(consecutive_failures, int) and consecutive_failures >= 0:
                self.consecutive_failures = consecutive_failures
            if browser_close_blocked:
                self.browser_close_blocked = True
                self._pending = False
                self.state = "blocked"
                self.last_failure_reason = "context_close_failed"
                return
            if scheduler_state == "AUTH_REQUIRED":
                self.state = "AUTH_REQUIRED"
                self.last_failure_reason = "auth_required"
            elif scheduler_state == "degraded":
                self.state = "degraded"
                self.last_failure_reason = scheduler_reason

    def confirm_browser_closed(
        self, *, verifier: Callable[[], bool] | None = None
    ) -> bool:
        """Release the browser-close barrier only after verifying the profile is idle."""
        checker = verifier or is_app_firefox_profile_active
        with self._lock:
            if not self.browser_close_blocked or self._running or self._closed:
                return False
            try:
                still_active = bool(checker())
            except Exception:
                still_active = True
            if still_active:
                return False
            self.browser_close_blocked = False
            if self.state == "blocked" and self.last_failure_reason == "context_close_failed":
                self.state = "idle"
                self.last_failure_reason = None
            current_state = self.state
            count = self.consecutive_failures
        self._emit(SchedulerStatus(current_state, consecutive_failures=count))
        self._wake.set()
        return True

    def clear_blocked(self) -> bool:
        """Allow an explicit retry after a failed run, without scheduling a retry loop."""
        with self._lock:
            if (
                self.state != "blocked"
                or self._running
                or self._closed
                or self.browser_close_blocked
            ):
                return False
            self.state = "idle"
            self.last_failure_reason = None
        self._emit(SchedulerStatus("idle", consecutive_failures=self.consecutive_failures))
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

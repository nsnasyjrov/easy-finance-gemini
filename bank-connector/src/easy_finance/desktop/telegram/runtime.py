"""Desktop-owned worker lifecycle and immutable Telegram health snapshots."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from easy_finance.desktop.telegram.activity import (
    ActivityRecorder,
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.policy import HEALTH_TTL_SECONDS


class TelegramState(StrEnum):
    DISABLED = "disabled"
    STOPPED = "stopped"
    STARTING = "starting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    FAILED = "failed"
    STOPPING = "stopping"
    STOP_FAILED = "stop_failed"


@dataclass(frozen=True)
class TelegramSnapshot:
    enabled: bool
    state: TelegramState
    worker_alive: bool
    last_success_at: datetime | None
    owner_bound: bool
    reason: str | None = None

    def is_healthy(
        self,
        *,
        now: datetime | None = None,
        health_ttl: timedelta = timedelta(seconds=HEALTH_TTL_SECONDS),
    ) -> bool:
        current = now or datetime.now(UTC)
        age_seconds = (
            (current.astimezone(UTC) - self.last_success_at.astimezone(UTC)).total_seconds()
            if self.last_success_at is not None
            else None
        )
        return bool(
            self.enabled
            and self.worker_alive
            and self.state is TelegramState.CONNECTED
            and age_seconds is not None
            and 0 <= age_seconds <= health_ttl.total_seconds()
        )


class TokenLock(Protocol):
    def acquire(self, token: str) -> bool: ...

    def release(self) -> None: ...


Runner = Callable[
    [str, threading.Event, Callable[[TelegramState, datetime | None, str | None], None]],
    None,
]


class TelegramWorker:
    """One Desktop-owned non-daemon worker; a timed-out worker keeps its mutex."""

    def __init__(
        self,
        *,
        token_provider: Callable[[], str | None],
        runner: Runner,
        token_lock: TokenLock,
        enabled: bool = True,
        owner_bound: bool = False,
        activity_recorder: ActivityRecorder | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._runner = runner
        self._token_lock = token_lock
        self._enabled = enabled
        self._owner_bound = owner_bound
        self._activity_recorder = activity_recorder
        self._state = TelegramState.STOPPED if enabled else TelegramState.DISABLED
        self._reason: str | None = None
        self._last_success_at: datetime | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.RLock()

    def snapshot(self) -> TelegramSnapshot:
        with self._lock:
            alive = self._thread is not None and self._thread.is_alive()
            return TelegramSnapshot(
                enabled=self._enabled,
                state=self._state,
                worker_alive=alive,
                last_success_at=self._last_success_at,
                owner_bound=self._owner_bound,
                reason=self._reason,
            )

    def set_owner_bound(self, value: bool) -> None:
        with self._lock:
            self._owner_bound = bool(value)

    def set_enabled(self, value: bool) -> bool:
        with self._lock:
            self._enabled = bool(value)
            if not self._enabled and self._state is not TelegramState.STOP_FAILED:
                self._state = (
                    TelegramState.STOPPING
                    if self._thread and self._thread.is_alive()
                    else TelegramState.DISABLED
                )
                self._reason = None
        if not value:
            self.request_stop()
            return True
        return self.start()

    def start(self) -> bool:
        with self._lock:
            if not self._enabled:
                self._state = TelegramState.DISABLED
                return False
            if self._state is TelegramState.STOP_FAILED:
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            try:
                token = self._token_provider()
            except Exception:
                self._state = TelegramState.FAILED
                self._reason = "credential_store_unavailable"
                emit_telegram_event(
                    self._activity_recorder,
                    TelegramEventType.FAILED,
                    TelegramEventStatus.FAILED,
                    reason=TelegramEventReason.CREDENTIAL_STORE_UNAVAILABLE,
                )
                return False
            if not token:
                self._state = TelegramState.FAILED
                self._reason = "token_missing"
                emit_telegram_event(
                    self._activity_recorder,
                    TelegramEventType.FAILED,
                    TelegramEventStatus.FAILED,
                    reason=TelegramEventReason.TOKEN_MISSING,
                )
                return False
            self._stop = threading.Event()
            self._state = TelegramState.STARTING
            self._reason = None
            self._last_success_at = None
            self._thread = threading.Thread(
                target=self._run,
                args=(token, self._stop),
                name="EasyFinanceTelegramPolling",
                daemon=True,
            )
            try:
                self._thread.start()
            except Exception:
                self._thread = None
                self._state = TelegramState.FAILED
                self._reason = "worker_start_failed"
                emit_telegram_event(
                    self._activity_recorder,
                    TelegramEventType.FAILED,
                    TelegramEventStatus.FAILED,
                    reason=TelegramEventReason.WORKER_START_FAILED,
                )
                return False
            emit_telegram_event(
                self._activity_recorder,
                TelegramEventType.STARTED,
                TelegramEventStatus.STARTED,
            )
            return True

    def request_stop(self) -> None:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                if self._enabled and self._state not in {
                    TelegramState.STOP_FAILED, TelegramState.STOPPING,
                }:
                    self._state = TelegramState.STOPPED
                return
            if self._state is not TelegramState.STOP_FAILED:
                self._state = TelegramState.STOPPING
            self._stop.set()

    def wait(self, *, timeout: float = 5.0) -> bool:
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, timeout))
        return thread is None or not thread.is_alive()

    def stop(self, *, timeout: float = 5.0) -> bool:
        self.request_stop()
        if self.wait(timeout=timeout):
            with self._lock:
                if self._state is TelegramState.STOP_FAILED:
                    return False
                if self._enabled:
                    self._state = TelegramState.STOPPED
            return True
        with self._lock:
            self._state = TelegramState.STOP_FAILED
            self._reason = "shutdown_timeout"
        return False

    def restart(self, *, timeout: float = 5.0) -> bool:
        if not self.stop(timeout=timeout):
            return False
        return self.start()

    def _publish(
        self, state: TelegramState, last_success_at: datetime | None, reason: str | None
    ) -> None:
        with self._lock:
            if self._state is TelegramState.STOP_FAILED:
                return
            if self._state is TelegramState.STOPPING and state not in {
                TelegramState.STOPPING,
                TelegramState.STOPPED,
                TelegramState.DISABLED,
                TelegramState.FAILED,
                TelegramState.STOP_FAILED,
            }:
                return
            previous = (self._state, self._reason)
            self._state = state
            self._last_success_at = last_success_at
            self._reason = reason
        if previous == (state, reason):
            return
        event = _activity_event(state, reason)
        if event is not None:
            event_type, event_status = event
            emit_telegram_event(
                self._activity_recorder,
                event_type,
                event_status,
                reason=_activity_reason(reason),
            )

    def _run(self, token: str, stop: threading.Event) -> None:
        acquired = False
        try:
            try:
                acquired = self._token_lock.acquire(token)
            except Exception:
                self._publish(TelegramState.FAILED, None, "mutex_unavailable")
                return
            if not acquired:
                self._publish(TelegramState.FAILED, None, "polling_conflict")
                return
            self._runner(token, stop, self._publish)
            with self._lock:
                if self._state not in {TelegramState.FAILED, TelegramState.STOP_FAILED}:
                    next_state = (
                        TelegramState.DISABLED if not self._enabled
                        else TelegramState.STOPPED if stop.is_set()
                        else TelegramState.FAILED
                    )
                    reason = None if stop.is_set() else "polling_stopped"
                else:
                    next_state, reason = self._state, self._reason
            self._publish(next_state, self._last_success_at, reason)
        except Exception:
            self._publish(TelegramState.FAILED, self._last_success_at, "worker_error")
        finally:
            if acquired:
                self._token_lock.release()


def utc_now() -> datetime:
    return datetime.now(UTC)


def _activity_reason(reason: str | None) -> TelegramEventReason | None:
    try:
        return TelegramEventReason(reason) if reason is not None else None
    except ValueError:
        return None


def _activity_event(
    state: TelegramState, reason: str | None
) -> tuple[TelegramEventType, TelegramEventStatus] | None:
    if state is TelegramState.CONNECTED:
        return TelegramEventType.CONNECTED, TelegramEventStatus.SUCCESS
    if state is TelegramState.RECONNECTING:
        return TelegramEventType.RETRY, TelegramEventStatus.RETRYING
    if state is TelegramState.STOPPED:
        return TelegramEventType.STOPPED, TelegramEventStatus.STOPPED
    if state is TelegramState.STOPPING:
        return TelegramEventType.STOPPED, TelegramEventStatus.STOPPED
    if state in {TelegramState.FAILED, TelegramState.STOP_FAILED}:
        return TelegramEventType.FAILED, TelegramEventStatus.FAILED
    return None

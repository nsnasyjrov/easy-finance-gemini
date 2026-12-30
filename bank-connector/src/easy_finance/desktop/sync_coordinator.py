"""Local-only sync coordination. Expiry never starts a bank session by itself."""

from __future__ import annotations

import ctypes
import json
import math
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psutil

from easy_finance.auth.browser import is_app_firefox_profile_active
from easy_finance.auth.browser_diagnostics import safe_browser_diagnostic
from easy_finance.desktop.activity_journal import ActivityJournal
from easy_finance.desktop.bank_auth_notifications import (
    bank_auth_episode_id,
    update_bank_auth_episode,
)
from easy_finance.desktop.sync_classification import (
    ERROR_REASON_LABELS,
    SAFE_MCP_DECLINE_REASONS,
    SyncOutcomeCategory,
    classify_sync_result,
)
from easy_finance.desktop.sync_summary import sync_summary_data, telegram_summary_data
from easy_finance.storage.acquisition_journal import SAFE_VALIDATION_ERROR_CATEGORIES

DEFAULT_TTL_SECONDS = 300
DEFAULT_REQUEST_COOLDOWN_SECONDS = 300
AUTOMATIC_BANK_SYNC_ENABLED = True
_SAFE_ERROR_CODES = set(ERROR_REASON_LABELS)
_SAFE_STAGES = {
    "start_playwright", "launch_firefox_context", "install_network_guard",
    "open_sync_login", "open_bank_homepage", "automated_auth_and_navigation",
    "close_browser_context", "accounts", "operations", "authorization", "capture",
    "authorization_check", "authorization_form_detection", "credential_authentication",
    "manual_authorization", "accounts_navigation", "operations_navigation",
    "accounts_response_wait", "operations_response_wait",
}
_LIFECYCLE_VALUES = {
    "authorization_state": {
        "not_checked", "checking", "authenticated", "auth_required", "authentication_required",
        "pin_required", "session_expired", "additional_verification", "unknown",
    },
    "operations_navigation_state": {"not_started", "opening", "reached", "failed"},
    "operations_response_state": {
        "not_received", "received", "invalid", "timeout", "authorization_required",
    },
    "persistence_state": {"not_started", "saving", "saved", "failed"},
    "browser_session_state": {"not_started", "open", "closed", "close_failed"},
}
_LIFECYCLE_TIMESTAMPS = {
    "authorization_at", "operations_navigation_at", "operations_response_at",
    "persistence_at", "browser_session_closed_at",
}
_SAFE_STAGE_EVENTS = {
    "AUTHORIZED_UI_DETECTED", "OPERATIONS_NAVIGATION_STARTED",
    "OPERATIONS_ROUTE_REACHED", "OPERATIONS_RESPONSE_RECEIVED",
    "OPERATIONS_RESPONSE_VALIDATED", "SQLITE_COMMIT_COMPLETED",
    "BROWSER_CONTEXT_CLOSED",
}
_SAFE_STAGE_REASONS = {
    "authorization_not_confirmed", "navigation_failed", "route_not_reached",
    "response_timeout", "invalid_response", "sqlite_commit_failed",
    "context_close_failed", "bank_response_rejected",
}
_AUTH_DIAGNOSTIC_VALUES = {
    "event": {
        "check_started", "state_detected", "form_detected", "policy_selected",
        "provider_selected", "provider_result", "authorization_confirmed",
        "authorization_missing", "authorization_wait_started",
        "authorization_wait_finished", "check_finished",
    },
    "source": {"tray", "scheduled", "mcp", "local_cli"},
    "policy": {
        "bounded_interactive_wait", "existing_session_only", "bank_supported_quick_access",
    },
    "state": {
        "active_session", "pin_required", "session_expired", "authentication_required",
        "additional_verification", "unknown",
    },
    "form": {"signed_in", "login", "pin", "additional_check", "unknown"},
    "provider": {"manual_browser", "t_id_credential_manager"},
    "outcome": {
        "authenticated", "auth_required", "invalid_credentials", "not_confirmed",
        "provider_error", "not_invoked", "stabilized", "timeout",
    },
    "reason": {
        "authorization_timeout", "authorization_not_confirmed", "auth_required",
        "pin_required", "session_expired", "additional_verification_required",
        "unknown_authorization_state", "credential_missing", "provider_error",
        "invalid_credentials", "authentication_provider_error", "quick_login_form_not_detected",
        "t_id_credential_missing", "t_id_form_not_ready", "unexpected_auth_origin",
        "quick_login_form_mismatch", "credential_store_unavailable", "credential_invalid_format",
        "quick_login_form_not_ready", "quick_login_form_not_empty", "quick_login_cell_not_active",
        "quick_login_input_not_confirmed", "quick_login_next_cell_not_active",
        "authorization_policy_not_applicable",
    },
}
_SAFE_PERFORMANCE_KEYS = {"data_normalization", "sqlite_transaction"}


def _safe_validation_diagnostics(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {
        key: category
        for key in ("accounts", "operations")
        if isinstance((category := value.get(key)), str)
        and category in SAFE_VALIDATION_ERROR_CATEGORIES
    }


def _safe_browser_runtime(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key, allowed in (("engine", {"firefox"}), ("mode", {"headless", "headful"})):
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            result[key] = item
    for key in ("profile_ref", "executable_ref"):
        item = value.get(key)
        if isinstance(item, str) and len(item) == 16 and all(
            char in "0123456789abcdef" for char in item
        ):
            result[key] = item
    return result


def _safe_performance_timings(value: object) -> dict[str, float]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, float] = {}
    for key, timing in value.items():
        if (
            key in _SAFE_PERFORMANCE_KEYS
            and isinstance(timing, (int, float)) and not isinstance(timing, bool)
            and math.isfinite(timing) and timing >= 0
        ):
            result[key] = round(float(timing), 3)
    return result


def _safe_sync_lifecycle(value: object) -> dict[str, str | None]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str | None] = {}
    for key, allowed in _LIFECYCLE_VALUES.items():
        item = value.get(key)
        if isinstance(item, str) and item in allowed:
            result[key] = item
    for key in _LIFECYCLE_TIMESTAMPS:
        item = value.get(key)
        if isinstance(item, str):
            try:
                parsed = datetime.fromisoformat(item)
            except ValueError:
                continue
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                result[key] = parsed.astimezone(UTC).isoformat()
    return result


def _safe_stage_events(value: object) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        return []
    events: list[dict[str, str | None]] = []
    for event in value[-16:]:
        if not isinstance(event, dict):
            continue
        name = event.get("name")
        timestamp = event.get("timestamp")
        result = event.get("result")
        reason = event.get("reason")
        if (
            name not in _SAFE_STAGE_EVENTS
            or result not in {"success", "failed"}
            or not isinstance(timestamp, str)
        ):
            continue
        try:
            parsed = datetime.fromisoformat(timestamp)
        except ValueError:
            continue
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            continue
        events.append({
            "name": name,
            "timestamp": parsed.astimezone(UTC).isoformat(),
            "result": result,
            "reason": reason if reason in _SAFE_STAGE_REASONS else None,
        })
    return events


def _safe_authorization_diagnostics(
    value: object,
) -> list[dict[str, str | int | None]]:
    if not isinstance(value, list):
        return []
    events: list[dict[str, str | int | None]] = []
    for event in value[-32:]:
        if not isinstance(event, dict):
            continue
        clean: dict[str, str | int | None] = {
            field: item if isinstance(item, str) and item in allowed else None
            for field, allowed in _AUTH_DIAGNOSTIC_VALUES.items()
            if (item := event.get(field)) is not None
        }
        duration = event.get("duration_ms")
        clean["duration_ms"] = (
            duration if isinstance(duration, int) and not isinstance(duration, bool)
            and 0 <= duration <= 3_600_000 else None
        )
        if clean.get("event") is not None:
            events.append(clean)
    return events
_PROCESS_LOCK = threading.RLock()


class CoordinatorBusy(RuntimeError):
    pass


class CoordinatorStateUnavailable(RuntimeError):
    """Coordination state could not be trusted; callers must fail closed."""

    reason_code = "state_unavailable"


class LocalSyncCoordinator:
    def __init__(
        self,
        state_path: Path,
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        cooldown_seconds: int = DEFAULT_REQUEST_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 1 or cooldown_seconds < 1:
            raise ValueError("TTL and cooldown must be positive")
        self.state_path = state_path
        self.lock_path = state_path.with_suffix(state_path.suffix + ".lock")
        self.activity_path = state_path.with_name("activity-journal.sqlite3")
        self.activity: ActivityJournal | None = None
        self.ttl_seconds = ttl_seconds
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._monotonic_clock = monotonic_clock

    def set_access(
        self, owner_pid: int | None, expires_at: float | None, state: str,
        owner_created_at: float | None = None,
        monotonic_expires_at: float | None = None,
        indefinite: bool = False,
        access_id: str | None = None,
    ) -> dict[str, object]:
        with self._locked():
            data = self._read_unlocked()
            previous = {
                "state": data.get("access_state"), "access_id": data.get("access_id"),
                "expires_at": data.get("access_expires_at"),
            }
            data.update({"access_owner_pid": owner_pid, "access_owner_created_at": owner_created_at,
                         "access_expires_at": expires_at,
                         "access_monotonic_expires_at": monotonic_expires_at,
                         "access_indefinite": bool(indefinite),
                         "access_id": access_id,
                         "access_state": state})
            self._write_unlocked(data)
        return previous

    def get_access(self) -> dict[str, object]:
        with self._locked():
            data = self._read_unlocked()
        return {"owner_pid": data["access_owner_pid"],
                "owner_created_at": data["access_owner_created_at"],
                "expires_at": data["access_expires_at"],
                "monotonic_expires_at": data.get("access_monotonic_expires_at"),
                "indefinite": data.get("access_indefinite") is True,
                "access_id": data.get("access_id"),
                "state": data["access_state"]}

    def is_current_bank_auth_episode(self, episode: str) -> bool:
        """Check the persisted episode under the same lock used at completion."""
        if bank_auth_episode_id(episode) is None:
            return False
        try:
            with self._locked():
                return self._read_unlocked().get("bank_auth_episode") == episode
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            return False

    def transition_access(
        self, *, access_id: str, state: str, reason_code: str,
    ) -> bool:
        """Compare-and-set a grant transition so stale sync results cannot revoke a renewal."""
        with self._locked():
            data = self._read_unlocked()
            if data.get("access_id") != access_id or data.get("access_state") != "AUTHORIZED":
                return False
            previous_expiry = data.get("access_expires_at")
            data.update({
                "access_state": state, "access_owner_pid": None,
                "access_owner_created_at": None, "access_expires_at": None,
                "access_monotonic_expires_at": None, "access_indefinite": False,
            })
            run_id = data.get("current_run_id")
            self._write_unlocked(data)
        event_type = "access_expired" if state == "EXPIRED" else "access_revoked"
        self._record_access_event(
            event_type,
            "required" if state == "AUTH_REQUIRED" else state.lower(),
            reason_code, access_id=access_id,
            access_expires_at=(
                datetime.fromtimestamp(float(previous_expiry), UTC).isoformat()
                if isinstance(previous_expiry, (int, float))
                and not isinstance(previous_expiry, bool)
                else None
            ), run_id=run_id if isinstance(run_id, str) else None,
        )
        return True

    def record_access_event(
        self, event_type: str, status: str, reason_code: str, *,
        access_id: str | None = None, access_expires_at: str | None = None,
    ) -> None:
        try:
            with self._locked():
                state = self._read_unlocked()
                run_id = state.get("current_run_id")
        except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
            run_id = None
        self._record_access_event(
            event_type, status, reason_code, access_id=access_id,
            access_expires_at=access_expires_at,
            run_id=run_id if isinstance(run_id, str) else None,
        )

    def _record_access_event(
        self, event_type: str, status: str, reason_code: str, *,
        access_id: str | None, access_expires_at: str | None, run_id: str | None,
    ) -> None:
        from easy_finance.build_info import get_build_info

        self._record_activity(
            event_type, "system", status, run_id=run_id, reason=reason_code,
            build_id=get_build_info().build_id, access_id=access_id,
            access_expires_at=access_expires_at,
        )

    def set_scheduler(
        self,
        state: str,
        next_run_at: float | None,
        reason: str | None = None,
        *,
        consecutive_failures: int = 0,
    ) -> None:
        safe_states = {
            "waiting", "waiting_access", "running", "idle", "blocked", "degraded", "paused",
            "AUTH_REQUIRED",
        }
        if state not in safe_states:
            state = "waiting"
        with self._locked():
            data = self._read_unlocked()
            safe_reasons = set(ERROR_REASON_LABELS) | {
                "sync_blocked", "auth_required", "user_paused", "local_access_required",
                "coordinator_busy", "state_unavailable", "context_close_failed",
            }
            data.update({
                "scheduler_state": state,
                "scheduler_reason": reason if reason in safe_reasons else None,
                "scheduler_consecutive_failures": (
                    consecutive_failures
                    if isinstance(consecutive_failures, int)
                    and not isinstance(consecutive_failures, bool)
                    and consecutive_failures >= 0
                    else 0
                ),
                "next_scheduled_sync_epoch": next_run_at,
            })
            self._write_unlocked(data)

    def set_resource_metrics(
        self, *, peak_ram_mb: float, average_cpu_percent: float, peak_process_count: int
    ) -> None:
        with self._locked():
            data = self._read_unlocked()
            data.update({
                "last_sync_peak_ram_mb": max(0.0, peak_ram_mb),
                "last_sync_average_cpu_percent": max(0.0, average_cpu_percent),
                "last_sync_peak_process_count": max(0, peak_process_count),
            })
            self._write_unlocked(data)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with _PROCESS_LOCK:
            try:
                descriptor = os.open(
                    self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
            except FileExistsError:
                try:
                    stale = time.time() - self.lock_path.stat().st_mtime > 30
                except OSError:
                    stale = False
                if stale:
                    self.lock_path.unlink(missing_ok=True)
                    descriptor = os.open(
                        self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                    )
                else:
                    raise CoordinatorBusy("sync coordinator is busy") from None
            try:
                os.close(descriptor)
                yield
            finally:
                self.lock_path.unlink(missing_ok=True)

    def _read_unlocked(self) -> dict[str, object]:
        try:
            with self.state_path.open(encoding="utf-8") as stream:
                value = json.load(stream)
        except FileNotFoundError:
            return _empty_state()
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordinatorStateUnavailable("coordination state unreadable") from exc
        if not isinstance(value, dict):
            raise CoordinatorStateUnavailable("coordination state has invalid structure")
        # State contains only bounded coordination metadata. Unknown keys are discarded.
        defaults = _empty_state()
        return {key: value.get(key, default) for key, default in defaults.items()}

    def _write_unlocked(self, state: dict[str, object]) -> None:
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        with temporary.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(state, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.state_path)

    def status(self, *, last_sync_at: datetime | None) -> dict[str, object]:
        with self._locked():
            state = self._read_unlocked()
            changed = self._reconcile_abandoned_session(state)
            expired_request = self._expire_pending_request(state)
            abandoned_source = state.get("request_source")
            abandoned_run = state.get("current_run_id")
            abandoned_request = state.get("request_id")
            if changed or expired_request:
                self._write_unlocked(state)
        if changed:
            source = abandoned_source if isinstance(abandoned_source, str) else "system"
            safe_source = (
                "mcp" if source in {"mcp", "mcp_approved_locally"}
                else source if source in {"scheduled", "local_cli", "tray"} else "system"
            )
            self._record_activity(
                "session_abandoned", safe_source, "abandoned",
                request_id=(
                    abandoned_request if source == "mcp_approved_locally"
                    and isinstance(abandoned_request, str) else None
                ),
                run_id=abandoned_run if isinstance(abandoned_run, str) else None,
                reason="session_owner_exited",
            )
        if expired_request:
            self._record_activity(
                "refresh_rejected", "mcp", "rejected",
                request_id=expired_request, reason="request_expired",
            )
        now = datetime.fromtimestamp(self._clock(), UTC)
        age = int((now - last_sync_at.astimezone(UTC)).total_seconds()) if last_sync_at else None
        started = _as_timestamp(state.get("sync_started_at"))
        duration = (
            max(0.0, now.timestamp() - started)
            if bool(state.get("in_progress")) and started is not None
            else state.get("sync_duration_seconds")
        )
        state.update({
            "data_age_seconds": age,
            "ttl_seconds": self.ttl_seconds,
            "refresh_due": age is None or age > self.ttl_seconds,
            "sync_duration_seconds": duration,
            "manual_authorization_required": bool(state["manual_authorization_required"]),
            "automatic_bank_sync_enabled": AUTOMATIC_BANK_SYNC_ENABLED,
        })
        return state

    def request_from_mcp(self, *, locally_enabled: bool) -> dict[str, object]:
        if not locally_enabled:
            self._record_activity(
                "refresh_rejected", "mcp", "rejected", reason="local_permission_disabled"
            )
            return {
                "accepted": False, "state": "local_permission_disabled", "request_id": None
            }
        now = self._clock()
        rejected_state: str | None = None
        rejected_request_id: str | None = None
        with self._locked():
            state = self._read_unlocked()
            if self._reconcile_abandoned_session(state):
                self._write_unlocked(state)
            if bool(state.get("browser_close_blocked")):
                rejected_state = "context_close_failed"
                rejected_request_id = None
                request_id = None
            elif bool(state["in_progress"]):
                rejected_state = "already_running"
                rejected_request_id = None
                request_id = None
            elif bool(state["pending_mcp_request"]):
                rejected_state = "awaiting_local_confirmation"
                rejected_request_id = None
                request_id = None
            else:
                last_request = _as_timestamp(state.get("last_request_at"))
                if last_request is not None and now - last_request < self.cooldown_seconds:
                    rejected_state = "rate_limited"
                    request_id = None
                else:
                    request_id = str(uuid4())
                    state.update({
                        "pending_mcp_request": True,
                        "request_id": request_id,
                        "request_created_at": datetime.fromtimestamp(now, UTC).isoformat(),
                        "request_source": "mcp",
                        "last_request_at": now,
                        "sync_state": "awaiting_local_confirmation",
                        "request_state": "awaiting_local_confirmation",
                        "request_completed_at": None,
                    })
                    self._write_unlocked(state)
        if rejected_state is not None:
            reason = (
                "context_close_failed" if rejected_state == "context_close_failed" else
                "already_running" if rejected_state == "already_running" else
                "request_pending" if rejected_state == "awaiting_local_confirmation" else
                "rate_limited"
            )
            self._record_activity(
                "refresh_rejected", "mcp", "rejected", request_id=rejected_request_id,
                reason=reason,
            )
            return {
                "accepted": False, "state": rejected_state,
                "request_id": rejected_request_id,
            }
        assert request_id is not None
        self._record_activity(
            "refresh_requested", "mcp", "accepted", request_id=request_id,
            reason="awaiting_local_confirmation",
        )
        return {
            "accepted": True,
            "state": "awaiting_local_confirmation",
            "automatic_bank_sync_enabled": AUTOMATIC_BANK_SYNC_ENABLED,
            "request_id": request_id,
        }

    def refresh_status(self, request_id: str) -> dict[str, object]:
        """Return the correlated state of one locally-created refresh request."""
        if not request_id or len(request_id) > 64:
            return {"request_id": request_id, "state": "unavailable"}
        look_up_history = False
        with self._locked():
            state = self._read_unlocked()
            changed = self._reconcile_abandoned_session(state)
            expired_request = self._expire_pending_request(state)
            if changed or expired_request:
                self._write_unlocked(state)
            if state.get("request_id") != request_id:
                result: dict[str, object] | None = None
                look_up_history = True
            else:
                result = {
                    "request_id": request_id,
                    "state": state.get("request_state", "unavailable"),
                    "created_at": state.get("request_created_at"),
                    "completed_at": state.get("request_completed_at"),
                    "run_id": state.get("current_run_id"),
                }
        if expired_request:
            self._record_activity(
                "refresh_rejected", "mcp", "rejected",
                request_id=expired_request, reason="request_expired",
            )
        if look_up_history:
            result = self._request_status_from_journal(request_id)
        return result or {"request_id": request_id, "state": "unavailable"}

    def _request_status_from_journal(self, request_id: str) -> dict[str, object] | None:
        try:
            if self.activity is None:
                self.activity = ActivityJournal(self.activity_path)
            return self.activity.request_status(request_id)
        except (OSError, sqlite3.Error, ValueError):
            return None

    def record_mcp_handler(self, *, tool_name: str, succeeded: bool) -> None:
        self._record_activity(
            "mcp_handler_completed", "mcp", "completed" if succeeded else "failed",
            reason="handler_success" if succeeded else "handler_error",
            action=tool_name,
        )

    def activity_record(
        self,
        event_type: str,
        source: str,
        status: str,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        reason: str | None = None,
        action: str | None = None,
        duration_ms: int | None = None,
        build_id: str | None = None,
        access_id: str | None = None,
        access_expires_at: str | None = None,
    ) -> None:
        self._record_activity(
            event_type, source, status, request_id=request_id, run_id=run_id,
            reason=reason, action=action, duration_ms=duration_ms, build_id=build_id,
            access_id=access_id, access_expires_at=access_expires_at,
        )

    def activity_events(
        self, *, limit: int | None = 100, source: str | None = None, status: str | None = None
    ) -> list[dict[str, str | int | None]]:
        try:
            if self.activity is None:
                self.activity = ActivityJournal(self.activity_path)
            return self.activity.list_events(limit=limit, source=source, status=status)
        except (OSError, sqlite3.Error, ValueError):
            return []

    def _record_activity(
        self,
        event_type: str,
        source: str,
        status: str,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        reason: str | None = None,
        action: str | None = None,
        duration_ms: int | None = None,
        build_id: str | None = None,
        access_id: str | None = None,
        access_expires_at: str | None = None,
    ) -> None:
        try:
            if self.activity is None:
                self.activity = ActivityJournal(self.activity_path)
            self.activity.record(
                event_type, source, status, request_id=request_id, run_id=run_id,
                reason=reason, action=action, duration_ms=duration_ms,
                build_id=build_id, access_id=access_id,
                access_expires_at=access_expires_at,
            )
        except (OSError, sqlite3.Error, ValueError):
            # The journal is diagnostic only and must never block sync coordination.
            return

    def begin_cli_browser_session(self) -> bool:
        """Serialize existing CLI browser commands with desktop refresh requests."""
        with self._locked():
            state = self._read_unlocked()
            if self._reconcile_abandoned_session(state):
                self._write_unlocked(state)
            if bool(state.get("browser_close_blocked")):
                return False
            if bool(state["in_progress"]) or bool(state["pending_mcp_request"]):
                return False
            state.update({
                "in_progress": True,
                "owner_pid": os.getpid(),
                "request_source": "local_cli",
                "sync_state": "running",
                "credential_entry_in_progress": False,
                "credential_entry_run_id": None,
                "credential_entry_confirmed_run_id": None,
                "last_attempt_at": datetime.fromtimestamp(self._clock(), UTC).isoformat(),
                "sync_started_at": datetime.fromtimestamp(self._clock(), UTC).isoformat(),
                "sync_duration_seconds": None,
                "current_run_id": str(uuid4()),
            })
            self._write_unlocked(state)
        self._record_activity("sync_started", "local_cli", "started")
        return True

    def mark_credential_entry_started(self, *, run_id: str | None = None) -> bool:
        """Persist that automated credential entry has begun for the active run (fail-closed)."""
        with self._locked():
            state = self._read_unlocked()
            current_run = state.get("current_run_id")
            if (
                not bool(state.get("in_progress"))
                or not isinstance(current_run, str)
                or not current_run
            ):
                raise CoordinatorStateUnavailable(
                    "cannot persist credential entry guard without an active sync run"
                )
            if run_id is not None and run_id != current_run:
                raise CoordinatorStateUnavailable(
                    "cannot persist credential entry guard for a mismatched sync run"
                )
            state["credential_entry_in_progress"] = True
            state["credential_entry_run_id"] = current_run
            state["credential_entry_confirmed_run_id"] = None
            self._write_unlocked(state)
            return True

    def mark_credential_entry_confirmed(self, *, run_id: str | None = None) -> bool:
        """Persist confirmed bank authorization bound to the active run ID."""
        with self._locked():
            state = self._read_unlocked()
            current_run = state.get("current_run_id")
            if (
                not bool(state.get("in_progress"))
                or not isinstance(current_run, str)
                or not current_run
            ):
                return False
            if run_id is not None and run_id != current_run:
                return False
            state["credential_entry_in_progress"] = False
            state["credential_entry_confirmed_run_id"] = current_run
            self._write_unlocked(state)
            return True

    def set_access_control_enabled(self, enabled: bool) -> None:
        """Serialize policy changes with the final permission check at run start."""
        from easy_finance.desktop.settings import DesktopSettings

        with self._locked():
            settings = DesktopSettings(self.state_path.with_name("desktop-settings.json"))
            if settings.access_control_enabled() == enabled:
                return
            state = self._read_unlocked()
            state.update({
                "access_state": "LOCKED", "access_id": None, "access_owner_pid": None,
                "access_owner_created_at": None, "access_expires_at": None,
                "access_monotonic_expires_at": None, "access_indefinite": False,
            })
            self._write_unlocked(state)
            settings.set_access_control_enabled(enabled)

    def _access_control_enabled(self) -> bool:
        from easy_finance.desktop.settings import DesktopSettings

        return DesktopSettings(
            self.state_path.with_name("desktop-settings.json")
        ).access_control_enabled()

    def is_credential_reentry_blocked(self) -> bool:
        """Read the current credential-reentry guard under the coordinator lock."""
        with self._locked():
            state = self._read_unlocked()
            return bool(state.get("credential_reentry_blocked"))

    def verify_and_clear_browser_close_barrier(
        self,
        *,
        profile_active: Callable[[], bool] | None = None,
        force_verify: bool = False,
    ) -> bool:
        """Clear the shared browser-close barrier only after verifying the profile is idle."""
        checker = profile_active or is_app_firefox_profile_active
        cleared = False
        with self._locked():
            state = self._read_unlocked()
            persisted_blocked = bool(state.get("browser_close_blocked"))
            if not persisted_blocked and not force_verify:
                return True
            try:
                still_active = bool(checker())
            except Exception:
                still_active = True
            if still_active:
                if not persisted_blocked:
                    state["browser_close_blocked"] = True
                    state["scheduler_state"] = "blocked"
                    state["scheduler_reason"] = "context_close_failed"
                    self._write_unlocked(state)
                return False
            if persisted_blocked:
                state["browser_close_blocked"] = False
                if (
                    state.get("scheduler_state") == "blocked"
                    and state.get("scheduler_reason") == "context_close_failed"
                ):
                    state["scheduler_state"] = "idle"
                    state["scheduler_reason"] = None
                self._write_unlocked(state)
                cleared = True
        if cleared:
            self._record_activity(
                "browser_barrier_cleared", "system", "success", reason="context_closed_verified"
            )
        return True

    def begin_scheduled_refresh(self, *, expected_access_id: str | None = None) -> bool:
        """Start a permitted scheduled run without consuming the MCP/manual cooldown."""
        with self._locked():
            state = self._read_unlocked()
            if self._reconcile_abandoned_session(state):
                self._write_unlocked(state)
            if bool(state.get("browser_close_blocked")):
                return False
            if self._access_control_enabled() and not self._has_current_access(
                state, expected_access_id or ""
            ):
                return False
            if bool(state["in_progress"]) or bool(state["pending_mcp_request"]):
                return False
            now = self._clock()
            state.update({
                "in_progress": True,
                "owner_pid": os.getpid(),
                "request_source": "scheduled",
                "sync_state": "running",
                "credential_entry_in_progress": False,
                "credential_entry_run_id": None,
                "credential_entry_confirmed_run_id": None,
                "last_attempt_at": datetime.fromtimestamp(now, UTC).isoformat(),
                "sync_started_at": datetime.fromtimestamp(now, UTC).isoformat(),
                "sync_duration_seconds": None,
                "current_run_id": str(uuid4()),
            })
            self._write_unlocked(state)
        self._record_activity("sync_started", "scheduled", "started")
        return True

    def begin_manual_refresh(
        self, *, approve_mcp_request: bool = False,
        expected_access_id: str | None = None,
    ) -> bool:
        now = self._clock()
        with self._locked():
            state = self._read_unlocked()
            if self._reconcile_abandoned_session(state):
                self._write_unlocked(state)
            if bool(state.get("browser_close_blocked")):
                return False
            if (approve_mcp_request or expected_access_id is not None) and (
                self._access_control_enabled()
                and not self._has_current_access(state, expected_access_id or "")
            ):
                return False
            pending = bool(state["pending_mcp_request"])
            if bool(state["in_progress"]):
                return False
            if pending and not approve_mcp_request:
                return False
            if approve_mcp_request and not pending:
                return False
            if not pending:
                last_request = _as_timestamp(state.get("last_request_at"))
                if last_request is not None and now - last_request < self.cooldown_seconds:
                    return False
            run_id = str(uuid4())
            state.update({
                "in_progress": True,
                "owner_pid": os.getpid(),
                "pending_mcp_request": False,
                "request_source": "mcp_approved_locally" if pending else "tray",
                "last_request_at": now,
                "sync_state": "running",
                "credential_entry_in_progress": False,
                "credential_entry_run_id": None,
                "credential_entry_confirmed_run_id": None,
                "last_attempt_at": datetime.fromtimestamp(now, UTC).isoformat(),
                "sync_started_at": datetime.fromtimestamp(now, UTC).isoformat(),
                "sync_duration_seconds": None,
                "current_run_id": run_id,
                "request_state": "running" if pending else state.get("request_state"),
            })
            self._write_unlocked(state)
            request_id = state.get("request_id") if pending else None
        source = "mcp" if pending else "tray"
        if not pending:
            self._record_activity(
                "refresh_requested", "tray", "accepted", run_id=run_id,
                reason="refresh_accepted",
            )
        self._record_activity(
            "sync_started", source, "started",
            request_id=request_id if isinstance(request_id, str) else None,
            run_id=run_id,
        )
        return True

    def _has_current_access(
        self, state: dict[str, object], expected_access_id: str,
    ) -> bool:
        """Validate the exact local grant while holding the same lock used to start a run."""
        if (
            not expected_access_id
            or state.get("access_state") not in {"AUTHORIZED", "GRANTED"}
            or state.get("access_id") != expected_access_id
        ):
            return False
        owner_pid = state.get("access_owner_pid")
        owner_created_at = state.get("access_owner_created_at")
        if (
            not isinstance(owner_pid, int)
            or isinstance(owner_pid, bool)
            or owner_pid != os.getpid()
            or not isinstance(owner_created_at, (int, float))
            or isinstance(owner_created_at, bool)
            or _process_start_time(os.getpid()) != owner_created_at
        ):
            return False
        if state.get("access_indefinite") is True:
            return (
                state.get("access_expires_at") is None
                and state.get("access_monotonic_expires_at") is None
            )
        expires_at = state.get("access_expires_at")
        monotonic_expires_at = state.get("access_monotonic_expires_at")
        return (
            isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool)
            and isinstance(monotonic_expires_at, (int, float))
            and not isinstance(monotonic_expires_at, bool)
            and expires_at > self._clock()
            and monotonic_expires_at > self._monotonic_clock()
        )

    def decline_mcp_request(self, *, reason: str = "user_declined") -> None:
        safe_reason = reason if reason in SAFE_MCP_DECLINE_REASONS else "user_declined"
        request_id: str | None = None
        declined = False
        with self._locked():
            state = self._read_unlocked()
            if bool(state["pending_mcp_request"]):
                value = state.get("request_id")
                request_id = value if isinstance(value, str) else None
                state.update({
                    "pending_mcp_request": False,
                    "sync_state": "declined_locally",
                    "request_state": "declined_locally",
                    "request_completed_at": datetime.fromtimestamp(self._clock(), UTC).isoformat(),
                })
                self._write_unlocked(state)
                declined = True
        if declined:
            self._record_activity(
                "refresh_rejected", "mcp", "rejected",
                request_id=request_id, reason=safe_reason,
            )

    def finish_manual_refresh(
        self, result: dict[str, object] | None, *, failed: bool = False
    ) -> None:
        with self._locked():
            state = self._read_unlocked()
            reason = str(result.get("stop_reason", "")) if result else ""
            code_value = result.get("last_error_code") if result else None
            code = (
                code_value
                if isinstance(code_value, str) and code_value in _SAFE_ERROR_CODES
                else None
            )
            stage_value = result.get("last_error_stage") if result else None
            stage = (
                stage_value
                if isinstance(stage_value, str) and stage_value in _SAFE_STAGES
                else None
            )
            result_status = result.get("status") if result else None
            failed_requested = failed
            # A committed partial capture remains usable even if collection stopped.
            failed = result_status == "failed" or (failed and result_status != "partial")
            classification = classify_sync_result(result, failed=failed_requested)
            needs_auth = (
                classification.category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED
            )
            completed_at = self._clock()
            started_at = _as_timestamp(state.get("sync_started_at"))
            duration_seconds = (
                max(0.0, completed_at - started_at) if started_at is not None else None
            )
            source_value = state.get("request_source")
            sync_source = (
                "mcp" if source_value == "mcp_approved_locally"
                else source_value if isinstance(source_value, str)
                and source_value in {"scheduled", "tray", "local_cli"} else "system"
            )
            state.update({
                "in_progress": False,
                "owner_pid": None,
                "pending_mcp_request": False,
                "sync_state": "failed" if failed else "completed",
                "last_sync_completed_at": datetime.fromtimestamp(completed_at, UTC).isoformat(),
                "last_sync_run_id": state.get("current_run_id"),
                "sync_duration_seconds": duration_seconds,
                "last_error_code": code,
                "last_error_stage": stage,
                "last_sync_source": sync_source,
                "manual_authorization_required": needs_auth,
                "last_sync_browser_runtime": _safe_browser_runtime(
                    result.get("browser_runtime") if result else None
                ),
                "last_sync_browser_diagnostic": safe_browser_diagnostic(
                    result.get("browser_diagnostic") if result else None
                ),
                "last_sync_validation_diagnostics": _safe_validation_diagnostics(
                    result.get("validation_diagnostics") if result else None
                ),
                "last_sync_lifecycle": _safe_sync_lifecycle(
                    result.get("sync_lifecycle") if result else None
                ),
                "last_sync_stage_events": _safe_stage_events(
                    result.get("stage_events") if result else None
                ),
                "last_sync_authorization_diagnostics": _safe_authorization_diagnostics(
                    result.get("authorization_diagnostics") if result else None
                ),
                "last_sync_build_info": _safe_build_info(
                    result.get("runtime_build") if result else None
                ),
                "last_sync_performance_timings_ms": _safe_performance_timings(
                    result.get("performance_timings_ms") if result else None
                ),
            })
            request_status = (
                "auth_required" if needs_auth else
                "failed" if failed else
                "partial" if result_status == "partial" else "success"
            )
            update_bank_auth_episode(
                state, result, failed=failed_requested or result_status == "failed"
            )
            current_run = state.get("current_run_id")
            entry_in_progress = bool(state.get("credential_entry_in_progress"))
            entry_run_id = state.get("credential_entry_run_id")
            confirmed_run_id = state.get("credential_entry_confirmed_run_id")
            entry_started_this_run = bool(
                entry_in_progress
                or (
                    isinstance(current_run, str)
                    and bool(current_run)
                    and entry_run_id == current_run
                )
            )
            entry_confirmed_this_run = bool(
                isinstance(current_run, str)
                and bool(current_run)
                and confirmed_run_id == current_run
                and not entry_in_progress
            )
            state["credential_entry_in_progress"] = False
            state["credential_entry_run_id"] = None
            state["credential_entry_confirmed_run_id"] = None
            state["last_sync_outcome"] = request_status
            if classification.browser_close_failed:
                state["browser_close_blocked"] = True
                state["scheduler_state"] = "blocked"
                state["scheduler_reason"] = "context_close_failed"
            if classification.category in {
                SyncOutcomeCategory.SUCCESS,
                SyncOutcomeCategory.PARTIAL,
            }:
                state["credential_reentry_blocked"] = False
            elif classification.category is SyncOutcomeCategory.AUTH_ACTION_REQUIRED:
                if (
                    entry_started_this_run
                    or classification.credential_entry_unconfirmed
                    or reason in {"invalid_credentials", "additional_verification_required"}
                ):
                    state["credential_reentry_blocked"] = True
            elif (
                classification.credential_entry_unconfirmed
                or entry_in_progress
                or (entry_started_this_run and not entry_confirmed_this_run)
            ):
                state["credential_reentry_blocked"] = True
            bank_sync_id = result.get("bank_sync_id") if result else None
            try:
                state["last_balance_sync_id"] = (
                    str(UUID(bank_sync_id)) if isinstance(bank_sync_id, str) else None
                )
            except ValueError:
                state["last_balance_sync_id"] = None
            state["last_sync_notice"] = (
                sync_summary_data(result) if request_status in {"partial", "failed"} else None
            )
            state["last_sync_telegram_summary"] = telegram_summary_data(result, request_status)
            if state.get("request_source") == "mcp_approved_locally":
                state.update({
                    "request_state": request_status,
                    "request_completed_at": datetime.fromtimestamp(completed_at, UTC).isoformat(),
                })
            self._write_unlocked(state)
            source_value = state.get("request_source")
            is_mcp_request = source_value == "mcp_approved_locally"
            source = "mcp" if is_mcp_request else (
                source_value if isinstance(source_value, str)
                and source_value in {"scheduled", "tray", "local_cli"} else "system"
            )
            request_id_value = state.get("request_id")
            run_id_value = state.get("current_run_id")
            request_id = (
                request_id_value if is_mcp_request and isinstance(request_id_value, str) else None
            )
            run_id = run_id_value if isinstance(run_id_value, str) else None
        event_type = "auth_required" if needs_auth else (
            "sync_failed" if failed else "sync_partial" if request_status == "partial"
            else "sync_completed"
        )
        reason = (
            "bank_auth_required" if needs_auth else "refresh_failed" if failed else
            "refresh_partial" if request_status == "partial" else "refresh_completed"
        )
        self._record_activity(
            event_type, str(source), "required" if needs_auth else request_status,
            request_id=request_id, run_id=run_id, reason=reason,
            duration_ms=round(duration_seconds * 1000) if duration_seconds is not None else None,
        )
        browser_diagnostic = safe_browser_diagnostic(
            result.get("browser_diagnostic") if result else None
        )
        navigation_error = browser_diagnostic.get("navigation_error")
        if failed and navigation_error:
            self._record_activity(
                "sync_browser_diagnostic", str(source), "failed", run_id=run_id,
                reason=f"navigation_{navigation_error}",
            )
        validation_diagnostics = _safe_validation_diagnostics(
            result.get("validation_diagnostics") if result else None
        )
        ops_validation_error = validation_diagnostics.get("operations")
        if ops_validation_error:
            self._record_activity(
                "sync_validation_diagnostic", str(source), "failed", run_id=run_id,
                reason=f"validation_{ops_validation_error}",
            )
        counts = result.get("account_rejection_counts") if result else None
        if isinstance(counts, dict) and type(counts.get("missing_currency")) is int:
            if counts["missing_currency"] > 0:
                self._record_activity(
                    "telegram_balance_data_incomplete", str(source), "partial",
                    run_id=run_id, reason="balance_missing_currency",
                )

    @staticmethod
    def _reconcile_abandoned_session(state: dict[str, object]) -> bool:
        if not bool(state.get("in_progress")):
            return False
        pid = state.get("owner_pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or _process_exists(pid):
            return False
        was_entering_credentials = bool(state.get("credential_entry_in_progress"))
        state.update({
            "in_progress": False,
            "owner_pid": None,
            "pending_mcp_request": False,
            "credential_entry_in_progress": False,
            "credential_entry_run_id": None,
            "credential_entry_confirmed_run_id": None,
            "sync_state": "abandoned_after_process_exit",
            "request_state": "abandoned_after_process_exit",
            "request_completed_at": datetime.now(UTC).isoformat(),
        })
        if was_entering_credentials:
            state["credential_reentry_blocked"] = True
        return True

    def _expire_pending_request(self, state: dict[str, object]) -> str | None:
        if not bool(state.get("pending_mcp_request")):
            return None
        created = _as_timestamp(state.get("request_created_at"))
        now = self._clock()
        if created is None or now - created <= self.ttl_seconds:
            return None
        request_id = state.get("request_id")
        state.update({
            "pending_mcp_request": False,
            "sync_state": "request_expired",
            "request_state": "request_expired",
            "request_completed_at": datetime.fromtimestamp(now, UTC).isoformat(),
        })
        return request_id if isinstance(request_id, str) else None


def _empty_state() -> dict[str, object]:
    return {
        "sync_state": "idle",
        "in_progress": False,
        "owner_pid": None,
        "pending_mcp_request": False,
        "request_id": None,
        "request_created_at": None,
        "request_source": None,
        "request_state": "unavailable",
        "request_completed_at": None,
        "current_run_id": None,
        "last_request_at": None,
        "last_sync_completed_at": None,
        "last_sync_run_id": None,
        "last_balance_sync_id": None,
        "last_attempt_at": None,
        "last_sync_source": None,
        "last_sync_outcome": None,
        "last_sync_notice": None,
        "last_sync_telegram_summary": None,
        "sync_started_at": None,
        "sync_duration_seconds": None,
        "last_error_code": None,
        "last_error_stage": None,
        "manual_authorization_required": False,
        "credential_entry_in_progress": False,
        "credential_entry_run_id": None,
        "credential_entry_confirmed_run_id": None,
        "credential_reentry_blocked": False,
        "browser_close_blocked": False,
        "bank_auth_episode": None,
        "access_owner_pid": None,
        "access_owner_created_at": None,
        "access_expires_at": None,
        "access_monotonic_expires_at": None,
        "access_indefinite": False,
        "access_id": None,
        "access_state": "LOCKED",
        "scheduler_state": "stopped",
        "scheduler_reason": None,
        "scheduler_consecutive_failures": 0,
        "next_scheduled_sync_epoch": None,
        "last_sync_peak_ram_mb": None,
        "last_sync_average_cpu_percent": None,
        "last_sync_peak_process_count": None,
        "last_sync_browser_runtime": {},
        "last_sync_browser_diagnostic": {},
        "last_sync_validation_diagnostics": {},
        "last_sync_lifecycle": {},
        "last_sync_stage_events": [],
        "last_sync_authorization_diagnostics": [],
        "last_sync_build_info": {},
        "last_sync_performance_timings_ms": {},
    }


def _as_timestamp(value: object) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


def _safe_build_info(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for key in ("package_version", "source_version", "build_id", "source_hash"):
        item = value.get(key)
        if isinstance(item, str) and len(item) <= 100 and item.isprintable():
            result[key] = item
    return result


def _process_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            kernel.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_start_time(pid: int) -> float | None:
    try:
        return float(psutil.Process(pid).create_time())
    except psutil.Error:
        return None

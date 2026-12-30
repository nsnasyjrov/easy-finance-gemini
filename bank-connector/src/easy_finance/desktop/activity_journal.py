"""Bounded local activity journal containing only allowlisted metadata."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from easy_finance.auth.browser_diagnostics import NAVIGATION_CATEGORIES
from easy_finance.storage.acquisition_journal import SAFE_VALIDATION_ERROR_CATEGORIES

_EVENT_TYPES = {
    "mcp_region_blocked", "mcp_connection_checked",
    "refresh_requested", "refresh_rejected", "sync_started", "sync_completed",
    "sync_partial", "sync_failed", "auth_required", "session_abandoned",
    "scheduled_skipped", "mcp_handler_completed", "access_granted", "access_renewed",
    "access_expired", "access_revoked", "access_reset", "access_error",
    "telegram_bank_auth_sent", "telegram_bank_auth_failed",
    "telegram_notification_sent", "telegram_notification_failed",
    "telegram_sync_notification",
    "telegram_balance_data_incomplete",
    "sync_browser_diagnostic", "sync_validation_diagnostic", "browser_barrier_cleared",
    "telegram_started", "telegram_connected", "telegram_retry", "telegram_stopped",
    "telegram_failed", "telegram_owner_denied", "telegram_pairing_requested",
    "telegram_pairing_accepted", "telegram_pairing_rejected",
}
_SOURCES = {"tray", "scheduled", "local_cli", "mcp", "system", "telegram"}
_STATUSES = {
    "accepted", "rejected", "started", "success", "partial", "failed",
    "required", "abandoned", "skipped", "completed", "expired", "revoked", "reset",
    "retrying", "stopped",
    "queued", "sent", "suppressed",
}
_ACTIONS = {
    "get_accounts", "get_balances", "get_transactions", "get_cashflow", "get_debts",
    "get_upcoming_payments", "get_balance_history", "get_financial_summary",
    "get_sync_status", "request_data_refresh", "get_refresh_status",
}
_REASONS = {
    "disabled", "quiet_hours", "access_unavailable", "worker_unavailable",
    "sync_failed_notification", "sync_success_notification",
    "unsupported_country_region_territory", "connection_check_succeeded",
    "connection_check_failed", "tunnel_stop_failed",
    "tunnel_not_owned", "tunnel_start_failed", "connection_check_cancelled",
    "control_plane_poll_timeout",
    "awaiting_local_confirmation", "local_permission_disabled",
    "sync_mode_does_not_allow_mcp_refresh", "already_running", "rate_limited",
    "user_paused", "local_access_required", "auth_required", "operations_saved",
    "refresh_completed", "refresh_partial", "refresh_failed", "bank_auth_required",
    "user_declined", "request_expired", "handler_success", "handler_error",
    "desktop_not_running", "sync_action_rejected",
    "sync_blocked", "context_close_failed", "context_closed_verified", "invalid_response",
    "request_pending",
    "session_owner_exited", "refresh_accepted", "user_approved", "user_extended",
    "user_revoked", "process_restarted", "grant_expired", "state_unavailable",
    "coordinator_busy", "invalid_state",
    "network_error", "server_error", "invalid_token", "polling_conflict",
    "telegram_api_error", "shutdown_error", "update_skipped",
    "shutdown_timeout", "token_missing", "credential_store_unavailable",
    "polling_stopped", "worker_error", "worker_start_failed", "mutex_unavailable",
    "owner_unbound", "challenge_invalid", "challenge_expired", "attempts_exhausted",
    "user_approval_required",
    "balance_missing_currency", "balance_missing_amount", "balance_unavailable",
    "priority_account_not_found", "priority_account_ambiguous", "priority_account_binding_invalid",
}
_REASONS.update(f"navigation_{category}" for category in NAVIGATION_CATEGORIES)
_REASONS.update(f"validation_{category}" for category in SAFE_VALIDATION_ERROR_CATEGORIES)
DEFAULT_RETENTION_SECONDS = 30 * 24 * 60 * 60
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_WRITE_LOCK = threading.Lock()


class ActivityJournal:
    """Cross-process-safe SQLite event journal. Failure is handled by callers as best effort."""

    def __init__(
        self,
        path: Path,
        *,
        retention_seconds: int = DEFAULT_RETENTION_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if retention_seconds < 1 or max_bytes < 16 * 1024:
            raise ValueError("retention and journal size limits are too small")
        self.path = path
        self.retention_seconds = retention_seconds
        self.max_bytes = max_bytes
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS activity_events (
                    event_id TEXT PRIMARY KEY,
                    occurred_at TEXT NOT NULL,
                    occurred_epoch REAL NOT NULL,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    action TEXT,
                    request_id TEXT,
                    run_id TEXT,
                    reason TEXT,
                    duration_ms INTEGER,
                    build_id TEXT,
                    access_id TEXT,
                    access_expires_at TEXT
                )"""
            )
            columns = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(activity_events)")
            }
            if "action" not in columns:
                connection.execute("ALTER TABLE activity_events ADD COLUMN action TEXT")
            if "duration_ms" not in columns:
                connection.execute("ALTER TABLE activity_events ADD COLUMN duration_ms INTEGER")
            for name in ("build_id", "access_id", "access_expires_at"):
                if name not in columns:
                    connection.execute(f"ALTER TABLE activity_events ADD COLUMN {name} TEXT")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_activity_occurred "
                "ON activity_events(occurred_epoch DESC)"
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=0.01)
        connection.execute("PRAGMA busy_timeout=10")
        return connection

    def record(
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
        **_ignored: object,
    ) -> str | None:
        if not _WRITE_LOCK.acquire(timeout=0.05):
            return None
        try:
            try:
                return self._record_unlocked(
                    event_type, source, status, request_id=request_id, run_id=run_id,
                    reason=reason, action=action, duration_ms=duration_ms,
                    build_id=build_id, access_id=access_id,
                    access_expires_at=access_expires_at,
                )
            except (OSError, sqlite3.Error):
                return None
        finally:
            _WRITE_LOCK.release()

    def _record_unlocked(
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
    ) -> str | None:
        if event_type not in _EVENT_TYPES or source not in _SOURCES or status not in _STATUSES:
            return None
        if event_type == "telegram_sync_notification":
            if source != "telegram" or status not in {"queued", "sent", "failed", "suppressed"}:
                return None
            allowed = {"disabled", "quiet_hours", "access_unavailable", "owner_unbound",
                       "worker_unavailable"}
            if status == "suppressed" and reason not in allowed:
                return None
            reason = reason if status == "suppressed" and reason in allowed else None
            request_id = run_id = action = build_id = access_id = access_expires_at = None
            duration_ms = None
        if reason not in _REASONS:
            reason = None
        now = self.clock()
        timestamp = datetime.fromtimestamp(now, UTC).isoformat()
        safe_request_id = request_id if _safe_id(request_id) else None
        safe_run_id = run_id if _safe_id(run_id) else None
        event_id = str(uuid4())
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """INSERT INTO activity_events (
                    event_id, occurred_at, occurred_epoch, event_type, source, status,
                    action, request_id, run_id, reason, duration_ms, build_id, access_id,
                    access_expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (event_id, timestamp, now, event_type, source, status,
                 action if action in _ACTIONS else None, safe_request_id, safe_run_id, reason,
                 duration_ms if isinstance(duration_ms, int) and not isinstance(duration_ms, bool)
                  and 0 <= duration_ms <= 3_600_000 else None,
                  _safe_text(build_id), _safe_id_value(access_id),
                  _safe_timestamp(access_expires_at)),
            )
            connection.execute(
                "DELETE FROM activity_events WHERE occurred_epoch < ?",
                (now - self.retention_seconds,),
            )
        self._enforce_size_limit()
        return event_id

    def _enforce_size_limit(self) -> None:
        with closing(self._connect()) as connection, connection:
            while _logical_size(connection) > self.max_bytes - 8192:
                deleted = connection.execute(
                    "DELETE FROM activity_events WHERE event_id = "
                    "(SELECT event_id FROM activity_events "
                    "ORDER BY occurred_epoch, event_id LIMIT 1)"
                ).rowcount
                if not deleted:
                    break
            connection.commit()
            if self.path.exists() and self.path.stat().st_size > self.max_bytes:
                connection.execute("VACUUM")
        managed_size = sum(
            sidecar.stat().st_size for sidecar in (
                self.path, self.path.with_name(self.path.name + "-journal"),
                self.path.with_name(self.path.name + "-wal"),
                self.path.with_name(self.path.name + "-shm"),
            ) if sidecar.exists()
        )
        while managed_size > self.max_bytes:
            with closing(self._connect()) as connection, connection:
                row = connection.execute("SELECT COUNT(*) FROM activity_events").fetchone()
                count = int(row[0]) if row else 0
                if count == 0:
                    break
                remove_count = max(1, count // 10)
                connection.execute(
                    "DELETE FROM activity_events WHERE event_id IN "
                    "(SELECT event_id FROM activity_events "
                    "ORDER BY occurred_epoch, event_id LIMIT ?)",
                    (remove_count,),
                )
                connection.commit()
                connection.execute("VACUUM")
            managed_size = self.path.stat().st_size
        if managed_size > self.max_bytes:
            # A schema floor above the configured cap is a configuration error, not a reason
            # to discard every event silently.
            raise sqlite3.DatabaseError("activity journal size cap is below SQLite schema floor")

    def list_events(
        self, *, limit: int | None = 100, source: str | None = None, status: str | None = None
    ) -> list[dict[str, str | int | None]]:
        bounded_limit = min(500, max(1, limit)) if limit is not None else None
        clauses: list[str] = []
        values: list[str | int] = []
        if source in _SOURCES:
            clauses.append("source = ?")
            values.append(source)
        if status in _STATUSES:
            clauses.append("status = ?")
            values.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(self._connect()) as connection:
            sql = (
                "SELECT event_id, occurred_at, event_type, source, status, action, request_id, "
                f"run_id, reason, duration_ms, build_id, access_id, access_expires_at "
                f"FROM activity_events {where} ORDER BY occurred_epoch DESC, event_id DESC"
            )
            if bounded_limit is not None:
                sql += " LIMIT ?"
                values.append(bounded_limit)
            rows = connection.execute(sql, values).fetchall()
        return [dict(zip(
            ("event_id", "occurred_at", "event_type", "source", "status", "action",
             "request_id", "run_id", "reason", "duration_ms", "build_id", "access_id",
             "access_expires_at"), row, strict=True
        )) for row in rows]

    def request_status(self, request_id: str) -> dict[str, object] | None:
        if not _safe_id(request_id):
            return None
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT occurred_at, event_type, status, run_id, reason FROM activity_events "
                "WHERE request_id = ? ORDER BY occurred_epoch, event_id",
                (request_id,),
            ).fetchall()
        if not rows:
            return None
        status_by_event = {
            "refresh_requested": "awaiting_local_confirmation",
            "sync_started": "running",
            "sync_completed": "success",
            "sync_partial": "partial",
            "sync_failed": "failed",
            "auth_required": "auth_required",
            "session_abandoned": "abandoned_after_process_exit",
        }
        current_state = "unavailable"
        completed_at: str | None = None
        run_id: str | None = None
        for occurred_at, event_type, _status, row_run_id, reason in rows:
            if event_type == "refresh_rejected":
                current_state = (
                    "request_expired" if reason == "request_expired" else "declined_locally"
                )
                completed_at = str(occurred_at)
            elif event_type in status_by_event:
                current_state = status_by_event[str(event_type)]
                if current_state not in {"awaiting_local_confirmation", "running"}:
                    completed_at = str(occurred_at)
            if row_run_id:
                run_id = str(row_run_id)
        return {
            "request_id": request_id,
            "state": current_state,
            "created_at": str(rows[0][0]),
            "completed_at": completed_at,
            "run_id": run_id,
        }


def _safe_id(value: str | None) -> bool:
    return bool(
        value and len(value) <= 64
        and all(char.isascii() and (char.isalnum() or char in "-_") for char in value)
    )


def _safe_id_value(value: str | None) -> str | None:
    return value if _safe_id(value) else None


def _safe_text(value: str | None) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 100:
        return None
    allowed = all(char.isascii() and (char.isalnum() or char in "._-") for char in value)
    return value if allowed else None


def _safe_timestamp(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat()


def _logical_size(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COALESCE(SUM(length(event_id)+length(occurred_at)+length(event_type)+"
        "length(source)+length(status)+length(COALESCE(action,''))+"
        "length(COALESCE(request_id,''))+"
        "length(COALESCE(run_id,''))+length(COALESCE(reason,''))+"
        "length(COALESCE(duration_ms,0))+64), 0) "
        "FROM activity_events"
    ).fetchone()
    return int(row[0])

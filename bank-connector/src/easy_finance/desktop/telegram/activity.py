"""Allowlisted Telegram activity records for the existing Activity Journal adapter."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class TelegramEventType(StrEnum):
    SYNC_NOTIFICATION = "telegram_sync_notification"
    NOTIFICATION_SENT = "telegram_notification_sent"
    NOTIFICATION_FAILED = "telegram_notification_failed"
    BANK_AUTH_SENT = "telegram_bank_auth_sent"
    BANK_AUTH_FAILED = "telegram_bank_auth_failed"
    STARTED = "telegram_started"
    CONNECTED = "telegram_connected"
    RETRY = "telegram_retry"
    STOPPED = "telegram_stopped"
    FAILED = "telegram_failed"
    OWNER_DENIED = "telegram_owner_denied"
    PAIRING_REQUESTED = "telegram_pairing_requested"
    PAIRING_ACCEPTED = "telegram_pairing_accepted"
    PAIRING_REJECTED = "telegram_pairing_rejected"


class TelegramEventStatus(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    SUPPRESSED = "suppressed"
    STARTED = "started"
    SUCCESS = "success"
    RETRYING = "retrying"
    STOPPED = "stopped"
    FAILED = "failed"
    REJECTED = "rejected"


class TelegramEventReason(StrEnum):
    DISABLED = "disabled"
    QUIET_HOURS = "quiet_hours"
    ACCESS_UNAVAILABLE = "access_unavailable"
    WORKER_UNAVAILABLE = "worker_unavailable"
    SYNC_FAILED_NOTIFICATION = "sync_failed_notification"
    SYNC_SUCCESS_NOTIFICATION = "sync_success_notification"
    NETWORK_ERROR = "network_error"
    SERVER_ERROR = "server_error"
    INVALID_TOKEN = "invalid_token"
    POLLING_CONFLICT = "polling_conflict"
    RATE_LIMITED = "rate_limited"
    TELEGRAM_API_ERROR = "telegram_api_error"
    HANDLER_ERROR = "handler_error"
    UPDATE_SKIPPED = "update_skipped"
    SHUTDOWN_ERROR = "shutdown_error"
    SHUTDOWN_TIMEOUT = "shutdown_timeout"
    TOKEN_MISSING = "token_missing"
    CREDENTIAL_STORE_UNAVAILABLE = "credential_store_unavailable"
    POLLING_STOPPED = "polling_stopped"
    WORKER_ERROR = "worker_error"
    WORKER_START_FAILED = "worker_start_failed"
    MUTEX_UNAVAILABLE = "mutex_unavailable"
    OWNER_UNBOUND = "owner_unbound"
    CHALLENGE_INVALID = "challenge_invalid"
    CHALLENGE_EXPIRED = "challenge_expired"
    ATTEMPTS_EXHAUSTED = "attempts_exhausted"
    USER_APPROVAL_REQUIRED = "user_approval_required"


@dataclass(frozen=True)
class TelegramActivityEvent:
    event_type: TelegramEventType
    status: TelegramEventStatus
    reason: TelegramEventReason | None = None
    duration_ms: int | None = None


class ActivityRecorder(Protocol):
    def record_telegram_event(self, event: TelegramActivityEvent) -> None: ...


def emit_telegram_event(
    recorder: ActivityRecorder | None,
    event_type: TelegramEventType,
    status: TelegramEventStatus,
    *,
    reason: TelegramEventReason | None = None,
    duration_ms: int | None = None,
) -> None:
    if recorder is None:
        return
    event = TelegramActivityEvent(
        event_type=event_type,
        status=status,
        reason=reason,
        duration_ms=(max(0, duration_ms) if duration_ms is not None else None),
    )
    try:
        recorder.record_telegram_event(event)
    except Exception:
        # Activity recording is best effort and cannot affect Telegram or Desktop lifecycle.
        return

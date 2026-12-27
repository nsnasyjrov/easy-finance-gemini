"""Volatile, locally granted permission to request a sync."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from easy_finance.desktop.sync_coordinator import (
    CoordinatorBusy,
    CoordinatorStateUnavailable,
    LocalSyncCoordinator,
    _process_exists,
    _process_start_time,
)

ACCESS_SECONDS = 24 * 60 * 60
MIN_ACCESS_SECONDS = 60 * 60
MAX_ACCESS_SECONDS = 7 * 24 * 60 * 60


class AccessState(StrEnum):
    LOCKED = "LOCKED"
    AUTHORIZED = "AUTHORIZED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    AUTH_REQUIRED = "AUTH_REQUIRED"


@dataclass(frozen=True)
class AccessStatus:
    state: AccessState
    pass_access_on: bool
    expires_at: datetime | None
    remaining_seconds: int
    indefinite: bool = False
    grant_id: str | None = None
    reason_code: str | None = None


def access_record_is_active(
    access: dict[str, object], *, monotonic_now: float,
    process_exists: Callable[[int], bool] = _process_exists,
    process_created_at: Callable[[int], float | None] = _process_start_time,
) -> bool:
    if access.get("state") not in {AccessState.AUTHORIZED.value, "GRANTED"}:
        return False
    owner = access.get("owner_pid")
    owner_created_at = access.get("owner_created_at")
    if (
        not isinstance(owner, int) or isinstance(owner, bool)
        or not process_exists(owner)
        or not isinstance(owner_created_at, (int, float))
        or isinstance(owner_created_at, bool)
        or process_created_at(owner) != owner_created_at
    ):
        return False
    if access.get("indefinite") is True:
        return access.get("expires_at") is None and access.get("monotonic_expires_at") is None
    expiry, monotonic_expiry = access.get("expires_at"), access.get("monotonic_expires_at")
    return (
        isinstance(expiry, (int, float)) and not isinstance(expiry, bool)
        and isinstance(monotonic_expiry, (int, float))
        and not isinstance(monotonic_expiry, bool)
        and monotonic_expiry > monotonic_now
    )


class AccessManager:
    def __init__(
        self,
        coordinator: LocalSyncCoordinator,
        *,
        owner_pid: int | None = None,
        clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
        process_exists: Callable[[int], bool] = _process_exists,
        process_created_at: Callable[[int], float | None] = _process_start_time,
        initialize: bool = False,
    ) -> None:
        self.coordinator = coordinator
        self.owner_pid = owner_pid if owner_pid is not None else os.getpid()
        self._clock = clock
        self._monotonic_clock = monotonic_clock
        self._process_exists = process_exists
        self._process_created_at = process_created_at
        self._state = AccessState.LOCKED
        self._last_error_reason: str | None = None
        if initialize:
            try:
                self.revoke(AccessState.LOCKED, reason_code="process_restarted")
            except (CoordinatorBusy, CoordinatorStateUnavailable, OSError):
                self.coordinator.record_access_event(
                    "access_error", "failed", "state_unavailable", access_id=None,
                    access_expires_at=None,
                )

    def grant(
        self, *, duration_seconds: int = ACCESS_SECONDS, indefinite: bool = False
    ) -> datetime | None:
        if indefinite and duration_seconds != ACCESS_SECONDS:
            raise ValueError("indefinite grant cannot also have a duration")
        if not indefinite and not MIN_ACCESS_SECONDS <= duration_seconds <= MAX_ACCESS_SECONDS:
            raise ValueError("access duration must be between one hour and seven days")
        expires = None if indefinite else self._clock() + duration_seconds
        monotonic_expires = (
            None if indefinite else self._monotonic_clock() + duration_seconds
        )
        access_id = str(uuid4())
        self._state = AccessState.AUTHORIZED
        previous = self.coordinator.set_access(
            self.owner_pid, expires, self._state.value,
            self._process_created_at(self.owner_pid), monotonic_expires, indefinite,
            access_id,
        )
        self.coordinator.record_access_event(
            "access_renewed" if previous.get("state") == AccessState.AUTHORIZED.value
            else "access_granted",
            "accepted", "user_extended" if previous.get("state") == AccessState.AUTHORIZED.value
            else "user_approved", access_id=access_id,
            access_expires_at=(
                datetime.fromtimestamp(expires, UTC).isoformat() if expires is not None else None
            ),
        )
        return datetime.fromtimestamp(expires, UTC) if expires is not None else None

    def revoke(
        self, state: AccessState = AccessState.REVOKED, *, reason_code: str | None = None,
        expected_grant_id: str | None = None,
    ) -> bool:
        if expected_grant_id is not None:
            changed = self.coordinator.transition_access(
                access_id=expected_grant_id, state=state.value,
                reason_code=reason_code or _reason_for_state(state),
            )
            if changed:
                self._state = state
            return changed
        self._state = state
        previous = self.coordinator.set_access(None, None, state.value, None)
        event_type = "access_reset" if state is AccessState.LOCKED else "access_revoked"
        self.coordinator.record_access_event(
            event_type, "reset" if state is AccessState.LOCKED else "revoked",
            reason_code or _reason_for_state(state),
            access_id=_access_id(previous.get("access_id")),
            access_expires_at=_expiry_text(previous.get("expires_at")),
        )
        return True

    def mark_auth_required(self, *, expected_grant_id: str | None = None) -> bool:
        return self.revoke(
            AccessState.AUTH_REQUIRED, reason_code="auth_required",
            expected_grant_id=expected_grant_id,
        )

    def status(self) -> AccessStatus:
        try:
            stored = self.coordinator.get_access()
        except CoordinatorBusy:
            self._record_error("coordinator_busy")
            return AccessStatus(
                AccessState.LOCKED, False, None, 0, reason_code="coordinator_busy"
            )
        except (CoordinatorStateUnavailable, OSError):
            self._record_error("state_unavailable")
            return AccessStatus(
                AccessState.LOCKED, False, None, 0, reason_code="state_unavailable"
            )
        state_value = stored["state"]
        if state_value == "GRANTED":
            state = AccessState.AUTHORIZED
        elif isinstance(state_value, str) and state_value in AccessState._value2member_map_:
            state = AccessState(state_value)
        else:
            self._record_error("invalid_state", _access_id(stored.get("access_id")))
            return AccessStatus(
                AccessState.LOCKED, False, None, 0,
                grant_id=_access_id(stored.get("access_id")), reason_code="invalid_state",
            )
        expires = stored["expires_at"]
        monotonic_expires = stored.get("monotonic_expires_at")
        indefinite = stored.get("indefinite") is True
        owner_pid = stored["owner_pid"]
        owner_created_at = stored["owner_created_at"]
        now = self._clock()
        if state is AccessState.AUTHORIZED:
            if (
                not isinstance(owner_pid, int)
                or owner_pid != self.owner_pid
                or not self._process_exists(owner_pid)
                or not isinstance(owner_created_at, (int, float))
                or self._process_created_at(owner_pid) != owner_created_at
            ):
                state = AccessState.LOCKED
            elif indefinite:
                if expires is not None or monotonic_expires is not None:
                    state = AccessState.LOCKED
                else:
                    self._last_error_reason = None
                    return AccessStatus(
                        state, True, None, 0, True,
                        grant_id=_access_id(stored.get("access_id")),
                    )
            else:
                monotonic_now = self._monotonic_clock()
                if (
                    not isinstance(expires, (int, float))
                    or isinstance(expires, bool)
                    or not isinstance(monotonic_expires, (int, float))
                    or isinstance(monotonic_expires, bool)
                ):
                    state = AccessState.LOCKED
                elif monotonic_expires <= monotonic_now:
                    state = AccessState.EXPIRED
                    access_id = _access_id(stored.get("access_id"))
                    if access_id is not None:
                        try:
                            transitioned = self.coordinator.transition_access(
                                access_id=access_id, state=AccessState.EXPIRED.value,
                                reason_code="grant_expired",
                            )
                        except CoordinatorBusy:
                            self._record_error("coordinator_busy", access_id)
                            return AccessStatus(
                                AccessState.LOCKED, False, None, 0,
                                grant_id=access_id, reason_code="coordinator_busy",
                            )
                        except (CoordinatorStateUnavailable, OSError):
                            self._record_error("state_unavailable", access_id)
                            return AccessStatus(
                                AccessState.LOCKED, False, None, 0,
                                grant_id=access_id, reason_code="state_unavailable",
                            )
                        if not transitioned:
                            return self.status()
                        self._state = AccessState.EXPIRED
                        self._last_error_reason = None
                        return AccessStatus(
                            AccessState.EXPIRED, False, datetime.fromtimestamp(expires, UTC),
                            0, grant_id=access_id,
                        )
                    else:
                        self._record_error("invalid_state")
                        return AccessStatus(
                            AccessState.LOCKED, False, None, 0,
                            reason_code="invalid_state",
                        )
                else:
                    remaining = monotonic_expires - monotonic_now
                    self._last_error_reason = None
                    return AccessStatus(
                        state, True, datetime.fromtimestamp(now + remaining, UTC),
                        max(0, int(remaining)), grant_id=_access_id(stored.get("access_id")),
                    )
        self._last_error_reason = None
        return AccessStatus(
            state, False, None, 0,
            grant_id=_access_id(stored.get("access_id")),
        )

    def _record_error(self, reason_code: str, access_id: str | None = None) -> None:
        if self._last_error_reason == reason_code:
            return
        self._last_error_reason = reason_code
        self.coordinator.record_access_event(
            "access_error", "failed", reason_code, access_id=access_id,
        )


def _access_id(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= 64 else None


def _reason_for_state(state: AccessState) -> str:
    return {
        AccessState.LOCKED: "process_restarted",
        AccessState.REVOKED: "user_revoked",
        AccessState.EXPIRED: "grant_expired",
        AccessState.AUTH_REQUIRED: "auth_required",
        AccessState.AUTHORIZED: "invalid_state",
    }[state]


def _expiry_text(value: object) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return datetime.fromtimestamp(float(value), UTC).isoformat()

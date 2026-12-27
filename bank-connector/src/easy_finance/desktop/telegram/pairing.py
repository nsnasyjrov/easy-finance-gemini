"""In-memory one-time owner pairing challenge with local confirmation."""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections.abc import Callable
from enum import StrEnum

PAIRING_TTL_SECONDS = 300
PAIRING_MAX_ATTEMPTS = 5
PAIRING_ISSUE_COOLDOWN_SECONDS = 30


class PairingResult(StrEnum):
    PENDING_LOCAL_APPROVAL = "pending_local_approval"
    INVALID = "invalid"
    EXPIRED = "expired"
    LOCKED = "locked"
    NOT_PRIVATE = "not_private"
    ALREADY_BOUND = "already_bound"


class PairingManager:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        code_factory: Callable[[], str] | None = None,
        persist_owner: Callable[[int | None, int | None], None] | None = None,
        owner_id: int | None = None,
        owner_bot_id: int | None = None,
        ttl_seconds: int = PAIRING_TTL_SECONDS,
        max_attempts: int = PAIRING_MAX_ATTEMPTS,
        issue_cooldown_seconds: int = PAIRING_ISSUE_COOLDOWN_SECONDS,
    ) -> None:
        self._clock = clock
        self._code_factory = code_factory or (lambda: secrets.token_urlsafe(16))
        self._persist_owner = persist_owner
        self._ttl_seconds = ttl_seconds
        self._max_attempts = max_attempts
        self._issue_cooldown_seconds = issue_cooldown_seconds
        valid_owner_id = (
            owner_id
            if isinstance(owner_id, int) and not isinstance(owner_id, bool) and owner_id > 0
            else None
        )
        self._owner_bot_id = (
            owner_bot_id
            if valid_owner_id is not None
            and isinstance(owner_bot_id, int)
            and not isinstance(owner_bot_id, bool)
            and owner_bot_id > 0
            else None
        )
        self._owner_id = valid_owner_id if self._owner_bot_id is not None else None
        self._challenge: str | None = None
        self._challenge_expires_at: float | None = None
        self._last_issued_at: float | None = None
        self._attempts = 0
        self._pending_user_id: int | None = None
        self._pending_bot_id: int | None = None
        self._pending_expires_at: float | None = None
        self._binding_persist_failed = False
        self._lock = threading.RLock()

    def __repr__(self) -> str:
        return f"PairingManager(owner_bound={self.owner_id is not None})"

    @property
    def owner_id(self) -> int | None:
        with self._lock:
            return self._owner_id

    @property
    def may_accept_claim(self) -> bool:
        with self._lock:
            self._expire_locked(self._clock())
            return (
                self._owner_id is None
                and self._challenge is not None
                and self._attempts < self._max_attempts
            )

    @property
    def pending_user_id(self) -> int | None:
        with self._lock:
            self._expire_locked(self._clock())
            return self._pending_user_id

    @property
    def pending_bot_id(self) -> int | None:
        with self._lock:
            self._expire_locked(self._clock())
            return self._pending_bot_id

    @property
    def owner_bot_id(self) -> int | None:
        with self._lock:
            return self._owner_bot_id

    @property
    def binding_persist_failed(self) -> bool:
        with self._lock:
            return self._binding_persist_failed

    def retry_binding_persistence(self) -> bool:
        with self._lock:
            if not self._binding_persist_failed or self._persist_owner is None:
                return not self._binding_persist_failed
            try:
                self._persist_owner(self._owner_id, self._owner_bot_id)
            except Exception:
                return False
            self._binding_persist_failed = False
            return True

    def owner_id_for_bot(self, bot_id: int | None) -> int | None:
        """Return the owner only for the bot identity approved in Desktop."""
        if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id < 1:
            return None
        with self._lock:
            self._expire_locked(self._clock())
            if self._owner_id is None or self._owner_bot_id == bot_id:
                return self._owner_id if self._owner_bot_id == bot_id else None
            self._owner_id = None
            self._owner_bot_id = None
            self._clear_challenge_locked()
            if self._persist_owner is not None:
                try:
                    self._persist_owner(None, None)
                    self._binding_persist_failed = False
                except Exception:
                    # The in-memory gate stays closed. A later Desktop tick retries
                    # persisting the invalidation; this never authorizes the new bot.
                    self._binding_persist_failed = True
            return None

    def snapshot(self) -> dict[str, int | bool | str | None]:
        with self._lock:
            self._expire_locked(self._clock())
            return {
                "owner_bound": self._owner_id is not None,
                "owner_bot_bound": self._owner_bot_id is not None,
                "pending_confirmation": self._pending_user_id is not None,
                "challenge_active": self._challenge is not None,
            }

    def issue(self) -> str | None:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            if (
                self._owner_id is not None
                or self._challenge is not None
                or self._pending_user_id is not None
            ):
                return None
            if (
                self._last_issued_at is not None
                and now - self._last_issued_at < self._issue_cooldown_seconds
            ):
                return None
            code = self._code_factory()
            if not isinstance(code, str) or len(code) < 20:
                raise ValueError("pairing code must contain at least 128 bits of entropy")
            self._challenge = code
            self._challenge_expires_at = now + self._ttl_seconds
            self._last_issued_at = now
            self._attempts = 0
            return code

    def claim(
        self, code: str, *, user_id: int, chat_id: int, chat_type: str,
        bot_id: int | None = None, sender_chat_id: int | None = None,
    ) -> PairingResult:
        from easy_finance.desktop.telegram.security import may_claim_pairing

        if not may_claim_pairing(
            chat_type=chat_type, chat_id=chat_id, user_id=user_id,
            sender_chat_id=sender_chat_id,
        ):
            return PairingResult.NOT_PRIVATE
        if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id < 1:
            return PairingResult.INVALID
        with self._lock:
            now = self._clock()
            if (
                self._challenge_expires_at is not None
                and now >= self._challenge_expires_at
            ):
                self._clear_challenge_locked()
                return PairingResult.EXPIRED
            self._expire_locked(now)
            if self._owner_id is not None:
                return PairingResult.ALREADY_BOUND
            if self._challenge is None:
                return PairingResult.INVALID
            if self._attempts >= self._max_attempts:
                return PairingResult.LOCKED
            if not isinstance(code, str) or not hmac.compare_digest(
                self._challenge.encode("utf-8"), code.encode("utf-8")
            ):
                self._attempts += 1
                if self._attempts >= self._max_attempts:
                    self._clear_challenge_locked()
                    return PairingResult.LOCKED
                return PairingResult.INVALID
            self._challenge = None
            self._challenge_expires_at = None
            self._attempts = self._max_attempts
            self._pending_user_id = user_id
            self._pending_bot_id = bot_id
            self._pending_expires_at = now + self._ttl_seconds
            return PairingResult.PENDING_LOCAL_APPROVAL

    def confirm(self, user_id: int) -> bool:
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
            return False
        with self._lock:
            self._expire_locked(self._clock())
            if (
                self._owner_id is not None
                or self._pending_user_id != user_id
                or self._pending_bot_id is None
            ):
                return False
            if self._persist_owner is not None:
                self._persist_owner(user_id, self._pending_bot_id)
            self._owner_id = user_id
            self._owner_bot_id = self._pending_bot_id
            self._binding_persist_failed = False
            self._pending_user_id = None
            self._pending_bot_id = None
            self._pending_expires_at = None
            return True

    def cancel(self) -> None:
        with self._lock:
            self._clear_challenge_locked()

    def unbind(self) -> None:
        with self._lock:
            if self._persist_owner is not None:
                self._persist_owner(None, None)
            self._clear_challenge_locked()
            self._owner_id = None
            self._owner_bot_id = None
            self._binding_persist_failed = False

    def on_restart(self) -> None:
        self.cancel()

    def on_token_rotation(self) -> None:
        self.cancel()

    def _expire_locked(self, now: float) -> None:
        if self._challenge_expires_at is not None and now >= self._challenge_expires_at:
            self._clear_challenge_locked()
        if self._pending_expires_at is not None and now >= self._pending_expires_at:
            self._pending_user_id = None
            self._pending_bot_id = None
            self._pending_expires_at = None

    def _clear_challenge_locked(self) -> None:
        self._challenge = None
        self._challenge_expires_at = None
        self._pending_user_id = None
        self._pending_bot_id = None
        self._pending_expires_at = None
        self._attempts = 0

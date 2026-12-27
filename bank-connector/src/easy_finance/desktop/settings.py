"""Non-secret desktop preferences stored separately from financial SQLite."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import InvalidOperation
from pathlib import Path
from typing import TextIO

from easy_finance.desktop.sync_scheduler import DEFAULT_SYNC_INTERVAL_SECONDS, SyncMode
from easy_finance.desktop.telegram.notifications import (
    DEFAULT_DISABLED,
    NotificationKind,
    valid_notification_preferences,
)

_ACCESS_DURATIONS = {
    "1_hour": 3600,
    "6_hours": 6 * 3600,
    "12_hours": 12 * 3600,
    "24_hours": 24 * 3600,
    "72_hours": 72 * 3600,
    "7_days": 7 * 24 * 3600,
    "custom": None,
    "indefinite": None,
}
_SETTINGS_LOCK = threading.RLock()
# Legacy credential names must never be copied into the preferences file.
_CREDENTIAL_FIELDS = frozenset({
    "control_plane_api_key", "tunnel_api_key", "telegram_bot_token",
    "local_test_credential", "authorized_external_credential", "tbank_quick_login",
})


@contextmanager
def _settings_file_lock(path: Path) -> Iterator[None]:
    """Serialize complete settings updates across processes using a stable lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt

            # Windows permits locking beyond EOF; never write to the lock file.
            deadline = time.monotonic() + 15
            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Desktop settings lock unavailable") from None
                    time.sleep(0.02)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


@contextmanager
def _atomic_settings_file(path: Path) -> Iterator[TextIO]:
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class DesktopSettings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = _SETTINGS_LOCK

    def access_control_enabled(self) -> bool:
        with self._lock:
            try:
                values = json.loads(self.path.read_text(encoding="utf-8"))
            except (FileNotFoundError, OSError, ValueError):
                return True
        if not isinstance(values, dict):
            return True
        return values.get("access_control_enabled", True) is not False

    def set_access_control_enabled(self, enabled: bool) -> None:
        self._set_values(access_control_enabled=bool(enabled))

    def allow_mcp_refresh_requests(self) -> bool:
        return self._load().get("allow_mcp_refresh_requests") is True

    def suspend_mcp_on_region_rejection(self) -> bool:
        return self._load().get("suspend_mcp_on_region_rejection") is not False

    def ttl_seconds(self) -> int:
        value = self._load().get("ttl_seconds", 300)
        if not isinstance(value, int) or isinstance(value, bool):
            return 300
        return min(86400, max(30, value))

    def sync_mode(self) -> SyncMode:
        try:
            return SyncMode(str(self._load().get("sync_mode", SyncMode.SCHEDULED.value)))
        except ValueError:
            return SyncMode.SCHEDULED

    def sync_interval_seconds(self) -> int:
        value = self._load().get("sync_interval_seconds", DEFAULT_SYNC_INTERVAL_SECONDS)
        if not isinstance(value, int) or isinstance(value, bool):
            return DEFAULT_SYNC_INTERVAL_SECONDS
        return min(86400, max(60, value))

    def automatic_sync_paused(self) -> bool:
        return self._load().get("automatic_sync_paused") is True

    def notifications_enabled(self) -> bool:
        return self._load().get("notifications_enabled") is not False

    def access_duration(self) -> str:
        value = self._load().get("access_duration", "24_hours")
        return value if isinstance(value, str) and value in _ACCESS_DURATIONS else "24_hours"

    def custom_access_hours(self) -> int:
        value = self._load().get("custom_access_hours", 24)
        if not isinstance(value, int) or isinstance(value, bool):
            return 24
        return min(168, max(1, value))

    def access_duration_seconds(self) -> int | None:
        duration = self.access_duration()
        if duration == "custom":
            return self.custom_access_hours() * 3600
        return _ACCESS_DURATIONS[duration]

    def access_expiry_notifications_enabled(self) -> bool:
        return self._load().get("access_expiry_notifications_enabled") is not False

    def telegram_enabled(self) -> bool:
        return self._load().get("telegram_enabled") is True

    def telegram_notification_enabled(self, kind: NotificationKind) -> bool:
        values = self._load().get("telegram_notifications")
        default = kind not in DEFAULT_DISABLED
        return values.get(kind.value, default) is True if isinstance(values, dict) else default

    def telegram_preferences(self) -> tuple[str, str, str, str]:
        values = self._load()
        prefs = tuple(
            str(values.get(k, default))
            for k, default in (
                ("telegram_threshold", "0"),
                ("telegram_quiet_start", ""),
                ("telegram_quiet_end", ""),
                ("telegram_timezone", "Europe/Moscow"),
            )
        )
        try:
            valid_notification_preferences(*prefs)
        except (ValueError, InvalidOperation, KeyError):
            return "0", "", "", "Europe/Moscow"
        return prefs[0], prefs[1], prefs[2], prefs[3]

    def set_telegram_preferences(self, threshold: str, start: str, end: str, timezone: str) -> None:
        try:
            valid_notification_preferences(threshold, start, end, timezone)
        except (InvalidOperation, KeyError) as error:
            raise ValueError("invalid notification preferences") from error
        self._set_values(
            telegram_threshold=threshold,
            telegram_quiet_start=start,
            telegram_quiet_end=end,
            telegram_timezone=timezone,
        )

    def set_telegram_notification_enabled(self, kind: NotificationKind, enabled: bool) -> None:
        with self._lock, _settings_file_lock(self.path):
            settings = self._load()
            current = settings.get("telegram_notifications", {})
            values = dict(current) if isinstance(current, dict) else {}
            values[kind.value] = bool(enabled)
            self._save({**settings, "telegram_notifications": values})

    def telegram_owner_binding(self) -> tuple[int, int] | None:
        with self._lock:
            values = self._load()
            owner_id, bot_id = values.get("telegram_owner_id"), values.get("telegram_owner_bot_id")
        if (
            isinstance(owner_id, int)
            and not isinstance(owner_id, bool)
            and owner_id > 0
            and isinstance(bot_id, int)
            and not isinstance(bot_id, bool)
            and bot_id > 0
        ):
            return owner_id, bot_id
        return None

    def telegram_priority_account_ids(self) -> dict[str, str]:
        values = self._load().get("telegram_priority_account_ids")
        if not isinstance(values, dict):
            return {}
        # Invalid nonempty bindings remain pinned and fail exact validation.
        return {
            key: value if isinstance(value, str) else "\0invalid"
            for key, value in values.items()
            if key in {"b", "k"} and value is not None and value != ""
        }

    def set_telegram_priority_account_ids(self, account_ids: dict[str, str]) -> None:
        if any(
            key not in {"b", "k"}
            or not isinstance(value, str)
            or not 1 <= len(value) <= 200
            or not value.isprintable()
            for key, value in account_ids.items()
        ):
            raise ValueError("invalid priority account identifiers")
        with self._lock, _settings_file_lock(self.path):
            values = self._load()
            raw = values.get("telegram_priority_account_ids")
            unknown = (
                {k: v for k, v in raw.items() if k not in {"b", "k"}}
                if isinstance(raw, dict) else {}
            )
            self._save({**values, "telegram_priority_account_ids": {**unknown, **account_ids}})

    def bind_telegram_priority_account(
        self, key: str, account_id: str, *, replace: bool = False,
    ) -> str:
        if (key not in {"b", "k"} or not account_id or len(account_id) > 200
                or not account_id.isprintable()):
            raise ValueError("invalid priority account identifier")
        with self._lock, _settings_file_lock(self.path):
            values = self._load()
            raw = values.get("telegram_priority_account_ids")
            bindings = dict(raw) if isinstance(raw, dict) else {}
            existing = bindings.get(key)
            if existing is not None and existing != "" and not replace:
                return existing if isinstance(existing, str) else "\0invalid"
            bindings[key] = account_id
            self._save({**values, "telegram_priority_account_ids": bindings})
            return account_id

    def set_telegram_enabled(self, enabled: bool) -> None:
        self._set_values(telegram_enabled=bool(enabled))

    def set_telegram_owner_binding(
        self,
        owner_id: int | None,
        bot_id: int | None,
    ) -> None:
        if (owner_id is None) != (bot_id is None):
            raise ValueError("owner and bot IDs must be saved or cleared together")
        if owner_id is not None and (
            not isinstance(owner_id, int)
            or isinstance(owner_id, bool)
            or owner_id < 1
            or not isinstance(bot_id, int)
            or isinstance(bot_id, bool)
            or bot_id < 1
        ):
            raise ValueError("owner and bot IDs must be positive integers")
        self._set_values(telegram_owner_id=owner_id, telegram_owner_bot_id=bot_id)

    def set_access_duration(self, duration: str, *, custom_hours: int = 24) -> None:
        if duration not in _ACCESS_DURATIONS:
            raise ValueError("unsupported access duration")
        if not isinstance(custom_hours, int) or isinstance(custom_hours, bool):
            raise ValueError("custom access duration must be an integer number of hours")
        if not 1 <= custom_hours <= 168:
            raise ValueError("custom access duration must be between 1 and 168 hours")
        self._set_values(access_duration=duration, custom_access_hours=custom_hours)

    def set_access_expiry_notifications_enabled(self, enabled: bool) -> None:
        self._set_values(access_expiry_notifications_enabled=bool(enabled))

    def set_sync(self, mode: SyncMode, interval_seconds: int) -> None:
        if not 60 <= interval_seconds <= 86400:
            raise ValueError("sync interval must be between 60 and 86400 seconds")
        self._set_values(sync_mode=mode.value, sync_interval_seconds=interval_seconds)

    def set_automatic_sync_paused(self, paused: bool) -> None:
        self._set_values(automatic_sync_paused=bool(paused))

    def set_notifications_enabled(self, enabled: bool) -> None:
        self._set_values(notifications_enabled=bool(enabled))

    def set_allow_mcp_refresh_requests(self, enabled: bool) -> None:
        self._set_values(allow_mcp_refresh_requests=bool(enabled))

    def set_ttl_seconds(self, seconds: int) -> None:
        if not 30 <= seconds <= 86400:
            raise ValueError("TTL must be between 30 and 86400 seconds")
        self._set_values(ttl_seconds=seconds)

    def update(
        self,
        *,
        allow_mcp_refresh_requests: bool,
        ttl_seconds: int,
        sync_mode: SyncMode,
        sync_interval_seconds: int,
        automatic_sync_paused: bool,
        notifications_enabled: bool,
        access_duration: str | None = None,
        custom_access_hours: int | None = None,
        access_expiry_notifications_enabled: bool | None = None,
        suspend_mcp_on_region_rejection: bool | None = None,
    ) -> None:
        """Validate the complete non-secret preference set before one atomic write."""
        if not 30 <= ttl_seconds <= 86400:
            raise ValueError("TTL must be between 30 and 86400 seconds")
        if not 60 <= sync_interval_seconds <= 86400:
            raise ValueError("sync interval must be between 60 and 86400 seconds")
        if not isinstance(sync_mode, SyncMode):
            raise ValueError("unsupported synchronization mode")
        if access_duration is not None and (
            not isinstance(access_duration, str) or access_duration not in _ACCESS_DURATIONS
        ):
            raise ValueError("unsupported access duration")
        if custom_access_hours is not None and (
            not isinstance(custom_access_hours, int)
            or isinstance(custom_access_hours, bool)
            or not 1 <= custom_access_hours <= 168
        ):
            raise ValueError("custom access duration must be between 1 and 168 hours")
        with self._lock, _settings_file_lock(self.path):
            values = {
                **self._load(),
                "suspend_mcp_on_region_rejection": (
                    suspend_mcp_on_region_rejection
                    if suspend_mcp_on_region_rejection is not None
                    else self.suspend_mcp_on_region_rejection()
                ),
                "allow_mcp_refresh_requests": bool(allow_mcp_refresh_requests),
                "ttl_seconds": ttl_seconds,
                "sync_mode": sync_mode.value,
                "sync_interval_seconds": sync_interval_seconds,
                "automatic_sync_paused": bool(automatic_sync_paused),
                "notifications_enabled": bool(notifications_enabled),
                "access_duration": access_duration or self.access_duration(),
                "custom_access_hours": (
                    custom_access_hours
                    if custom_access_hours is not None
                    else self.custom_access_hours()
                ),
                "access_expiry_notifications_enabled": (
                    access_expiry_notifications_enabled
                    if access_expiry_notifications_enabled is not None
                    else self.access_expiry_notifications_enabled()
                ),
            }
            self._save(values)

    def _set_values(self, **updates: object) -> None:
        with self._lock, _settings_file_lock(self.path):
            self._save({**self._load(), **updates})

    def _load(self) -> dict[str, object]:
        with self._lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            except (OSError, json.JSONDecodeError) as exc:
                raise OSError("Desktop settings are unavailable") from exc
        if not isinstance(value, dict):
            raise OSError("Desktop settings are invalid")
        return value

    def _save(self, values: dict[str, object]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            ttl = values.get("ttl_seconds", 300)
            if not isinstance(ttl, int) or isinstance(ttl, bool):
                ttl = 300
            ttl = min(86400, max(30, ttl))
            interval = values.get("sync_interval_seconds", DEFAULT_SYNC_INTERVAL_SECONDS)
            if not isinstance(interval, int) or isinstance(interval, bool):
                interval = DEFAULT_SYNC_INTERVAL_SECONDS
            interval = min(86400, max(60, interval))
            access_duration = values.get("access_duration", "24_hours")
            if not isinstance(access_duration, str) or access_duration not in _ACCESS_DURATIONS:
                access_duration = "24_hours"
            custom_hours = values.get("custom_access_hours", 24)
            if not isinstance(custom_hours, int) or isinstance(custom_hours, bool):
                custom_hours = 24
            custom_hours = min(168, max(1, custom_hours))
            owner_id, bot_id = values.get("telegram_owner_id"), values.get("telegram_owner_bot_id")
            valid_binding = (
                isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
                and isinstance(bot_id, int)
                and not isinstance(bot_id, bool)
                and bot_id > 0
            )
            notifications = values.get("telegram_notifications")
            notification_values = notifications if isinstance(notifications, dict) else {}
            priority_ids = values.get("telegram_priority_account_ids")
            priority_account_ids = priority_ids if isinstance(priority_ids, dict) else {}
            with _atomic_settings_file(self.path) as stream:
                json.dump(
                    {
                        **{key: value for key, value in values.items()
                           if key.casefold() not in _CREDENTIAL_FIELDS},
                        "access_control_enabled": values.get("access_control_enabled") is True,
                        "suspend_mcp_on_region_rejection": (
                            values.get("suspend_mcp_on_region_rejection") is not False
                        ),
                        "allow_mcp_refresh_requests": (
                            values.get("allow_mcp_refresh_requests") is True
                        ),
                        "ttl_seconds": ttl,
                        "sync_mode": values.get("sync_mode", SyncMode.SCHEDULED.value),
                        "sync_interval_seconds": interval,
                        "automatic_sync_paused": values.get("automatic_sync_paused") is True,
                        "notifications_enabled": values.get("notifications_enabled") is not False,
                        "access_duration": access_duration,
                        "custom_access_hours": custom_hours,
                        "access_expiry_notifications_enabled": (
                            values.get("access_expiry_notifications_enabled") is not False
                        ),
                        "telegram_enabled": values.get("telegram_enabled") is True,
                        "telegram_notifications": {
                            **notification_values,
                            **{kind.value: notification_values.get(
                                kind.value, kind not in DEFAULT_DISABLED
                            )
                            is True
                            for kind in NotificationKind}
                        },
                        "telegram_owner_id": owner_id if valid_binding else None,
                        "telegram_owner_bot_id": bot_id if valid_binding else None,
                        "telegram_priority_account_ids": priority_account_ids,
                        **{
                            key: values[key]
                            for key in (
                                "telegram_threshold",
                                "telegram_quiet_start",
                                "telegram_quiet_end",
                                "telegram_timezone",
                            )
                            if key in values
                        },
                    },
                    stream,
                )

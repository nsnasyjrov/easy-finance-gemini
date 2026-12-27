"""Non-secret desktop preferences stored separately from financial SQLite."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from easy_finance.desktop.sync_scheduler import DEFAULT_SYNC_INTERVAL_SECONDS, SyncMode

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


class DesktopSettings:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def allow_mcp_refresh_requests(self) -> bool:
        return self._load().get("allow_mcp_refresh_requests") is True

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

    def telegram_owner_binding(self) -> tuple[int, int] | None:
        with self._lock:
            values = self._load()
            owner_id, bot_id = values.get("telegram_owner_id"), values.get("telegram_owner_bot_id")
        if (
            isinstance(owner_id, int) and not isinstance(owner_id, bool) and owner_id > 0
            and isinstance(bot_id, int) and not isinstance(bot_id, bool) and bot_id > 0
        ):
            return owner_id, bot_id
        return None

    def set_telegram_enabled(self, enabled: bool) -> None:
        self._set_values(telegram_enabled=bool(enabled))

    def set_telegram_owner_binding(
        self, owner_id: int | None, bot_id: int | None,
    ) -> None:
        if (owner_id is None) != (bot_id is None):
            raise ValueError("owner and bot IDs must be saved or cleared together")
        if owner_id is not None and (
            not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id < 1
            or not isinstance(bot_id, int) or isinstance(bot_id, bool) or bot_id < 1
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
            not isinstance(custom_access_hours, int) or isinstance(custom_access_hours, bool)
            or not 1 <= custom_access_hours <= 168
        ):
            raise ValueError("custom access duration must be between 1 and 168 hours")
        with self._lock:
            values = {
                **self._load(),
                "allow_mcp_refresh_requests": bool(allow_mcp_refresh_requests),
                "ttl_seconds": ttl_seconds,
                "sync_mode": sync_mode.value,
                "sync_interval_seconds": sync_interval_seconds,
                "automatic_sync_paused": bool(automatic_sync_paused),
                "notifications_enabled": bool(notifications_enabled),
                "access_duration": access_duration or self.access_duration(),
                "custom_access_hours": (
                    custom_access_hours if custom_access_hours is not None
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
        with self._lock:
            self._save({**self._load(), **updates})

    def _load(self) -> dict[str, object]:
        with self._lock:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
        return value if isinstance(value, dict) else {}

    def _save(self, values: dict[str, object]) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".tmp")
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
                isinstance(owner_id, int) and not isinstance(owner_id, bool) and owner_id > 0
                and isinstance(bot_id, int) and not isinstance(bot_id, bool) and bot_id > 0
            )
            with temporary.open("w", encoding="utf-8", newline="\n") as stream:
                json.dump(
                    {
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
                        "telegram_owner_id": owner_id if valid_binding else None,
                        "telegram_owner_bot_id": bot_id if valid_binding else None,
                    },
                    stream,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)

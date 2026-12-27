from __future__ import annotations

import threading
from datetime import UTC, datetime

import pytest

from easy_finance.desktop.credentials import CredentialPurpose, CredentialStore
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram.activity import (
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.desktop_adapter import (
    CachedOperationalStatusProvider,
    TelegramActivityJournalRecorder,
)
from easy_finance.desktop.telegram.desktop_controller import TelegramDesktopController
from easy_finance.desktop.telegram.handlers import OperationalSnapshot
from easy_finance.desktop.telegram.runtime import TelegramState


class MemoryCredentialBackend:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self.values.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self.values[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        self.values.pop((service_name, username), None)


class MemoryTokenLock:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.acquired = False

    def acquire(self, _token: str) -> bool:
        with self._lock:
            if self.acquired:
                return False
            self.acquired = True
            return True

    def release(self) -> None:
        with self._lock:
            self.acquired = False


def _runner(_token: str, stop: threading.Event, publish) -> None:
    publish(TelegramState.CONNECTED, datetime.now(UTC), None)
    stop.wait(timeout=2)


def _controller(tmp_path, *, settings=None, backend=None, runner=_runner):
    configured = settings or DesktopSettings(tmp_path / "desktop-settings.json")
    credentials = CredentialStore(backend=backend or MemoryCredentialBackend())
    coordinator = LocalSyncCoordinator(tmp_path / "desktop-sync-state.json")
    status_provider = CachedOperationalStatusProvider()
    return (
        TelegramDesktopController(
            settings=configured,
            credentials=credentials,
            coordinator=coordinator,
            status_provider=status_provider,
            runner=runner,
            token_lock=MemoryTokenLock(),
        ),
        configured,
        credentials,
        coordinator,
        status_provider,
    )


def test_telegram_settings_keep_token_out_of_json_and_pair_owner_bot_atomically(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    backend = MemoryCredentialBackend()
    controller, _settings, credentials, _coordinator, _provider = _controller(
        tmp_path, settings=settings, backend=backend,
    )

    controller.replace_token("synthetic-telegram-token")
    code = controller.issue_pairing()
    assert code is not None
    result = controller.pairing.claim(
        code,
        user_id=123456,
        chat_id=123456,
        chat_type="private",
        bot_id=900001,
    )
    assert result.value == "pending_local_approval"
    assert controller.confirm_pairing()

    assert credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN) == (
        "synthetic-telegram-token"
    )
    assert settings.telegram_owner_binding() == (123456, 900001)
    serialized = settings.path.read_text(encoding="utf-8")
    assert "synthetic-telegram-token" not in serialized
    assert code not in serialized
    assert controller.shutdown()


def test_owner_pair_write_failure_does_not_authorize_pending_owner(tmp_path, monkeypatch) -> None:
    controller, settings, _credentials, _coordinator, _provider = _controller(tmp_path)
    code = controller.issue_pairing()
    assert code is not None
    controller.pairing.claim(
        code, user_id=123456, chat_id=123456, chat_type="private", bot_id=900001,
    )

    def failed_save(_owner_id, _bot_id) -> None:
        raise OSError("synthetic storage failure")

    monkeypatch.setattr(controller.pairing, "_persist_owner", failed_save)
    with pytest.raises(RuntimeError, match="telegram_owner_store_unavailable"):
        controller.confirm_pairing()

    assert settings.telegram_owner_binding() is None
    assert controller.pairing.owner_id is None
    assert controller.pairing.pending_user_id is None
    assert controller.shutdown()


def test_changed_get_me_identity_clears_persisted_owner_pair(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    settings.set_telegram_owner_binding(123456, 900001)
    controller, _settings, _credentials, _coordinator, _provider = _controller(
        tmp_path, settings=settings,
    )

    controller._observe_bot_identity(999999)
    assert controller.reconcile_bot_identity()

    assert settings.telegram_owner_binding() is None
    assert controller.pairing.owner_id is None
    assert not controller.worker.snapshot().owner_bound
    assert controller.shutdown()


def test_token_rotation_invalidates_in_memory_pairing_challenge(tmp_path) -> None:
    controller, settings, credentials, _coordinator, _provider = _controller(tmp_path)
    code = controller.issue_pairing()
    assert code is not None

    assert controller.replace_token("replacement-synthetic-token")

    assert not controller.pairing.may_accept_claim
    assert credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN) == (
        "replacement-synthetic-token"
    )
    assert not settings.path.exists()
    assert controller.shutdown()


def test_telegram_can_start_without_access_or_mcp_dependencies(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    settings.set_telegram_enabled(True)
    backend = MemoryCredentialBackend()
    credentials = CredentialStore(backend=backend)
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    started = threading.Event()

    def runner(_token: str, stop: threading.Event, _publish) -> None:
        started.set()
        stop.wait(timeout=2)

    controller, *_rest = _controller(
        tmp_path, settings=settings, backend=backend, runner=runner,
    )
    assert controller.start_with_desktop()
    assert started.wait(timeout=2)
    assert controller.shutdown()


def test_enabled_toggles_and_repeated_stop_cannot_bypass_stop_failed(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    settings.set_telegram_enabled(True)
    backend = MemoryCredentialBackend()
    credentials = CredentialStore(backend=backend)
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    started = threading.Event()
    release = threading.Event()
    invocations = 0

    def blocked_runner(_token: str, _stop: threading.Event, _publish) -> None:
        nonlocal invocations
        invocations += 1
        started.set()
        release.wait(timeout=2)

    controller, *_rest = _controller(
        tmp_path, settings=settings, backend=backend, runner=blocked_runner,
    )
    assert controller.start_with_desktop()
    assert started.wait(timeout=2)
    assert controller.shutdown(timeout=0.01) is False

    assert controller.set_enabled(False)
    assert controller.worker.snapshot().state.value == "stop_failed"
    assert controller.set_enabled(True) is False
    assert controller.shutdown(timeout=0.01) is False
    assert invocations == 1

    release.set()
    assert controller.worker.wait(timeout=2)
    assert controller.worker.snapshot().state.value == "stop_failed"
    assert controller.worker.start() is False
    assert invocations == 1


def test_telegram_journal_adapter_uses_existing_allowlisted_journal(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    recorder = TelegramActivityJournalRecorder(coordinator)
    emit_telegram_event(
        recorder,
        TelegramEventType.FAILED,
        TelegramEventStatus.FAILED,
        reason=TelegramEventReason.INVALID_TOKEN,
    )

    events = coordinator.activity_events(source="telegram")

    assert len(events) == 1
    assert events[0]["event_type"] == "telegram_failed"
    assert events[0]["status"] == "failed"
    assert events[0]["reason"] == "invalid_token"
    assert events[0]["request_id"] is None


def test_status_cache_returns_only_the_latest_immutable_snapshot() -> None:
    provider = CachedOperationalStatusProvider()
    snapshot = OperationalSnapshot(
        desktop_running=True,
        mcp_ready=False,
        access_state="LOCKED",
        access_remaining_seconds=None,
        last_sync_at=None,
        last_sync_outcome=None,
    )

    provider.update(snapshot)

    assert provider.snapshot() == snapshot

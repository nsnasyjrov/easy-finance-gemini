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
        bot_id=654321,
    )
    assert result.value == "pending_local_approval"
    assert controller.confirm_pairing()

    assert credentials.get_for(CredentialPurpose.TELEGRAM_BOT_TOKEN) == (
        "synthetic-telegram-token"
    )
    assert settings.telegram_owner_binding() == (123456, 654321)
    serialized = settings.path.read_text(encoding="utf-8")
    assert "synthetic-telegram-token" not in serialized
    assert code not in serialized
    assert controller.shutdown()


def test_owner_pair_write_failure_does_not_authorize_pending_owner(tmp_path, monkeypatch) -> None:
    controller, settings, _credentials, _coordinator, _provider = _controller(tmp_path)
    code = controller.issue_pairing()
    assert code is not None
    controller.pairing.claim(
        code, user_id=123456, chat_id=123456, chat_type="private", bot_id=654321,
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
    settings.set_telegram_owner_binding(123456, 654321)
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


def test_operational_notification_is_owner_bound_and_failure_is_contained(
    tmp_path, monkeypatch,
) -> None:
    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import NotificationKind

    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_SUCCESS, True)
    settings.set_telegram_owner_binding(7, 70)
    backend = MemoryCredentialBackend()
    controller, _, credentials, _, _ = _controller(
        tmp_path, settings=settings, backend=backend,
    )
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    controller._observe_bot_identity(70)
    sent = []
    events = []

    class Recorder:
        def record_telegram_event(self, event):
            events.append(event)

    controller.activity_recorder = Recorder()

    async def failing_send(token, owner_id, bot_id, message, **kwargs):
        assert not kwargs["cancelled"]()
        sent.append((owner_id, bot_id, message))
        raise RuntimeError("synthetic delivery failure")

    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", failing_send)
    assert controller.start_with_desktop()
    try:
        import time

        deadline = time.monotonic() + 2
        while not controller.can_notify_bank_auth() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert controller.queue_notification(NotificationKind.SYNC_SUCCESS)
        thread = controller._notification_thread
        assert thread is not None
        thread.join(timeout=2)
        assert not thread.is_alive()
        assert sent == [(7, 70, "Синхронизация завершена.")]
        assert any(
            event.event_type is TelegramEventType.NOTIFICATION_FAILED
            and event.status is TelegramEventStatus.FAILED
            for event in events
        )
        settings.set_telegram_notification_enabled(NotificationKind.SYNC_SUCCESS, False)
        assert not controller.queue_notification(NotificationKind.SYNC_SUCCESS)
        settings.set_telegram_owner_binding(None, None)
        assert not controller.queue_notification(NotificationKind.SYNC_FAILED)
    finally:
        assert controller.shutdown()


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


def test_partial_run_reaches_fake_delivery_with_category_and_reason(tmp_path, monkeypatch) -> None:
    import time

    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import (
        NotificationKind,
        OperationalNotifications,
    )

    settings = DesktopSettings(tmp_path / "desktop-settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    controller, _, credentials, _, _ = _controller(tmp_path, settings=settings)
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    controller._observe_bot_identity(70)
    events, messages = [], []

    class Recorder:
        def record_telegram_event(self, event):
            events.append(event)

    controller.activity_recorder = Recorder()

    async def fake_send(_token, _owner, _bot, message, **kwargs):
        assert not kwargs["cancelled"]()
        messages.append(message)
        return True

    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", fake_send)
    assert controller.start_with_desktop()
    try:
        deadline = time.monotonic() + 2
        while not controller.can_notify_bank_auth() and time.monotonic() < deadline:
            time.sleep(0.01)
        policy = OperationalNotifications()
        policy.observe({}, authorized=False)
        state = {
            "last_sync_run_id": "synthetic-run", "last_sync_outcome": "partial",
            "last_sync_notice": {
                "status": "partial", "operations": 3, "operations_received_this_sync": 3,
                "operations_complete": True, "accounts": 1, "accounts_received_this_sync": 2,
                "account_rejection_counts": {"missing_currency": 1}, "persistence_state": "saved",
            },
        }
        policy.observe(state, authorized=False)
        policy.dispatch_next(
            enabled=settings.telegram_notification_enabled,
            available=controller.can_notify_bank_auth,
            enqueue=lambda kind: controller.queue_notification(kind, text=policy.notice()),
        )
        thread = controller._notification_thread
        assert thread is not None
        thread.join(timeout=2)
        assert not thread.is_alive() and policy.peek() is None
        assert messages == [
            "ℹ️ Синхронизация частичная\nОперации · 3/3\n"
            "Счета · 1/2 · у 1 не подтверждена валюта"
        ]
        assert any(e.reason is TelegramEventReason.SYNC_FAILED_NOTIFICATION for e in events)
        policy.observe(state, authorized=False)
        assert policy.peek() is None
    finally:
        assert controller.shutdown()


@pytest.mark.parametrize(
    ("gate", "reason"),
    [
        ("disabled", TelegramEventReason.DISABLED),
        ("quiet", TelegramEventReason.QUIET_HOURS),
        ("access", TelegramEventReason.ACCESS_UNAVAILABLE),
        ("owner", TelegramEventReason.OWNER_UNBOUND),
        ("worker", TelegramEventReason.WORKER_UNAVAILABLE),
    ],
)
def test_sync_notification_suppression_is_safe_and_deduplicated(
    tmp_path, monkeypatch, gate, reason,
):
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import NotificationKind

    controller, settings, _, _, _ = _controller(tmp_path)
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, gate != "disabled")
    if gate == "owner":
        settings.set_telegram_owner_binding(None, None)
    monkeypatch.setattr(controller.worker, "snapshot", lambda: SimpleNamespace(
        is_healthy=lambda: gate != "worker",
    ))
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: gate != "access")
    monkeypatch.setattr(desktop_controller, "in_quiet_hours", lambda *args: gate == "quiet")
    events = []
    controller.activity_recorder = SimpleNamespace(record_telegram_event=events.append)

    for key in (1, 1, 2):
        assert not controller.queue_notification(
            NotificationKind.SYNC_FAILED, text="synthetic private text", notification_key=key,
        )
    assert [(e.event_type, e.status, e.reason) for e in events] == [
        (TelegramEventType.SYNC_NOTIFICATION, TelegramEventStatus.SUPPRESSED, reason),
    ] * 2
    assert controller._notification_thread is None


@pytest.mark.parametrize("sent", [True, False])
def test_sync_notification_records_queue_and_delivery_without_payload(tmp_path, monkeypatch, sent):
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import NotificationKind

    controller, settings, credentials, _, _ = _controller(tmp_path)
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    monkeypatch.setattr(
        controller.worker, "snapshot", lambda: SimpleNamespace(is_healthy=lambda: True),
    )
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: True)
    monkeypatch.setattr(controller, "_can_notify_with_binding", lambda _binding: True)
    monkeypatch.setattr(desktop_controller, "in_quiet_hours", lambda *args: False)
    events = []
    controller.activity_recorder = SimpleNamespace(record_telegram_event=events.append)

    async def fake_send(*args, **kwargs):
        return sent

    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", fake_send)
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text="synthetic private text",
    )
    assert controller._notification_thread is not None
    controller._notification_thread.join(timeout=3)
    assert not controller._notification_thread.is_alive()
    sync_events = [e for e in events if e.event_type is TelegramEventType.SYNC_NOTIFICATION]
    assert [e.status for e in sync_events] == [
        TelegramEventStatus.QUEUED,
        TelegramEventStatus.SENT if sent else TelegramEventStatus.FAILED,
    ]
    assert all(e.reason is None and e.duration_ms is None for e in sync_events)


def test_partial_run_dispatch_records_suppression_then_retries(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import (
        NotificationKind,
        OperationalNotifications,
    )

    controller, settings, credentials, _, _ = _controller(tmp_path)
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    credentials.set_for(CredentialPurpose.TELEGRAM_BOT_TOKEN, "synthetic-token")
    monkeypatch.setattr(
        controller.worker, "snapshot", lambda: SimpleNamespace(is_healthy=lambda: True),
    )
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: True)
    monkeypatch.setattr(controller, "_can_notify_with_binding", lambda _binding: True)
    quiet = [True]
    monkeypatch.setattr(desktop_controller, "in_quiet_hours", lambda *args: quiet[0])
    events = []
    controller.activity_recorder = SimpleNamespace(record_telegram_event=events.append)

    async def fake_send(*args, **kwargs):
        return True

    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", fake_send)
    policy = OperationalNotifications()
    policy.observe({}, authorized=False)
    policy.observe({"last_sync_run_id": "synthetic", "last_sync_outcome": "partial"},
                   authorized=False)

    def dispatch():
        policy.dispatch_next(
            enabled=settings.telegram_notification_enabled,
            available=controller.can_notify_bank_auth,
            enqueue=lambda kind: controller.queue_notification(kind),
            sync_enqueue=lambda kind, key: controller.queue_notification(
                kind, text=policy.notice(), notification_key=key,
            ),
        )

    dispatch()
    dispatch()
    assert policy.peek() is NotificationKind.SYNC_FAILED
    quiet[0] = False
    dispatch()
    assert policy.peek() is None
    assert controller._notification_thread is not None
    controller._notification_thread.join(timeout=3)
    assert not controller._notification_thread.is_alive()
    assert [(e.status, e.reason) for e in events
            if e.event_type is TelegramEventType.SYNC_NOTIFICATION] == [
        (TelegramEventStatus.SUPPRESSED, TelegramEventReason.QUIET_HOURS),
        (TelegramEventStatus.QUEUED, None),
        (TelegramEventStatus.SENT, None),
    ]


def test_sync_notification_worker_start_failure_is_recorded(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import NotificationKind

    controller, settings, _, _, _ = _controller(tmp_path)
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    monkeypatch.setattr(
        controller.worker, "snapshot", lambda: SimpleNamespace(is_healthy=lambda: True),
    )
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: True)
    monkeypatch.setattr(desktop_controller, "in_quiet_hours", lambda *args: False)
    events = []
    controller.activity_recorder = SimpleNamespace(record_telegram_event=events.append)

    def fail_start(_thread):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    assert not controller.queue_notification(NotificationKind.SYNC_FAILED)
    assert [(e.event_type, e.status, e.reason) for e in events] == [
        (TelegramEventType.SYNC_NOTIFICATION, TelegramEventStatus.FAILED, None),
    ]

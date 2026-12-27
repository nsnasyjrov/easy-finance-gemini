import pytest

from easy_finance.desktop.bank_auth_notifications import (
    AuthNotificationPolicy,
    update_bank_auth_episode,
)


def confirmed_recovery() -> dict[str, object]:
    return {
        "status": "partial",
        "operations": 1,
        "operations_received_this_sync": 1,
        "identity_conflicts": 0,
        "sync_lifecycle": {
            "authorization_state": "authenticated",
            "operations_response_state": "received",
            "persistence_state": "saved",
        },
    }


def test_confirmed_expiry_and_recovery() -> None:
    state: dict[str, object] = {}
    update_bank_auth_episode(state, {"stop_reason": "session_expired"})
    first = state["bank_auth_episode"]
    assert isinstance(first, str)
    update_bank_auth_episode(state, {"stop_reason": "browser_error"})
    assert state["bank_auth_episode"] == first
    update_bank_auth_episode(state, confirmed_recovery())
    assert state["bank_auth_episode"] is None
    update_bank_auth_episode(state, {"stop_reason": "auth_required"})
    assert state["bank_auth_episode"] != first


def test_browser_and_unconfirmed_errors_do_not_start_episode() -> None:
    for reason in ("browser_error", "authorization_timeout", "authorization_not_confirmed"):
        state: dict[str, object] = {}
        update_bank_auth_episode(state, {"stop_reason": reason})
        assert state.get("bank_auth_episode") is None


def test_notifications_are_deduplicated_and_repeat_after_30_minutes() -> None:
    policy = AuthNotificationPolicy()
    assert policy.due("one", now=0, telegram_available=True) == (True, True)
    assert policy.due("one", now=1, telegram_available=True) == (False, False)
    assert policy.due("one", now=1800, telegram_available=True) == (True, True)
    assert policy.due(None, now=1801, telegram_available=True) == (False, False)
    assert policy.due("two", now=1802, telegram_available=True) == (True, True)


def test_unavailable_telegram_does_not_block_desktop_and_can_recover() -> None:
    policy = AuthNotificationPolicy()
    assert policy.due("one", now=0, telegram_available=False) == (True, False)
    assert policy.due("one", now=5, telegram_available=True) == (False, True)


def test_unresolved_auth_failure_repeats_until_confirmed_recovery() -> None:
    from types import SimpleNamespace

    from easy_finance.services.tbank_capture import OPERATIONS_PATH, TBankCapture

    state: dict[str, object] = {}
    policy = AuthNotificationPolicy()
    capture = TBankCapture()
    capture.sync_lifecycle.authorization_state = "authenticated"
    capture.on_response(SimpleNamespace(
        request=SimpleNamespace(method="GET"),
        url=f"https://www.tbank.ru{OPERATIONS_PATH}", status=401, headers={},
    ))
    result = capture.summary()
    assert result["stop_reason"] == "session_expired"
    update_bank_auth_episode(state, result)
    episode = state["bank_auth_episode"]
    assert isinstance(episode, str)
    assert policy.due(episode, now=0, telegram_available=True) == (True, True)
    update_bank_auth_episode(state, {
        "status": "partial", "operations": 355,
        "sync_lifecycle": {"authorization_state": "not_checked", "persistence_state": "saved"},
    })
    update_bank_auth_episode(state, {"stop_reason": "auth_required"})
    assert state["bank_auth_episode"] == episode
    assert policy.due(episode, now=1799, telegram_available=True) == (False, False)
    assert policy.due(episode, now=1800, telegram_available=True) == (True, True)


def test_coordinator_deduplicates_sources_and_preserves_local_grant(tmp_path) -> None:
    from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.set_access(123, None, "AUTHORIZED", 1.0, indefinite=True, access_id="test")
    first = None
    for _source in ("scheduled", "tray", "mcp_approved_locally"):
        coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
        state = coordinator.status(last_sync_at=None)
        first = first or state["bank_auth_episode"]
        assert state["bank_auth_episode"] == first
        assert state["access_state"] == "AUTHORIZED"
        assert state["access_id"] == "test"
    coordinator.finish_manual_refresh(confirmed_recovery())
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] is None


def test_send_rejects_unmatched_bot_and_closes_session(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import aiogram_adapter

    calls = []

    class FakeBot:
        def __init__(self, **_kwargs):
            self.session = SimpleNamespace(close=self.close)

        async def get_me(self):
            return SimpleNamespace(id=2)

        async def send_message(self, **_kwargs):
            calls.append("sent")

        async def close(self):
            calls.append("closed")

    monkeypatch.setattr(aiogram_adapter, "Bot", FakeBot)
    monkeypatch.setattr(aiogram_adapter, "suppress_sensitive_library_logs", lambda: None)
    assert not asyncio.run(aiogram_adapter.send_bank_auth_message("synthetic", 1, 3, "test"))
    assert calls == ["closed"]
    assert asyncio.run(aiogram_adapter.send_bank_auth_message("synthetic", 1, 2, "test"))
    assert calls == ["closed", "sent", "closed"]

def test_shutdown_cancels_pending_notification() -> None:
    import threading
    from types import SimpleNamespace

    from easy_finance.desktop.telegram.desktop_controller import TelegramDesktopController
    from easy_finance.desktop.telegram.notifications import NotificationKind

    controller = object.__new__(TelegramDesktopController)
    controller._notification_stop = threading.Event()
    controller._notification_cancel = threading.Event()
    controller._notification_lock = threading.Lock()
    controller._notification_kind = NotificationKind.BANK_AUTH
    controller._notification_thread = None
    controller._delivery_thread = None
    controller.pairing = SimpleNamespace(on_restart=lambda: None)
    controller.worker = SimpleNamespace(stop=lambda **kwargs: True)
    assert controller.shutdown()
    assert controller._notification_stop.is_set()
    assert controller._notification_cancel.is_set()

def test_browser_metadata_is_safe_and_stable(tmp_path, monkeypatch) -> None:
    from easy_finance.auth.browser import browser_runtime_metadata
    from easy_finance.desktop.sync_coordinator import _safe_browser_runtime

    monkeypatch.setenv("EASY_FINANCE_DATA_DIR", str(tmp_path))
    visible = browser_runtime_metadata(str(tmp_path / "firefox.exe"), headless=False)
    background = browser_runtime_metadata(str(tmp_path / "firefox.exe"), headless=True)
    assert visible["profile_ref"] == background["profile_ref"]
    assert visible["executable_ref"] == background["executable_ref"]
    assert visible["mode"] == "headful" and background["mode"] == "headless"
    assert str(tmp_path) not in str(visible)
    assert _safe_browser_runtime({**visible, "profile_ref": "secret", "extra": "secret"}) == {
        key: value for key, value in visible.items() if key != "profile_ref"
    }


@pytest.mark.parametrize(
    "recovery", ["before_worker", "during_identity", "new_episode", "owner_changed", "none"]
)
def test_queued_bank_auth_checks_current_episode_before_sending(
    tmp_path, monkeypatch, recovery: str,
) -> None:
    import threading
    from types import SimpleNamespace

    from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
    from easy_finance.desktop.telegram import aiogram_adapter, desktop_controller
    from easy_finance.desktop.telegram.desktop_controller import TelegramDesktopController

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    queued = []
    sent = []
    binding = [(1, 2)]

    def recover() -> None:
        coordinator.finish_manual_refresh(confirmed_recovery())

    class DeferredThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self) -> None:
            queued.append(self.target)

        def is_alive(self) -> bool:
            return bool(queued)

    def run_immediately(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as result:
            return result.value
        finally:
            coroutine.close()
        raise AssertionError("Synthetic transport unexpectedly suspended")

    async def wait_immediately(coroutine, **_kwargs):
        return await coroutine

    class FakeBot:
        def __init__(self, **_kwargs):
            self.session = SimpleNamespace(close=self.close)

        async def get_me(self):
            if recovery == "during_identity":
                recover()
            if recovery == "owner_changed":
                binding[0] = (3, 2)
            return SimpleNamespace(id=2)

        async def send_message(self, **_kwargs):
            sent.append(True)

        async def close(self):
            pass

    monkeypatch.setattr(desktop_controller, "threading", SimpleNamespace(
        Event=threading.Event, Thread=DeferredThread,
    ))
    monkeypatch.setattr(desktop_controller, "asyncio", SimpleNamespace(
        run=run_immediately, wait_for=wait_immediately,
    ))
    monkeypatch.setattr(desktop_controller, "in_quiet_hours", lambda *_args: False)
    monkeypatch.setattr(desktop_controller, "emit_telegram_event", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(aiogram_adapter, "Bot", FakeBot)
    monkeypatch.setattr(aiogram_adapter, "AiohttpSession", lambda **_kwargs: object())
    monkeypatch.setattr(aiogram_adapter, "suppress_sensitive_library_logs", lambda: None)

    controller = object.__new__(TelegramDesktopController)
    controller.coordinator = coordinator
    controller.settings = SimpleNamespace(
        telegram_owner_binding=lambda: binding[0],
        telegram_notification_enabled=lambda _kind: True,
        telegram_preferences=lambda: (None, None, None, None),
    )
    controller.credentials = SimpleNamespace(get_for=lambda _purpose: "synthetic")
    controller.activity_recorder = None
    controller._notification_stop = threading.Event()
    controller._notification_cancel = threading.Event()
    controller._notification_lock = threading.Lock()
    controller._notification_thread = None
    controller._notification_kind = None
    controller._database = None
    controller.can_notify_bank_auth = lambda: True
    controller._can_notify_with_binding = lambda current: current == (1, 2)
    controller._ensure_delivery_recovered = lambda: None
    controller._record_delivery_result = lambda *_args, **_kwargs: None

    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    assert isinstance(episode, str)
    assert controller.queue_bank_auth_notification(episode)
    if recovery in {"before_worker", "new_episode"}:
        recover()
    if recovery == "new_episode":
        coordinator.finish_manual_refresh({"stop_reason": "auth_required"}, failed=True)
        assert coordinator.status(last_sync_at=None)["bank_auth_episode"] != episode
    queued[0]()
    assert bool(sent) is (recovery == "none")

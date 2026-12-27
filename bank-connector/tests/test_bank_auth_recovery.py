from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.telegram import aiogram_adapter, desktop_controller
from easy_finance.desktop.telegram.desktop_adapter import CachedOperationalStatusProvider
from easy_finance.desktop.telegram.desktop_controller import TelegramDesktopController


def saved_partial_result() -> dict[str, object]:
    return {
        "status": "partial",
        "operations": 1,
        "operations_received_this_sync": 1,
        "identity_conflicts": 0,
        "account_rejection_counts": {"missing_currency": 5},
        "sync_lifecycle": {
            "authorization_state": "authenticated",
            "operations_navigation_state": "reached",
            "operations_response_state": "received",
            "persistence_state": "saved",
            "browser_session_state": "closed",
        },
    }


def test_confirmed_auth_failure_persists_one_episode(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None).get("bank_auth_episode")
    assert isinstance(episode, str) and episode

    coordinator.finish_manual_refresh({"stop_reason": "auth_required"}, failed=True)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode


@pytest.mark.parametrize(
    "reason",
    ["session_expired", "auth_required", "pin_required", "invalid_credentials",
     "t_id_credential_missing"],
)
def test_reminder_policy_persists_confirmed_sign_in_requirement(tmp_path, reason) -> None:
    path = tmp_path / "state.json"
    coordinator = LocalSyncCoordinator(path)
    coordinator.finish_manual_refresh({"stop_reason": reason}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    assert isinstance(episode, str) and episode

    reopened = LocalSyncCoordinator(path)
    reopened.finish_manual_refresh({"stop_reason": reason}, failed=True)
    assert reopened.status(last_sync_at=None)["bank_auth_episode"] == episode
    reopened.finish_manual_refresh(saved_partial_result())
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] is None


@pytest.mark.parametrize(
    "reason",
    [
        "authorization_timeout", "authorization_not_confirmed",
        "additional_verification_required", "authentication_provider_error",
        "quick_login_form_not_detected", "t_id_form_not_ready",
        "authorization_policy_not_applicable", "access_denied",
        "browser_error", "operations_response_timeout",
    ],
)
def test_non_login_failures_do_not_create_or_clear_an_episode(tmp_path, reason) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    result = saved_partial_result()
    result["stop_reason"] = reason
    coordinator.finish_manual_refresh(result, failed=True)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] is None

    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode


def test_saved_operations_close_episode_even_with_partial_accounts(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"]
    coordinator.finish_manual_refresh(saved_partial_result())
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("authorization_state", "not_checked"),
        ("operations_response_state", "timeout"),
        ("persistence_state", "failed"),
    ],
)
def test_partial_or_count_without_confirmed_lifecycle_cannot_close_episode(
    tmp_path, field, value,
) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    result = saved_partial_result()
    result["sync_lifecycle"][field] = value
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode


def test_no_fresh_saved_operations_cannot_close_episode(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    result = saved_partial_result()
    result["operations"] = 0
    result["operations_received_this_sync"] = 0
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode


def test_only_conflicted_operations_cannot_close_episode(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    result = saved_partial_result()
    result.update(operations=2, operations_received_this_sync=2, identity_conflicts=2)
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode

    result["identity_conflicts"] = 1
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] is None


def test_failed_or_malformed_result_cannot_close_episode(tmp_path) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    coordinator.finish_manual_refresh(saved_partial_result(), failed=True)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode
    result = saved_partial_result()
    result["stop_reason"] = {"invalid": True}
    coordinator.finish_manual_refresh(result)
    assert coordinator.status(last_sync_at=None)["bank_auth_episode"] == episode


def test_unresolved_episode_repeats_after_thirty_minutes(tmp_path) -> None:
    from easy_finance.desktop.bank_auth_notifications import AuthNotificationPolicy

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    policy = AuthNotificationPolicy()
    assert policy.due(episode, now=0, telegram_available=True) == (True, True)
    assert policy.due(episode, now=1799, telegram_available=True) == (False, False)
    assert policy.due(episode, now=1800, telegram_available=True) == (True, True)


@pytest.mark.parametrize(
    "recovery",
    ["before_worker", "during_identity", "new_episode", "unavailable", "wrong_bot", "none"],
)
def test_queued_reminder_rechecks_episode_after_bot_identity(
    tmp_path, monkeypatch, recovery
) -> None:
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    coordinator.finish_manual_refresh({"stop_reason": "session_expired"}, failed=True)
    episode = coordinator.status(last_sync_at=None)["bank_auth_episode"]
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(1, 2)
    controller = TelegramDesktopController(
        settings=settings,
        credentials=SimpleNamespace(get_for=lambda _purpose: "synthetic-token"),
        coordinator=coordinator,
        status_provider=CachedOperationalStatusProvider(),
    )
    controller._observe_bot_identity(2)
    controller.worker = SimpleNamespace(snapshot=lambda: SimpleNamespace(is_healthy=lambda: True))
    queued, identities, sent, closed = [], [], [], []

    class DeferredThread:
        def __init__(self, *, target, **_kwargs):
            self.target = target

        def start(self):
            queued.append(self.target)

        def is_alive(self):
            return bool(queued)

    def run_inline(coroutine):
        try:
            coroutine.send(None)
        except StopIteration as result:
            return result.value
        finally:
            coroutine.close()
        raise AssertionError("Synthetic transport unexpectedly suspended")

    def recover():
        coordinator.finish_manual_refresh(saved_partial_result())

    class FakeBot:
        def __init__(self, **_kwargs):
            self.session = SimpleNamespace(close=self.close)

        async def get_me(self):
            identities.append(True)
            if recovery == "during_identity":
                recover()
            return SimpleNamespace(id=3 if recovery == "wrong_bot" else 2)

        async def send_message(self, **_kwargs):
            sent.append(True)

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(desktop_controller, "threading", SimpleNamespace(
        Event=threading.Event, Lock=threading.Lock, Thread=DeferredThread,
    ))
    async def wait_for(awaitable, *, timeout):
        return await awaitable

    monkeypatch.setattr(
        desktop_controller, "asyncio", SimpleNamespace(run=run_inline, wait_for=wait_for)
    )
    monkeypatch.setattr(aiogram_adapter, "Bot", FakeBot)
    monkeypatch.setattr(aiogram_adapter, "AiohttpSession", lambda **_kwargs: object())
    monkeypatch.setattr(aiogram_adapter, "suppress_sensitive_library_logs", lambda: None)
    assert controller.queue_bank_auth_notification(episode)
    if recovery in {"before_worker", "new_episode"}:
        recover()
    if recovery == "new_episode":
        coordinator.finish_manual_refresh({"stop_reason": "auth_required"}, failed=True)
    if recovery == "unavailable":
        coordinator.state_path.write_text("{", encoding="utf-8")
    queued[0]()
    assert bool(sent) is (recovery == "none")
    if recovery == "during_identity":
        assert identities == [True]
        assert closed == [True]

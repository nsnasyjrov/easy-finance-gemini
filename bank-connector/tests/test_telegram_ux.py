from dataclasses import replace
from datetime import UTC, datetime

from easy_finance.desktop.bank_auth_notifications import AuthNotificationPolicy
from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.telegram.handlers import OperationalSnapshot, TelegramCommandService
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications
from easy_finance.desktop.telegram.pairing import PairingManager


def test_notification_preferences_survive_unrelated_settings(tmp_path) -> None:
    settings = DesktopSettings(tmp_path / "settings.json")
    assert settings.telegram_notification_enabled(NotificationKind.BANK_AUTH)
    assert not settings.telegram_notification_enabled(NotificationKind.TECHNICAL)
    assert not settings.telegram_notification_enabled(NotificationKind.SYNC_SUCCESS)
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_SUCCESS, False)
    settings.set_telegram_enabled(True)
    restored = DesktopSettings(settings.path)
    assert not restored.telegram_notification_enabled(NotificationKind.SYNC_SUCCESS)
    assert restored.telegram_notification_enabled(NotificationKind.BANK_AUTH)
    restored.set_telegram_notification_enabled(NotificationKind.BANK_AUTH, False)
    restored_again = DesktopSettings(settings.path)
    assert not restored_again.telegram_notification_enabled(NotificationKind.BANK_AUTH)


def test_operational_notifications_deduplicate_and_do_not_replay_startup() -> None:
    policy = OperationalNotifications()
    state = {"last_sync_run_id": "old", "last_sync_outcome": "success"}
    policy.observe(state, authorized=False)
    assert policy.peek() is None
    state = {"last_sync_run_id": "new", "last_sync_outcome": "partial"}
    policy.observe(state, authorized=True)
    policy.observe(state, authorized=False)
    assert policy.peek() == NotificationKind.SYNC_FAILED
    policy.acknowledge()
    assert policy.peek() == NotificationKind.ACCESS_CLOSED
    policy.acknowledge()
    policy.observe(state, authorized=False)
    assert policy.peek() is None
    policy.observe({"last_sync_run_id": "next", "last_sync_outcome": "success"}, authorized=False)
    assert policy.peek() == NotificationKind.SYNC_SUCCESS
    policy.acknowledge()
    policy.observe({"last_sync_run_id": "auth", "last_sync_outcome": "auth_required"},
                   authorized=False)
    assert policy.peek() == NotificationKind.SYNC_FAILED


def test_auth_enqueue_deferral_keeps_reminder_and_episode_deduplication() -> None:
    policy = AuthNotificationPolicy()
    assert policy.due("episode", now=0, telegram_available=True) == (True, True)
    policy.defer_telegram()
    assert policy.due("episode", now=1, telegram_available=True) == (False, True)
    assert policy.due("episode", now=1799, telegram_available=True) == (False, False)
    assert policy.due("episode", now=1801, telegram_available=True) == (True, True)
    assert policy.due(None, now=1802, telegram_available=True) == (False, False)


def test_menu_is_read_only_and_owner_gated() -> None:
    snapshot = OperationalSnapshot(True, True, "LOCKED", None, datetime.now(UTC), "partial")

    class Provider:
        def snapshot(self):
            return snapshot

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70), status_provider=Provider(),
    )
    owner = dict(chat_type="private", chat_id=7, user_id=7, bot_id=70)
    for action, expected in (("status", "Desktop"), ("sync", "Частично"),
                             ("access", "Закрыт"), ("help", "/help")):
        reply = service.handle_callback(action, **owner)
        assert reply is not None and expected in reply.text and reply.show_menu
        assert service.handle_callback(action, **{**owner, "user_id": 8}) is None
    snapshot = replace(snapshot, last_sync_at=None)
    reply = service.handle_callback("sync", **owner)
    assert reply is not None and "пока нет" in reply.text
    assert service.handle_callback("grant", **owner) is None

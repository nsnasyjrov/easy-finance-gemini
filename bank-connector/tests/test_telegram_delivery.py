import asyncio

from easy_finance.desktop.telegram.delivery import deliver_notification
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.notifications import NotificationKind, OperationalNotifications


def test_retry_is_bounded_and_success_is_confirmed() -> None:
    attempts = []
    delays = []

    async def send():
        attempts.append(1)
        if len(attempts) < 3:
            raise ApiError(ApiErrorKind.NETWORK)
        return True

    async def sleep(delay):
        delays.append(delay)

    assert asyncio.run(deliver_notification(send, cancelled=lambda: False, sleep=sleep))
    assert len(attempts) == 3
    assert round(sum(delays)) == 3


def test_retry_stops_on_owner_change_and_does_not_retry_ambiguous_send() -> None:
    attempts = []
    cancelled = False

    async def send():
        attempts.append(1)
        raise ApiError(ApiErrorKind.RATE_LIMITED, retry_after=2)

    async def sleep(_delay):
        nonlocal cancelled
        cancelled = True

    assert not asyncio.run(deliver_notification(send, cancelled=lambda: cancelled, sleep=sleep))
    assert len(attempts) == 1

    async def ambiguous():
        attempts.append(1)
        return False

    assert not asyncio.run(deliver_notification(ambiguous, cancelled=lambda: False, sleep=sleep))
    assert len(attempts) == 2


def test_terminal_and_excessive_rate_limit_do_not_retry() -> None:
    for error in (ApiError(ApiErrorKind.UNAUTHORIZED), ApiError(ApiErrorKind.RATE_LIMITED, 60)):
        attempts = []

        async def send(attempts=attempts, error=error):
            attempts.append(1)
            raise error

        assert not asyncio.run(deliver_notification(send, cancelled=lambda: False))
        assert len(attempts) == 1


def test_owner_change_discards_pending_operational_events() -> None:
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    policy.observe({"last_sync_run_id": "one", "last_sync_outcome": "success"}, authorized=False)
    assert policy.peek() == NotificationKind.SYNC_SUCCESS
    policy.reset()
    policy.observe({"last_sync_run_id": "one", "last_sync_outcome": "success"}, authorized=False)
    assert policy.peek() is None


def test_busy_worker_retains_event_until_accepted_without_duplicates() -> None:
    policy = OperationalNotifications()
    policy.observe({}, authorized=True)
    state = {"last_sync_run_id": "one", "last_sync_outcome": "success"}
    policy.observe(state, authorized=True)
    accepted = []

    for _ in range(5):
        policy.observe(state, authorized=True)
        policy.dispatch_next(
            enabled=lambda _: True, available=lambda: True, enqueue=lambda _: False,
        )
    assert policy.peek() is NotificationKind.SYNC_SUCCESS

    def enqueue(kind):
        accepted.append(kind)
        return True

    policy.dispatch_next(enabled=lambda _: True, available=lambda: False, enqueue=enqueue)
    policy.dispatch_next(enabled=lambda _: True, available=lambda: True, enqueue=enqueue)
    policy.dispatch_next(enabled=lambda _: True, available=lambda: True, enqueue=enqueue)
    assert accepted == [NotificationKind.SYNC_SUCCESS]
    assert policy.peek() is None


def test_transport_rechecks_owner_after_identity_and_does_not_retry_ambiguous_send(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from easy_finance.desktop.telegram import aiogram_adapter

    calls = []

    class FakeBot:
        def __init__(self, **_kwargs):
            self.session = SimpleNamespace(close=self.close)

        async def get_me(self):
            return SimpleNamespace(id=70)

        async def send_message(self, **_kwargs):
            calls.append("send")
            raise TimeoutError("synthetic")

        async def close(self):
            calls.append("close")

    monkeypatch.setattr(aiogram_adapter, "Bot", FakeBot)
    monkeypatch.setattr(aiogram_adapter, "suppress_sensitive_library_logs", lambda: None)

    async def send():
        return await aiogram_adapter.send_bank_auth_message("synthetic", 7, 70, "test")

    assert not asyncio.run(deliver_notification(send, cancelled=lambda: False))
    assert calls == ["send", "close"]
    calls.clear()
    assert not asyncio.run(aiogram_adapter.send_bank_auth_message(
        "synthetic", 7, 70, "test", cancelled=lambda: True,
    ))
    assert calls == ["close"]

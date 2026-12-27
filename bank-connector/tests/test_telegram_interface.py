from __future__ import annotations

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta

import pytest

from easy_finance.desktop.sync_scheduler import SyncMode
from easy_finance.desktop.telegram.activity import (
    TelegramEventReason,
    TelegramEventStatus,
    TelegramEventType,
    emit_telegram_event,
)
from easy_finance.desktop.telegram.aiogram_adapter import (
    AiogramPollingApi,
    classify_aiogram_error,
    suppress_sensitive_library_logs,
)
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind, retry_delay
from easy_finance.desktop.telegram.handlers import (
    OperationalSnapshot,
    TelegramCommandService,
    send_with_rate_limit_retry,
)
from easy_finance.desktop.telegram.instance import token_mutex_name
from easy_finance.desktop.telegram.notifications import NotificationKind
from easy_finance.desktop.telegram.pairing import PairingManager, PairingResult
from easy_finance.desktop.telegram.policy import HEALTH_TTL_SECONDS
from easy_finance.desktop.telegram.polling import run_polling_loop
from easy_finance.desktop.telegram.runtime import (
    TelegramSnapshot,
    TelegramState,
    TelegramWorker,
)
from easy_finance.desktop.telegram.security import owner_is_authorized


def test_unknown_users_and_non_private_updates_never_pass_owner_gate() -> None:
    assert not owner_is_authorized(chat_type="private", chat_id=7, user_id=7, owner_id=None)
    assert not owner_is_authorized(chat_type="private", chat_id=1, user_id=1, owner_id=True)
    assert not owner_is_authorized(chat_type="private", chat_id=0, user_id=0, owner_id=0)
    assert not owner_is_authorized(chat_type="group", chat_id=-7, user_id=7, owner_id=7)
    assert not owner_is_authorized(chat_type="private", chat_id=8, user_id=7, owner_id=7)
    assert not owner_is_authorized(
        chat_type="private", chat_id=7, user_id=7, owner_id=7, sender_chat_id=99
    )
    assert owner_is_authorized(chat_type="private", chat_id=7, user_id=7, owner_id=7)


def test_unknown_and_group_commands_never_read_operational_status() -> None:
    class StatusProvider:
        calls = 0

        def snapshot(self) -> OperationalSnapshot:
            self.calls += 1
            return OperationalSnapshot(True, True, "LOCKED", None, None, None)

    status = StatusProvider()
    pairing = PairingManager(owner_id=7, owner_bot_id=70)
    service = TelegramCommandService(
        pairing=pairing, status_provider=status
    )
    assert service.handle_message(
        "status", chat_type="private", chat_id=8, user_id=8, bot_id=70
    ) is None
    assert service.handle_message(
        "status", chat_type="group", chat_id=-1, user_id=7, bot_id=70
    ) is None
    assert service.handle_callback(
        "status", chat_type="private", chat_id=8, user_id=8, bot_id=70
    ) is None
    assert service.handle_message(
        "status", chat_type="private", chat_id=7, user_id=7, bot_id=71
    ) is None
    assert status.calls == 0
    assert pairing.owner_id is None


@pytest.mark.parametrize("access_state", ["LOCKED", "EXPIRED", "REVOKED", "AUTH_REQUIRED"])
def test_owner_status_remains_available_without_local_bank_access(access_state: str) -> None:
    class StatusProvider:
        def snapshot(self) -> OperationalSnapshot:
            return OperationalSnapshot(True, False, access_state, None, None, None)

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
    )
    reply = service.handle_message(
        "status", chat_type="private", chat_id=7, user_id=7, bot_id=70
    )
    assert reply is not None
    assert "Desktop: Работает" in reply.text
    labels = {
        "LOCKED": "Закрыт",
        "EXPIRED": "Истёк",
        "REVOKED": "Отозван",
        "AUTH_REQUIRED": "Требуется авторизация",
    }
    assert f"Локальный допуск: {labels[access_state]}" in reply.text
    assert "баланс" not in reply.text.casefold()


def test_pairing_command_requires_active_local_challenge_and_private_chat() -> None:
    pairing = PairingManager(code_factory=lambda: "synthetic-pairing-code-123456")
    service = TelegramCommandService(
        pairing=pairing,
        status_provider=_EmptyStatusProvider(),
    )
    assert service.handle_message(
        "bind", chat_type="private", chat_id=9, user_id=9, bot_id=70, argument="random"
    ) is None
    pairing.issue()
    assert service.handle_message(
        "bind", chat_type="private", chat_id=9, user_id=9, bot_id=70, argument="wrong-code"
    ) is None
    assert service.handle_message(
        "bind", chat_type="group", chat_id=-1, user_id=9,
        bot_id=70,
        argument="synthetic-pairing-code-123456",
    ) is None
    reply = service.handle_message(
        "bind", chat_type="private", chat_id=9, user_id=9,
        bot_id=70,
        argument="synthetic-pairing-code-123456",
    )
    assert reply is not None and "Desktop" in reply.text
    assert pairing.owner_id is None


def test_pairing_is_private_proof_then_local_approval_and_single_use() -> None:
    now = [100.0]
    code = "synthetic-pairing-code-123456"
    manager = PairingManager(clock=lambda: now[0], code_factory=lambda: code)
    challenge = manager.issue()

    assert challenge == code
    assert manager.claim(
        challenge, user_id=43, chat_id=43, chat_type="private", bot_id=70
    ) is PairingResult.PENDING_LOCAL_APPROVAL
    assert manager.owner_id is None
    assert manager.issue() is None
    assert manager.claim(
        challenge, user_id=43, chat_id=43, chat_type="private", bot_id=70
    ) is PairingResult.INVALID
    assert manager.confirm(42) is False
    assert manager.confirm(43) is True
    assert manager.owner_id == 43
    assert manager.owner_bot_id == 70
    assert manager.owner_id_for_bot(70) == 43


def test_pairing_invalidates_on_cancel_expiry_restart_and_token_rotation() -> None:
    now = [100.0]
    manager = PairingManager(clock=lambda: now[0], code_factory=lambda: "synthetic-code-123456")
    for invalidate in (manager.cancel, manager.on_restart, manager.on_token_rotation):
        now[0] += 31
        challenge = manager.issue()
        invalidate()
        assert manager.claim(
            challenge, user_id=4, chat_id=4, chat_type="private", bot_id=70
        ) is PairingResult.INVALID

    now[0] += 31
    challenge = manager.issue()
    now[0] += 301
    assert manager.claim(
        challenge, user_id=4, chat_id=4, chat_type="private", bot_id=70
    ) is PairingResult.EXPIRED


def test_token_rotation_cancels_pending_owner_confirmation() -> None:
    manager = PairingManager(code_factory=lambda: "synthetic-pairing-code-123456")
    challenge = manager.issue()
    assert manager.claim(
        challenge or "", user_id=4, chat_id=4, chat_type="private", bot_id=70
    ) is PairingResult.PENDING_LOCAL_APPROVAL
    manager.on_token_rotation()
    assert manager.pending_user_id is None
    assert manager.confirm(4) is False


def test_pairing_attempts_and_issue_rate_are_bounded() -> None:
    now = [100.0]
    manager = PairingManager(clock=lambda: now[0], code_factory=lambda: "synthetic-code-123456")
    challenge = manager.issue()
    assert manager.issue() is None
    for _ in range(5):
        result = manager.claim(
            "wrong", user_id=1, chat_id=1, chat_type="private", bot_id=70
        )
    assert result is PairingResult.LOCKED
    assert manager.claim(
        challenge, user_id=1, chat_id=1, chat_type="private", bot_id=70
    ) is PairingResult.INVALID
    now[0] += 60
    assert manager.issue() == "synthetic-code-123456"


def test_pairing_code_is_not_exposed_in_repr_or_snapshot() -> None:
    manager = PairingManager(code_factory=lambda: "sentinel-pairing-code")
    manager.issue()
    assert "sentinel-pairing-code" not in repr(manager)
    assert "sentinel-pairing-code" not in repr(manager.snapshot())
    assert manager.claim(
        "not-valid-🔐", user_id=5, chat_id=5, chat_type="private", bot_id=70
    ) is PairingResult.INVALID


def test_pending_pairing_expires_and_snapshot_does_not_report_stale_request() -> None:
    now = [100.0]
    manager = PairingManager(
        clock=lambda: now[0],
        code_factory=lambda: "synthetic-pairing-code-123456",
        ttl_seconds=5,
    )
    code = manager.issue()
    assert manager.claim(
        code or "", user_id=7, chat_id=7, chat_type="private", bot_id=70
    ) is PairingResult.PENDING_LOCAL_APPROVAL
    assert manager.snapshot()["pending_confirmation"] is True
    now[0] += 5
    assert manager.snapshot()["pending_confirmation"] is False
    assert manager.pending_user_id is None
    assert manager.confirm(7) is False


def test_owner_binding_is_scoped_to_bot_identity_across_token_rotation() -> None:
    manager = PairingManager(owner_id=7, owner_bot_id=70)
    assert manager.owner_id_for_bot(70) == 7
    manager.on_token_rotation()
    assert manager.owner_id_for_bot(80) is None
    assert manager.owner_id is None
    assert manager.owner_bot_id is None


def test_owner_binding_survives_token_rotation_for_same_bot_identity() -> None:
    manager = PairingManager(owner_id=7, owner_bot_id=70)
    manager.on_token_rotation()
    assert manager.owner_id_for_bot(70) == 7


def test_pairing_cannot_be_confirmed_without_bot_identity() -> None:
    manager = PairingManager(code_factory=lambda: "synthetic-pairing-code-123456")
    code = manager.issue()
    assert manager.claim(
        code or "", user_id=7, chat_id=7, chat_type="private"
    ) is PairingResult.INVALID
    assert manager.pending_user_id is None
    assert manager.confirm(7) is False


def test_concurrent_pairing_claims_can_only_consume_the_challenge_once() -> None:
    manager = PairingManager(code_factory=lambda: "synthetic-pairing-code-123456")
    challenge = manager.issue()
    barrier = threading.Barrier(3)
    results: list[PairingResult] = []

    def claim(user_id: int) -> None:
        barrier.wait()
        results.append(manager.claim(
            challenge, user_id=user_id, chat_id=user_id, chat_type="private", bot_id=70
        ))

    first = threading.Thread(target=claim, args=(10,))
    second = threading.Thread(target=claim, args=(11,))
    first.start()
    second.start()
    barrier.wait()
    first.join(timeout=2)
    second.join(timeout=2)
    assert results.count(PairingResult.PENDING_LOCAL_APPROVAL) == 1
    assert results.count(PairingResult.INVALID) == 1


def test_rate_limit_retry_after_is_never_shortened() -> None:
    error = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=137)
    assert retry_delay(error, attempt=0, random_value=0.0) == 137


def test_polling_loop_waits_full_retry_after_and_stops_without_shortening_it() -> None:
    class FakeApi:
        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            raise ApiError(ApiErrorKind.RATE_LIMITED, retry_after=137)

        async def close(self) -> None:
            return None

    stop = asyncio.Event()
    delays: list[float] = []

    async def wait(delay: float, stop_event: asyncio.Event) -> None:
        delays.append(delay)
        stop_event.set()

    asyncio.run(run_polling_loop(
        FakeApi(), dispatch=lambda _update: asyncio.sleep(0), stop=stop,
        publish=lambda *_args: None, sleep=wait, jitter=lambda: 0.1,
    ))
    assert delays == [137]


def test_shutdown_cancels_pending_api_request_and_closes_session() -> None:
    class FakeApi:
        closed = False
        cancelled = False

        async def get_me(self) -> None:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            raise AssertionError("polling cannot begin before getMe returns")

        async def close(self) -> None:
            self.closed = True

    async def exercise() -> FakeApi:
        api = FakeApi()
        stop = asyncio.Event()
        task = asyncio.create_task(run_polling_loop(
            api, dispatch=lambda _update: asyncio.sleep(0), stop=stop,
            publish=lambda *_args: None,
        ))
        await asyncio.sleep(0.01)
        stop.set()
        await asyncio.wait_for(task, timeout=1)
        return api

    api = asyncio.run(exercise())
    assert api.cancelled
    assert api.closed


def test_pinned_aiogram_401_409_and_429_are_classified_without_raw_messages() -> None:
    from aiogram.exceptions import (
        TelegramConflictError,
        TelegramRetryAfter,
        TelegramUnauthorizedError,
    )
    from aiogram.methods import GetUpdates

    unauthorized = classify_aiogram_error(
        TelegramUnauthorizedError(GetUpdates(), "sentinel-token-401")
    )
    conflict = classify_aiogram_error(
        TelegramConflictError(GetUpdates(), "sentinel-token-409")
    )
    limited = classify_aiogram_error(
        TelegramRetryAfter(GetUpdates(), "sentinel-token-429", retry_after=137)
    )

    assert unauthorized.kind is ApiErrorKind.UNAUTHORIZED
    assert conflict.kind is ApiErrorKind.CONFLICT
    assert limited.kind is ApiErrorKind.RATE_LIMITED
    assert limited.retry_after == 137
    for error in (unauthorized, conflict, limited):
        assert "sentinel-token" not in str(error)


def test_aiogram_adapter_requests_only_private_message_and_callback_update_types() -> None:
    class FakeSession:
        async def close(self) -> None:
            return None

    class FakeBot:
        session = FakeSession()
        received: dict[str, object] = {}

        async def get_updates(self, **kwargs: object) -> list[object]:
            self.received = kwargs
            return []

    bot = FakeBot()
    asyncio.run(AiogramPollingApi(bot).get_updates(offset=12, timeout=10))
    assert bot.received == {
        "offset": 12,
        "timeout": 10,
        "allowed_updates": ["message", "callback_query"],
    }


def test_aiogram_normalized_exception_does_not_retain_raw_secret_exception() -> None:
    from aiogram.exceptions import TelegramUnauthorizedError
    from aiogram.methods import GetMe

    async def fail() -> object:
        raise TelegramUnauthorizedError(GetMe(), "sentinel-token-in-url")

    async def run() -> ApiError:
        with pytest.raises(ApiError) as caught:
            await AiogramPollingApi._call(fail)
        return caught.value

    safe_error = asyncio.run(run())
    assert safe_error.kind is ApiErrorKind.UNAUTHORIZED
    assert safe_error.__context__ is None
    assert safe_error.__cause__ is None
    assert "sentinel-token" not in repr(safe_error)


@pytest.mark.parametrize("logger_name", ["aiogram.client", "aiohttp.client"])
def test_third_party_log_filter_removes_secret_messages_and_tracebacks(
    logger_name: str,
) -> None:
    logger = logging.getLogger(logger_name)
    suppress_sensitive_library_logs()
    filter_counts = {
        name: len(logging.getLogger(name).filters)
        for name in ("aiogram.client", "aiohttp.client")
    }
    suppress_sensitive_library_logs()
    assert filter_counts == {
        name: len(logging.getLogger(name).filters)
        for name in ("aiogram.client", "aiohttp.client")
    }
    record = logging.LogRecord(
        logger_name, logging.ERROR, __file__, 1,
        "request failed: %s", ("sentinel-token-in-url",), None,
    )
    record.exc_info = (RuntimeError, RuntimeError("sentinel-token-in-traceback"), None)
    assert logger.filters
    assert all(item.filter(record) for item in logger.filters)
    assert record.msg == "Telegram library event suppressed"
    assert record.args == ()
    assert record.exc_info is None
    assert record.exc_text is None


def test_late_child_logger_cannot_emit_token_bearing_message(
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    suppress_sensitive_library_logs()
    logger = logging.getLogger("aiogram.created_after_worker_start")
    logger.setLevel(logging.ERROR)
    logger.error("sentinel-token-in-url")
    assert "sentinel-token" not in capsys.readouterr().err
    assert all("sentinel-token" not in record.getMessage() for record in caplog.records)


def test_send_response_retries_429_once_after_full_retry_after() -> None:
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    attempts = 0
    delays: list[float] = []

    async def send() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise TelegramRetryAfter(
                SendMessage(chat_id=1, text="safe"), "429", retry_after=137
            )

    async def sleep(delay: float) -> None:
        delays.append(delay)

    asyncio.run(send_with_rate_limit_retry(send, sleep=sleep))
    assert attempts == 2
    assert delays == [137.0]


def test_send_response_rate_limit_retry_is_bounded() -> None:
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    attempts = 0
    delays: list[float] = []

    async def send() -> None:
        nonlocal attempts
        attempts += 1
        raise TelegramRetryAfter(
            SendMessage(chat_id=1, text="safe"), "429", retry_after=9
        )

    async def sleep(delay: float) -> None:
        delays.append(delay)

    async def run() -> None:
        with pytest.raises(TelegramRetryAfter):
            await send_with_rate_limit_retry(send, sleep=sleep)

    asyncio.run(run())
    assert attempts == 2
    assert delays == [9.0]


def test_network_backoff_is_bounded_and_jitterable() -> None:
    error = ApiError(ApiErrorKind.NETWORK)
    delays = [retry_delay(error, attempt=i, random_value=0.5) for i in range(10)]
    assert delays[:6] == [1, 2, 4, 8, 16, 30]
    assert all(0 <= delay <= 30 for delay in delays)
    assert retry_delay(error, attempt=1_000_000, random_value=0.5) == 30


@pytest.mark.parametrize("kind", [ApiErrorKind.UNAUTHORIZED, ApiErrorKind.CONFLICT])
def test_authentication_and_polling_conflicts_are_terminal(kind: ApiErrorKind) -> None:
    error = ApiError(kind)
    assert error.terminal


def test_polling_loop_retries_only_transient_errors_then_reports_real_api_success() -> None:
    class FakeApi:
        def __init__(self) -> None:
            self.poll_attempts = 0

        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            self.poll_attempts += 1
            if self.poll_attempts == 1:
                raise ApiError(ApiErrorKind.NETWORK)
            return [_Update(5)]

        async def close(self) -> None:
            return None

    stop = asyncio.Event()
    observed: list[tuple[TelegramState, datetime | None, str | None]] = []
    api = FakeApi()
    asyncio.run(run_polling_loop(
        api,
        dispatch=lambda _update: _dispatch_and_stop(stop),
        stop=stop,
        publish=lambda state, last_success, reason: observed.append(
            (state, last_success, reason)
        ),
        sleep=lambda _delay, _stop: asyncio.sleep(0),
        clock=lambda: datetime(2026, 12, 10, tzinfo=UTC),
        jitter=lambda: 0.5,
    ))
    assert api.poll_attempts == 2
    connected = [item for item in observed if item[0] is TelegramState.CONNECTED]
    assert connected
    assert connected[-1][1] == datetime(2026, 12, 10, tzinfo=UTC)


def test_accumulated_updates_are_processed_in_order_and_acknowledged_by_offset() -> None:
    class FakeApi:
        def __init__(self) -> None:
            self.offsets: list[int | None] = []

        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            self.offsets.append(offset)
            if len(self.offsets) == 1:
                return [_Update(100), _Update(101), _Update(102), _Update(101)]
            stop.set()
            return []

        async def close(self) -> None:
            return None

    async def dispatch(update: _Update) -> None:
        processed.append(update.update_id)

    stop = asyncio.Event()
    processed: list[int] = []
    api = FakeApi()
    asyncio.run(run_polling_loop(
        api,
        dispatch=dispatch,
        stop=stop,
        publish=lambda *_args: None,
        sleep=lambda _delay, _stop: asyncio.sleep(0),
    ))
    assert processed == [100, 101, 102]
    assert api.offsets == [None, 103]


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (ApiErrorKind.UNAUTHORIZED, "invalid_token"),
        (ApiErrorKind.CONFLICT, "polling_conflict"),
    ],
)
def test_polling_loop_does_not_retry_terminal_api_errors(kind: ApiErrorKind, reason: str) -> None:
    class FakeApi:
        async def get_me(self) -> None:
            raise ApiError(kind)

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            raise AssertionError("getUpdates must not run after terminal getMe failure")

        async def close(self) -> None:
            return None

    states: list[tuple[TelegramState, str | None]] = []
    asyncio.run(run_polling_loop(
        FakeApi(),
        dispatch=lambda _update: asyncio.sleep(0),
        stop=asyncio.Event(),
        publish=lambda state, _last, error: states.append((state, error)),
        sleep=lambda _delay, _stop: asyncio.sleep(0),
        clock=lambda: datetime.now(UTC),
        jitter=lambda: 0.5,
    ))
    assert states[-1] == (TelegramState.FAILED, reason)


def test_status_is_not_connected_from_worker_presence_alone() -> None:
    now = datetime.now(UTC)
    stale = TelegramSnapshot(
        enabled=True, state=TelegramState.CONNECTED, worker_alive=True,
        last_success_at=now - timedelta(minutes=5), owner_bound=True,
    )
    assert not stale.is_healthy(now=now, health_ttl=timedelta(seconds=30))
    fresh = TelegramSnapshot(
        enabled=True, state=TelegramState.CONNECTED, worker_alive=True,
        last_success_at=now, owner_bound=True,
    )
    assert fresh.is_healthy(now=now, health_ttl=timedelta(seconds=30))
    future = TelegramSnapshot(
        enabled=True, state=TelegramState.CONNECTED, worker_alive=True,
        last_success_at=now + timedelta(minutes=5), owner_bound=True,
    )
    assert not future.is_healthy(now=now, health_ttl=timedelta(seconds=30))


def test_default_health_ttl_covers_long_poll_request_backoff_and_margin() -> None:
    from easy_finance.desktop.telegram.policy import (
        API_REQUEST_TIMEOUT_SECONDS,
        HEALTH_TTL_MARGIN_SECONDS,
        NETWORK_BACKOFF_MAX_SECONDS,
        POLLING_TIMEOUT_SECONDS,
    )

    assert HEALTH_TTL_SECONDS == (
        POLLING_TIMEOUT_SECONDS + API_REQUEST_TIMEOUT_SECONDS
        + NETWORK_BACKOFF_MAX_SECONDS + HEALTH_TTL_MARGIN_SECONDS
    )
    now = datetime.now(UTC)
    fresh = TelegramSnapshot(
        enabled=True, state=TelegramState.CONNECTED, worker_alive=True,
        last_success_at=now - timedelta(seconds=HEALTH_TTL_SECONDS), owner_bound=True,
    )
    stale = TelegramSnapshot(
        enabled=True, state=TelegramState.CONNECTED, worker_alive=True,
        last_success_at=now - timedelta(seconds=HEALTH_TTL_SECONDS + 1), owner_bound=True,
    )
    assert fresh.is_healthy(now=now)
    assert not stale.is_healthy(now=now)


def test_single_instance_mutex_name_contains_only_token_digest() -> None:
    name = token_mutex_name("123456:sentinel-token")
    assert "sentinel-token" not in name
    assert "123456" not in name
    assert name.startswith("Local\\EasyFinance.Telegram.")


def test_telegram_activity_events_have_only_safe_fixed_fields() -> None:
    class Sink:
        events = []

        def record_telegram_event(self, event: object) -> None:
            self.events.append(event)

    sink = Sink()
    emit_telegram_event(
        sink, TelegramEventType.RETRY, TelegramEventStatus.RETRYING,
        reason=TelegramEventReason.NETWORK_ERROR, duration_ms=25,
    )
    event = sink.events[0]
    assert event.event_type is TelegramEventType.RETRY
    assert event.reason is TelegramEventReason.NETWORK_ERROR
    assert "sentinel" not in repr(event)
    assert not hasattr(event, "user_id")
    assert not hasattr(event, "token")


def test_worker_prevents_second_polling_start_and_releases_lock_after_completion() -> None:
    stop_event_seen = threading.Event()
    runner_release = threading.Event()
    lock = _FakeTokenLock()

    def runner(_token: str, stop_requested: threading.Event, _publish: object) -> None:
        runner_release.wait(timeout=2)
        stop_event_seen.set()

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token",
        runner=runner,
        token_lock=lock,
    )
    assert worker.start()
    assert worker._thread is not None and worker._thread.daemon
    assert not worker.start()
    assert lock.acquired_event.wait(timeout=2)
    assert lock.acquires == 1
    worker.request_stop()
    runner_release.set()
    assert worker.wait(timeout=2)
    assert stop_event_seen.is_set()
    assert lock.releases == 1
    assert lock.acquire_thread == lock.release_thread


def test_late_worker_publish_cannot_replace_stopping_state() -> None:
    entered = threading.Event()
    release = threading.Event()

    def runner(
        _token: str,
        _stop: threading.Event,
        publish: object,
    ) -> None:
        entered.set()
        release.wait(timeout=2)
        publish(TelegramState.CONNECTED, datetime.now(UTC), None)  # type: ignore[operator]

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token",
        runner=runner,
        token_lock=_FakeTokenLock(),
    )
    assert worker.start()
    assert entered.wait(timeout=2)
    worker.request_stop()
    assert worker.snapshot().state is TelegramState.STOPPING
    release.set()
    assert worker.wait(timeout=2)
    assert worker.snapshot().state is TelegramState.STOPPED


def test_session_close_failure_survives_join_and_blocks_second_poller() -> None:
    loop_stop = asyncio.Event()

    class FakeApi:
        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[object]:
            loop_stop.set()
            return []

        async def close(self) -> None:
            raise RuntimeError("synthetic close failure")

    def runner(
        _token: str,
        _thread_stop: threading.Event,
        publish: object,
    ) -> None:
        async def execute() -> None:
            await run_polling_loop(
                FakeApi(),
                dispatch=lambda _update: asyncio.sleep(0),
                stop=loop_stop,
                publish=publish,  # type: ignore[arg-type]
            )

        asyncio.run(execute())
        publish(TelegramState.CONNECTED, datetime.now(UTC), None)  # type: ignore[operator]

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token",
        runner=runner,
        token_lock=_FakeTokenLock(),
    )
    assert worker.start()
    assert worker.wait(timeout=2)
    assert worker.snapshot().state is TelegramState.STOP_FAILED
    assert worker.stop(timeout=0.1) is False
    assert worker.snapshot().reason == "shutdown_error"
    assert worker.set_enabled(False)
    assert worker.snapshot().state is TelegramState.STOP_FAILED
    assert worker.set_enabled(True) is False
    assert worker.snapshot().state is TelegramState.STOP_FAILED
    assert worker.start() is False
    assert worker.restart(timeout=0.1) is False


def test_workers_with_same_token_share_single_instance_lock() -> None:
    runner_release = threading.Event()
    lock = _FakeTokenLock()

    def runner(_token: str, _stop: threading.Event, _publish: object) -> None:
        runner_release.wait(timeout=2)

    first = TelegramWorker(
        token_provider=lambda: "synthetic-token", runner=runner, token_lock=lock
    )
    second = TelegramWorker(
        token_provider=lambda: "synthetic-token", runner=runner, token_lock=lock
    )
    assert first.start()
    assert lock.acquired_event.wait(timeout=2)
    assert second.start()
    assert second.wait(timeout=2)
    assert second.snapshot().reason == "polling_conflict"
    assert lock.acquires == 2
    assert lock.releases == 0
    runner_release.set()
    assert first.wait(timeout=2)
    assert lock.releases == 1


def test_disabled_worker_does_not_read_token_or_start_polling() -> None:
    lock = _FakeTokenLock()
    worker = TelegramWorker(
        token_provider=lambda: (_ for _ in ()).throw(AssertionError("token read")),
        runner=lambda *_args: None,
        token_lock=lock,
        enabled=False,
    )
    assert not worker.start()
    assert worker.snapshot().state is TelegramState.DISABLED
    assert lock.acquires == 0


def test_disabling_running_worker_finishes_in_disabled_state() -> None:
    runner_release = threading.Event()
    lock = _FakeTokenLock()

    def runner(_token: str, _stop: threading.Event, _publish: object) -> None:
        runner_release.wait(timeout=2)

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token", runner=runner, token_lock=lock
    )
    assert worker.start()
    assert lock.acquired_event.wait(timeout=2)
    assert worker.set_enabled(False)
    runner_release.set()
    assert worker.wait(timeout=2)
    assert worker.snapshot().state is TelegramState.DISABLED


def test_worker_failure_is_safe_and_does_not_leak_exception_text() -> None:
    lock = _FakeTokenLock()

    def runner(_token: str, _stop: threading.Event, _publish: object) -> None:
        raise RuntimeError("sentinel-token-from-exception")

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token", runner=runner, token_lock=lock
    )
    assert worker.start()
    assert worker.wait(timeout=2)
    snapshot = worker.snapshot()
    assert snapshot.state is TelegramState.FAILED
    assert snapshot.reason == "worker_error"
    assert "sentinel-token" not in repr(snapshot)
    assert lock.releases == 1


def test_worker_retains_mutex_and_refuses_restart_if_shutdown_times_out() -> None:
    runner_release = threading.Event()
    lock = _FakeTokenLock()

    def runner(_token: str, _stop: threading.Event, _publish: object) -> None:
        runner_release.wait(timeout=2)

    worker = TelegramWorker(
        token_provider=lambda: "synthetic-token",
        runner=runner,
        token_lock=lock,
    )
    assert worker.start()
    assert not worker.stop(timeout=0.01)
    assert worker.snapshot().state is TelegramState.STOP_FAILED
    assert lock.releases == 0
    assert not worker.start()
    runner_release.set()
    assert worker.wait(timeout=2)
    assert lock.releases == 1


class _FakeTokenLock:
    def __init__(self) -> None:
        self.acquires = 0
        self.releases = 0
        self.acquired = False
        self.lock = threading.Lock()
        self.acquired_event = threading.Event()
        self.acquire_thread: int | None = None
        self.release_thread: int | None = None

    def acquire(self, token: str) -> bool:
        assert token == "synthetic-token"
        with self.lock:
            self.acquires += 1
            if self.acquired:
                return False
            self.acquired = True
            self.acquire_thread = threading.get_ident()
            self.acquired_event.set()
            return True

    def release(self) -> None:
        with self.lock:
            self.releases += 1
            self.acquired = False
            self.release_thread = threading.get_ident()


class _EmptyStatusProvider:
    def snapshot(self) -> OperationalSnapshot:
        return OperationalSnapshot(True, None, "LOCKED", None, None, None)


class _Update:
    def __init__(self, update_id: int) -> None:
        self.update_id = update_id


async def _dispatch_and_stop(stop: asyncio.Event) -> None:
    stop.set()


def test_failed_update_is_not_acknowledged_and_can_be_replayed() -> None:
    stop = asyncio.Event()
    update = _Update(42)
    offsets: list[int | None] = []
    dispatch_attempts = 0

    class FakeApi:
        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[_Update]:
            offsets.append(offset)
            return [update]

        async def close(self) -> None:
            pass

    async def dispatch(_update: _Update) -> None:
        nonlocal dispatch_attempts
        dispatch_attempts += 1
        if dispatch_attempts == 1:
            raise RuntimeError("synthetic handler failure")
        stop.set()

    asyncio.run(run_polling_loop(
        FakeApi(),
        dispatch=dispatch,
        stop=stop,
        publish=lambda *_args: None,
        sleep=lambda _delay, _stop: asyncio.sleep(0),
    ))

    assert dispatch_attempts == 2
    assert offsets == [None, None]


def test_unprocessable_update_retries_with_backoff_then_skips_and_continues() -> None:
    stop = asyncio.Event()
    offsets: list[int | None] = []
    delays: list[float] = []
    reasons: list[str | None] = []
    bad_update = _Update(42)
    next_update = _Update(43)

    class FakeApi:
        async def get_me(self) -> None:
            return None

        async def get_updates(self, *, offset: int | None, timeout: int) -> list[_Update]:
            offsets.append(offset)
            if offset is not None and offset > bad_update.update_id:
                return [next_update]
            return [bad_update]

        async def close(self) -> None:
            pass

    async def dispatch(update: _Update) -> None:
        if update.update_id == bad_update.update_id:
            raise RuntimeError("synthetic unprocessable update")
        stop.set()

    async def sleep(delay: float, _stop: asyncio.Event) -> None:
        delays.append(delay)

    asyncio.run(run_polling_loop(
        FakeApi(),
        dispatch=dispatch,
        stop=stop,
        publish=lambda _state, _last_success, reason: reasons.append(reason),
        sleep=sleep,
        jitter=lambda: 0.5,
    ))

    assert delays == [1.0, 2.0]
    assert offsets == [None, None, None, 43]
    assert "handler_error" in reasons
    assert "update_skipped" in reasons



def test_owner_can_read_and_change_only_non_sensitive_notification_preferences() -> None:
    states = {
        NotificationKind.BALANCE: True,
        NotificationKind.SYNC_SUCCESS: False,
        NotificationKind.SYNC_FAILED: True,
        NotificationKind.PURCHASE: True,
        NotificationKind.INCOMING: True,
        NotificationKind.TRANSFER: True,
        NotificationKind.REFUND: True,
        NotificationKind.TECHNICAL: False,
        NotificationKind.MCP: True,
        NotificationKind.TELEGRAM: True,
        NotificationKind.BANK_AUTH: True,
    }
    writes: list[tuple[NotificationKind, bool]] = []

    def set_notification(kind: NotificationKind, enabled: bool) -> None:
        writes.append((kind, enabled))
        states[kind] = enabled

    class StatusProvider:
        def snapshot(self) -> OperationalSnapshot:
            return OperationalSnapshot(True, True, "LOCKED", None, None, None)

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        notification_states=lambda: tuple(states.items()),
        set_notification=set_notification,
    )
    reply = service.handle_callback(
        "v1:notifications:0",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert reply is not None
    assert len(reply.notification_buttons) == 10
    assert all("bank_auth" not in callback for _, callback in reply.notification_buttons)

    callback = reply.notification_buttons[0][1]
    denied = service.handle_callback(
        callback, chat_type="private", chat_id=8, user_id=8, bot_id=70
    )
    assert denied is None
    assert writes == []

    changed = service.handle_callback(
        callback, chat_type="private", chat_id=7, user_id=7, bot_id=70
    )
    assert changed is not None
    assert writes == [(NotificationKind.BALANCE, False)]
    assert states[NotificationKind.BALANCE] is False


def test_notification_toggle_rejects_stale_and_invalid_callbacks() -> None:
    states = {NotificationKind.BALANCE: True}
    writes: list[tuple[NotificationKind, bool]] = []

    def set_notification(kind: NotificationKind, enabled: bool) -> None:
        writes.append((kind, enabled))
        states[kind] = enabled

    class StatusProvider:
        def snapshot(self) -> OperationalSnapshot:
            return OperationalSnapshot(True, True, "LOCKED", None, None, None)

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        notification_states=lambda: tuple(states.items()),
        set_notification=set_notification,
    )
    stale = service.handle_callback(
        "v1:n:balance:off:on",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert stale is not None and "устарела" in stale.text
    assert writes == []

    invalid = service.handle_callback(
        "v1:n:bank_auth:on:off",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert invalid is None
    assert writes == []



def test_owner_can_pause_change_safe_sync_preferences_and_request_refresh() -> None:
    config = {"mode": SyncMode.HYBRID, "interval": 900, "paused": False}
    applied: list[tuple[SyncMode, int]] = []
    pause_calls: list[bool] = []
    refresh_requests: list[bool] = []

    class StatusProvider:
        def snapshot(self) -> OperationalSnapshot:
            return OperationalSnapshot(True, True, "LOCKED", None, None, None)

    def set_sync_preferences(mode: SyncMode, interval: int) -> None:
        config["mode"] = mode
        config["interval"] = interval
        applied.append((mode, interval))

    def set_paused(paused: bool) -> None:
        config["paused"] = paused
        pause_calls.append(paused)

    def request_sync() -> bool:
        refresh_requests.append(True)
        return True

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        sync_preferences=lambda: (
            config["mode"],
            config["interval"],
            config["paused"],
        ),
        set_sync_preferences=set_sync_preferences,
        set_sync_paused=set_paused,
        request_sync=request_sync,
    )
    view = service.handle_callback(
        "v1:settings:0",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert view is not None
    assert view.section == "settings"
    assert len(view.settings_buttons) == 10

    changed = service.handle_callback(
        "v1:s:mode:hybrid:on_demand",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert changed is not None
    assert applied == [(SyncMode.ON_DEMAND, 900)]

    changed = service.handle_callback(
        "v1:s:interval:900:1800",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert changed is not None
    assert applied[-1] == (SyncMode.ON_DEMAND, 1800)

    changed = service.handle_callback(
        "v1:s:pause:off:on",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert changed is not None
    assert pause_calls == [True]

    changed = service.handle_callback(
        "v1:s:refresh",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert changed is not None and "принят" in changed.text
    assert refresh_requests == [True]


def test_sync_settings_reject_stale_and_unapproved_interval_callbacks() -> None:
    config = {"mode": SyncMode.SCHEDULED, "interval": 900, "paused": False}
    applied: list[tuple[SyncMode, int]] = []

    class StatusProvider:
        def snapshot(self) -> OperationalSnapshot:
            return OperationalSnapshot(True, True, "LOCKED", None, None, None)

    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        sync_preferences=lambda: (
            config["mode"],
            config["interval"],
            config["paused"],
        ),
        set_sync_preferences=lambda mode, interval: applied.append((mode, interval)),
        set_sync_paused=lambda _paused: None,
        request_sync=lambda: False,
    )
    stale = service.handle_callback(
        "v1:s:mode:hybrid:on_demand",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert stale is not None and "устарела" in stale.text
    invalid_interval = service.handle_callback(
        "v1:s:interval:900:86400",
        chat_type="private",
        chat_id=7,
        user_id=7,
        bot_id=70,
    )
    assert invalid_interval is not None
    assert applied == []

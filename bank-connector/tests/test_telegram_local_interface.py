import sqlite3
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, Message

from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
from easy_finance.desktop.sync_summary import sync_notice, sync_summary_data
from easy_finance.desktop.telegram import desktop_controller
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.finance import OperationNotice, TelegramFinanceReader, safe_text
from easy_finance.desktop.telegram.handlers import (
    OperationalSnapshot,
    TelegramCommandService,
    build_router,
)
from easy_finance.desktop.telegram.notification_store import NotificationStore
from easy_finance.desktop.telegram.notifications import (
    NotificationKind,
    OperationalNotifications,
    in_quiet_hours,
    operation_notification,
)
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.financial_domain.engine import Direction, Fact, Kind, Status
from easy_finance.financial_domain.orchestrator import FlowBatch, FlowQuery, FlowRow
from easy_finance.storage.repository import SQLiteRepository

_SYNTHETIC_NUMBER = "0" * 16

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)
OWNER = dict(chat_type="private", chat_id=7, user_id=7, bot_id=70)


def database(path, count=0):
    SQLiteRepository(path)
    with sqlite3.connect(path) as db:
        db.execute(
            """INSERT INTO accounts
            (id,connection_id,institution_id,name,account_type,currency,updated_at)
            VALUES ('account','local','tbank',?,'debit','RUB',?)""",
            ("Synthetic " + _SYNTHETIC_NUMBER, NOW.isoformat()),
        )
        db.execute(
            """INSERT INTO historical_imports
            (import_id,source_kind,imported_at,rows_total,rows_new,rows_matched,
             rows_ambiguous,rows_conflict,importer_version)
            VALUES ('test','synthetic',?,0,0,0,0,0,'test')""",
            (NOW.isoformat(),),
        )
        for i in range(count):
            db.execute(
                """INSERT INTO transactions
                (id,dedupe_key,account_id,occurred_at,amount,currency,direction,description,
                 status,is_internal_transfer,imported_at,identity_uncertain,analytics_included)
                VALUES (?,?,'account',?,?,?,'out',?,'ok',0,?,0,1)""",
                (
                    str(i),
                    f"key-{i}",
                    (NOW - timedelta(minutes=i)).isoformat(),
                    "10.25",
                    "RUB" if i % 2 else "USD",
                    "Shop " + _SYNTHETIC_NUMBER,
                    NOW.isoformat(),
                ),
            )
            db.execute(
                """INSERT INTO transaction_source_attributes
                (transaction_id,import_id,attributes_json,source_fingerprint)
                VALUES (?,'test','{"default_category":"Продукты"}',?)""",
                (str(i), f"fp-{i}"),
            )


class StatusProvider:
    def snapshot(self):
        return OperationalSnapshot(True, False, "LOCKED", None, None, None)


def notice(identity="new", status="booked", at=NOW):
    return OperationNotice(identity, status, Kind.PURCHASE, "synthetic", Decimal("10"), at)


def test_local_views_pagination_privacy_and_owner_gate(tmp_path):
    path = tmp_path / "finance.sqlite3"
    database(path, 23)
    reader = TelegramFinanceReader(path, clock=lambda: NOW)
    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        finance=reader,
    )
    for command in (
        "start",
        "menu",
        "today",
        "week",
        "month",
        "transactions",
        "accounts",
        "status",
        "help",
    ):
        assert service.handle_message(command, **OWNER) is not None
        assert service.handle_message(command, **{**OWNER, "user_id": 8}) is None
        assert service.handle_message(command, **{**OWNER, "chat_type": "group"}) is None
    for section in (
        "today",
        "week",
        "month",
        "transactions",
        "accounts",
        "status",
        "sync",
        "access",
        "help",
        "notifications",
        "settings",
    ):
        action = f"v1:{section}:0"
        assert service.handle_callback(action, **OWNER) is not None
        assert service.handle_callback(action, **{**OWNER, "user_id": 8}) is None
    first = service.handle_callback("v1:transactions:0", **OWNER)
    second = service.handle_callback("v1:transactions:1", **OWNER)
    last = service.handle_callback("v1:transactions:2", **OWNER)
    assert first.next and not first.previous
    assert second.next and second.previous
    assert last.previous and not last.next
    assert f'{_SYNTHETIC_NUMBER}' not in first.text + reader.view("accounts").text
    assert service.handle_callback("v1:transactions:-1", **OWNER) is None
    assert service.handle_callback("v1:sql:0", **OWNER) is None
    assert service.handle_callback("v1:transactions:99999", **OWNER) is not None
    summary = reader.view("today").text
    assert "RUB" in summary and "USD" in summary and "не подтверждена" in summary
    assert service.handle_callback("v1:today:0", **{**OWNER, "bot_id": 71}) is None
    assert "MCP" not in summary
    assert safe_text("<test> 1234 5678 9012 3456") == "<test> ••••"


def test_empty_missing_and_old_data_are_explicit(tmp_path):
    path = tmp_path / "empty.sqlite3"
    assert "недоступны" in TelegramFinanceReader(path).view("today").text
    database(path)
    reader = TelegramFinanceReader(path, clock=lambda: NOW)
    assert "Нет данных" in reader.view("today").text
    assert "пока нет" in reader.view("transactions").text
    assert "Полнота" in reader.view("accounts").text


def test_summary_excludes_transfers_refunds_and_rounding(tmp_path, monkeypatch):
    reader = TelegramFinanceReader(tmp_path / "unused.sqlite3", clock=lambda: NOW)
    day = NOW.astimezone(reader.zone).date()
    rows = []
    for key, kind, direction, amount, currency in (
        ("purchase", Kind.PURCHASE, Direction.OUT, "100", "RUB"),
        ("refund", Kind.REFUND, Direction.IN, "30", "RUB"),
        ("transfer", Kind.TRANSFER, Direction.OUT, "50", "RUB"),
        ("rounding", Kind.TECHNICAL, Direction.OUT, "0.01", "RUB"),
        ("saving", Kind.SAVINGS, Direction.OUT, "40", "RUB"),
        ("usd", Kind.PURCHASE, Direction.OUT, "2", "USD"),
    ):
        fact = Fact(
            key,
            "account",
            "tbank",
            NOW,
            Decimal(amount),
            currency,
            direction,
            Status.BOOKED,
            hint=kind,
        )
        rows.append(FlowRow(fact, day))
    batch = FlowBatch(
        FlowQuery(day, day + timedelta(days=1), reader.zone.key),
        tuple(rows),
        tuple(r.fact.id for r in rows),
        frozenset({"RUB", "USD"}),
        False,
        "synthetic",
    )
    monkeypatch.setattr(reader, "_batch", lambda *_args: batch)
    summary = reader.view("today").text
    assert "Расходы · 100 ₽" in summary
    assert "Расходы · 2 USD" in summary
    assert "Доходы · 0 ₽" in summary
    assert "Возвраты · 30 ₽" in summary
    assert "Накопления и инвестиции · 40 ₽" in summary
    notices = {item.identity: item for item in reader.operations()}
    assert notices["transfer"].notifiable
    assert notices["rounding"].notifiable


def test_old_data_is_marked_stale(tmp_path):
    path = tmp_path / "finance.sqlite3"
    database(path, 1)
    reader = TelegramFinanceReader(path, clock=lambda: NOW + timedelta(days=3))
    assert "устаревшими" in reader.view("week").text


def test_delivery_baseline_status_restart_and_owner_change(tmp_path):
    path = tmp_path / "journal.sqlite3"
    store = NotificationStore(path)
    owner = (7, 70)
    enabled = lambda _: True  # noqa: E731
    old = notice("old", at=NOW - timedelta(days=1))
    pending = notice("pending", "pending", NOW - timedelta(minutes=1))
    assert not store.observe(owner, [old, pending], now=NOW.timestamp(), enabled=enabled)
    new = notice()
    booked = notice("pending", "booked", NOW - timedelta(minutes=1))
    candidates = store.observe(owner, [old, new, booked], now=NOW.timestamp(), enabled=enabled)
    assert len(candidates) == 2
    event = next(k for k, v in candidates.items() if v.identity == "new")
    assert store.claim(owner, event)
    assert not store.claim(owner, event)
    store.finish(owner, event, state="sent", reason="ok", now=NOW.timestamp())
    restarted = NotificationStore(path)
    restarted.recover_interrupted()
    assert event not in restarted.observe(
        owner, [new, booked], now=NOW.timestamp(), enabled=enabled
    )
    assert not restarted.observe((8, 70), [new, booked], now=NOW.timestamp(), enabled=enabled)
    assert not restarted.claim(owner, event)
    assert not restarted.observe(None, [new], now=NOW.timestamp(), enabled=enabled)


def test_rate_limit_ambiguous_shutdown_and_disabled(tmp_path):
    store = NotificationStore(tmp_path / "journal.sqlite3")
    owner = (7, 70)
    enabled = lambda _: True  # noqa: E731
    now = NOW.timestamp()
    store.observe(owner, [], now=now, enabled=enabled)
    a, b = notice("a"), notice("b")
    events = store.observe(owner, [a, b], now=now, enabled=enabled)
    first, second = events
    assert store.claim(owner, first)
    store.finish(owner, first, state="pending", reason="rate_limited", now=now, delay=60)
    assert not store.observe(owner, [a, b], now=now + 30, enabled=enabled)
    assert first in store.observe(owner, [a, b], now=now + 60, enabled=enabled)
    assert store.claim(owner, first)
    store.recover_interrupted()
    remaining = store.observe(owner, [a, b], now=now + 61, enabled=enabled)
    assert first not in remaining and second in remaining
    assert not store.observe(owner, [a, b], now=now + 62, enabled=lambda _: False)
    assert not store.observe(owner, [a, b], now=now + 63, enabled=enabled)


def test_retry_limit_and_preferences(tmp_path):
    store = NotificationStore(tmp_path / "journal.sqlite3")
    owner = (7, 70)
    enabled = lambda _: True  # noqa: E731
    store.observe(owner, [], now=NOW.timestamp(), enabled=enabled)
    operation = notice()
    for attempt in range(3):
        now = NOW.timestamp() + attempt * 10
        event = next(iter(store.observe(owner, [operation], now=now, enabled=enabled)))
        assert store.claim(owner, event)
        store.finish(owner, event, state="pending", reason="rate_limited", now=now, delay=10)
    assert not store.observe(owner, [operation], now=NOW.timestamp() + 40, enabled=enabled)
    settings = DesktopSettings(tmp_path / "settings.json")
    assert not settings.telegram_notification_enabled(NotificationKind.TECHNICAL)
    assert not settings.telegram_notification_enabled(NotificationKind.SYNC_SUCCESS)
    settings.set_telegram_preferences("100.50", "22:00", "07:00", "Europe/Moscow")
    assert DesktopSettings(settings.path).telegram_preferences() == (
        "100.50",
        "22:00",
        "07:00",
        "Europe/Moscow",
    )
    with pytest.raises(ValueError):
        settings.set_telegram_preferences("-1", "", "", "Europe/Moscow")
    assert in_quiet_hours(datetime(2026, 12, 19, 20, tzinfo=UTC), "22:00", "07:00", "Europe/Moscow")
    assert not in_quiet_hours(NOW, "22:00", "07:00", "Europe/Moscow")
    assert operation_notification(Kind.REFUND) == NotificationKind.REFUND
    assert operation_notification(Kind.TECHNICAL) == NotificationKind.TECHNICAL
    assert operation_notification(Kind.UNRESOLVED) is None


def test_partial_summary_and_channel_transitions():
    summary = sync_summary_data(
        {
            "status": "partial",
            "accounts": 11,
            "operations": 338,
            "account_rejection_counts": {"missing_currency": 4},
            "last_error_message": "SECRET",
        }
    )
    text = sync_notice(summary)
    assert "частичная" in text and "338" in text and "4" in text and "SECRET" not in text
    assert "не установлена" in sync_notice(None)
    policy = OperationalNotifications()
    policy.observe_channels(mcp_ready=True, telegram_healthy=True)
    policy.observe_channels(mcp_ready=False, telegram_healthy=False)
    assert policy.peek() == NotificationKind.MCP
    policy.acknowledge()
    policy.observe_channels(mcp_ready=False, telegram_healthy=True)
    assert policy.peek() is None


def test_worker_retries_only_known_unsent_and_never_ambiguous(tmp_path, monkeypatch):
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    credentials = MagicMock()
    credentials.get_for.return_value = "synthetic-token"
    controller = desktop_controller.TelegramDesktopController(
        settings=settings,
        credentials=credentials,
        coordinator=LocalSyncCoordinator(tmp_path / "state.json"),
        status_provider=StatusProvider(),
        database=tmp_path / "finance.sqlite3",
    )
    controller.worker = MagicMock()
    controller.worker.snapshot.return_value.is_healthy.return_value = True
    controller._observe_bot_identity(70)
    with monkeypatch.context() as quiet:
        quiet.setattr(desktop_controller, "in_quiet_hours", lambda *_args: True)
        assert not controller.queue_notification(NotificationKind.BANK_AUTH)
    now = time.time()
    operations = [
        notice("limited", at=datetime.fromtimestamp(now, UTC)),
        notice("ambiguous", at=datetime.fromtimestamp(now, UTC)),
    ]
    monkeypatch.setattr(
        desktop_controller,
        "TelegramFinanceReader",
        lambda *_a, **_kw: MagicMock(operations=lambda: operations),
    )
    controller._delivery_store.observe((7, 70), [], now=now - 1, enabled=lambda _: True)
    calls = []

    async def send(_token, _owner, _bot, text, **_kwargs):
        calls.append(text)
        if len(calls) == 1:
            raise ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
        return False

    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", send)
    controller._deliver_financial_notifications(test=False)
    assert len(calls) == 1
    assert not controller._delivery_store.observe(
        (7, 70), operations, now=time.time(), enabled=lambda _: True
    )
    # Advance only the synthetic journal's cooldown.
    with sqlite3.connect(controller._delivery_store.path) as db:
        db.execute("UPDATE telegram_delivery_meta SET blocked_until=0")
        db.execute("UPDATE telegram_delivery SET due=0")
    controller._deliver_financial_notifications(test=False)
    assert len(calls) == 3
    controller._deliver_financial_notifications(test=False)
    assert len(calls) == 3


def test_callback_edits_without_sending_on_stale_or_unchanged(monkeypatch):
    service = TelegramCommandService(pairing=PairingManager(owner_id=7, owner_bot_id=70),
                                     status_provider=StatusProvider())
    router = build_router(service)
    message = Message.model_construct(chat=Chat(id=7, type="private"), message_id=1,
                                      date=NOW).as_(SimpleNamespace(id=70))
    query = SimpleNamespace(message=message, from_user=SimpleNamespace(id=7),
                            data="menu", answer=AsyncMock())
    edit = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="not modified"))
    monkeypatch.setattr(Message, "edit_text", edit)
    import asyncio

    callback = router.callback_query.handlers[0].callback
    asyncio.run(callback(query))
    assert edit.await_count == 1
    markup = edit.await_args.kwargs["reply_markup"]
    assert [len(row) for row in markup.inline_keyboard] == [3, 3, 2, 2, 1]
    query.answer.side_effect = TelegramBadRequest(method=MagicMock(), message="expired")
    asyncio.run(callback(query))
    assert edit.await_count == 1

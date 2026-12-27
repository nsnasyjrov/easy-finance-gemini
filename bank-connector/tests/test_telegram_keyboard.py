import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from easy_finance.desktop.telegram.aiogram_adapter import AiogramPollingApi
from easy_finance.desktop.telegram.finance import TelegramFinanceReader, money
from easy_finance.desktop.telegram.handlers import (
    OperationalSnapshot,
    TelegramCommandService,
    build_router,
)
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.desktop.telegram.presentation import BOT_COMMANDS, NAVIGATION, persistent_keyboard
from easy_finance.storage.repository import SQLiteRepository

OWNER = dict(chat_type="private", chat_id=7, user_id=7, bot_id=70)
NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)


class StatusProvider:
    def snapshot(self):
        return OperationalSnapshot(True, False, "LOCKED", None, None, None)


def service(finance=None):
    return TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=StatusProvider(),
        finance=finance,
    )


def test_persistent_keyboard_and_owner_gated_routes():
    keyboard = persistent_keyboard()
    assert keyboard.resize_keyboard and keyboard.is_persistent
    assert [[b.text for b in row] for row in keyboard.keyboard] == [
        [label for label, _ in row] for row in NAVIGATION
    ]
    commands = service()
    assert commands.handle_message("start", **OWNER).persistent_keyboard
    assert commands.handle_message("menu", **OWNER).persistent_keyboard
    for row in NAVIGATION:
        for label, _ in row:
            response = commands.handle_text(label, **OWNER)
            assert response is not None and not response.persistent_keyboard
            assert commands.handle_text(label, **{**OWNER, "user_id": 8}) is None
            assert commands.handle_text(label, **{**OWNER, "chat_type": "group"}) is None
    assert commands.handle_text("что это", **OWNER).show_menu
    assert commands.handle_text("что это", **{**OWNER, "chat_id": 8}) is None
    assert commands.handle_message("start", **{**OWNER, "user_id": 8}) is None


def test_balance_partial_currencies_and_timezone(tmp_path):
    path = tmp_path / "finance.sqlite3"
    SQLiteRepository(path)
    with sqlite3.connect(path) as db:
        for i, currency in enumerate(("RUB", "USD", "RUB")):
            db.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(i),
                    "local",
                    "tbank",
                    f"Synthetic {i}",
                    "debit",
                    currency,
                    None,
                    NOW.isoformat(),
                ),
            )
        for i, currency, amount in ((0, "RUB", "12345.67"), (1, "USD", "20.10")):
            db.execute(
                "INSERT INTO balance_snapshots "
                "(id,sync_run_id,account_id,available_balance,available_currency,as_of) "
                "VALUES (?,?,?,?,?,?)",
                (str(i), "run", str(i), amount, currency, NOW.isoformat()),
            )
        db.execute(
            """INSERT INTO sync_runs
            (id,started_at,completed_at,status,accounts_status,operations_status,
             accounts_complete,operations_complete,account_rows_received,accounts_parsed,
             operation_rows_received,operations_parsed,operations_unusable,identity_conflicts)
            VALUES ('run',?,?,'partial','partial','success',0,1,3,3,0,0,0,0)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
    reader = TelegramFinanceReader(path, timezone="Europe/Moscow", clock=lambda: NOW)
    view = reader.view("balance")
    assert "12\u202f345,67 ₽" in view.text and "20,10 USD" in view.text
    assert "2 из 3" in view.text and "неполные" in view.text
    assert "15:00" in view.text
    assert money(Decimal("-1234567.89"), "EUR") == "-1\u202f234\u202f567,89 EUR"
    assert service(reader).handle_text("💰 Баланс", **OWNER).text == view.text


def test_empty_balance_and_pagination(tmp_path):
    path = tmp_path / "empty.sqlite3"
    SQLiteRepository(path)
    reader = TelegramFinanceReader(path, clock=lambda: NOW)
    assert "неполные" in reader.view("balance").text
    assert "недоступны" in reader.view("balance").text
    with sqlite3.connect(path) as db:
        for i in range(12):
            db.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(i),
                    "local",
                    "tbank",
                    f"Synthetic {i:02}",
                    "debit",
                    "RUB",
                    None,
                    NOW.isoformat(),
                ),
            )
    assert reader.view("accounts").next
    last = reader.view("accounts", 99999)
    assert last.page == 1 and last.previous and not last.next
    reply = service(reader).handle_callback("v1:accounts:99999", **OWNER)
    assert reply.page == 1 and reply.previous


def test_metadata_is_best_effort_and_attempted_once():
    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(id=70)),
        set_my_commands=AsyncMock(side_effect=RuntimeError("synthetic")),
        set_my_description=AsyncMock(),
        set_my_short_description=AsyncMock(),
    )
    api = AiogramPollingApi(bot, configure_metadata=True)

    async def run():
        assert (await api.get_me()).id == 70
        assert (await api.get_me()).id == 70

    asyncio.run(run())
    assert bot.set_my_commands.await_count == 1
    assert [c.command for c in bot.set_my_commands.await_args.args[0]] == [
        command for command, _ in BOT_COMMANDS
    ]
    bot.set_my_description.assert_awaited_once()
    bot.set_my_short_description.assert_awaited_once()


def test_router_attaches_keyboard_only_to_start_and_gates_text():
    router = build_router(service())
    callbacks = {handler.callback.__name__: handler.callback for handler in router.message.handlers}
    message = SimpleNamespace(
        chat=SimpleNamespace(type="private", id=7),
        from_user=SimpleNamespace(id=7),
        bot=SimpleNamespace(id=70),
        sender_chat=None,
        text="/start",
        answer=AsyncMock(),
    )

    async def run():
        await callbacks["start_handler"](message)
        markup = message.answer.await_args.kwargs["reply_markup"]
        assert markup.is_persistent
        message.answer.reset_mock()
        message.text = "☀️ Сегодня"
        await callbacks["text_handler"](message)
        assert message.answer.await_count == 1
        markup = message.answer.await_args.kwargs["reply_markup"]
        assert hasattr(markup, "inline_keyboard")
        message.answer.reset_mock()
        message.from_user.id = 8
        await callbacks["text_handler"](message)
        message.answer.assert_not_awaited()

    asyncio.run(run())

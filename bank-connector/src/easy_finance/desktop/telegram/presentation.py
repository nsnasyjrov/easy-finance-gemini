"""Telegram navigation labels and Bot API metadata."""

from __future__ import annotations

from aiogram.types import BotCommand, KeyboardButton, ReplyKeyboardMarkup

NAVIGATION = (
    (("☀️ Сегодня", "today"), ("📊 Неделя", "week"), ("🗓 Месяц", "month")),
    (("🧾 Операции", "transactions"), ("💳 Счета", "accounts"), ("💰 Баланс", "balance")),
    (
        ("🔄 Синхронизация", "sync"),
        ("🔔 Уведомления", "notifications"),
        ("⚙️ Настройки", "settings"),
    ),
)
TEXT_ROUTES = {label: route for row in NAVIGATION for label, route in row}
BOT_COMMANDS = (
    ("start", "Открыть меню"),
    ("menu", "Главное меню"),
    ("today", "Сегодня"),
    ("week", "Неделя"),
    ("month", "Месяц"),
    ("transactions", "Последние операции"),
    ("accounts", "Счета"),
    ("balance", "Баланс"),
    ("status", "Состояние приложения"),
    ("help", "Помощь"),
)
BOT_DESCRIPTION = (
    "Easy Finance показывает локальные финансовые сводки, операции, счета "
    "и состояние синхронизации. Доступ только для привязанного владельца."
)
BOT_SHORT_DESCRIPTION = "Локальные финансовые сводки Easy Finance"


def persistent_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label, _ in row] for row in NAVIGATION],
        resize_keyboard=True,
        is_persistent=True,
    )


def bot_commands() -> list[BotCommand]:
    return [
        BotCommand(command=command, description=description)
        for command, description in BOT_COMMANDS
    ]

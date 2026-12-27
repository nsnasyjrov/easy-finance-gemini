from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from easy_finance.desktop.settings import DesktopSettings
from easy_finance.desktop.telegram.finance import TelegramFinanceReader
from easy_finance.desktop.telegram.handlers import (
    OperationalSnapshot,
    TelegramCommandService,
    build_router,
)
from easy_finance.desktop.telegram.pairing import PairingManager
from easy_finance.desktop.telegram.priority_accounts import (
    priority_balance_notice,
    resolve_priority_account_ids,
)
from easy_finance.storage.repository import SQLiteRepository

OWNER = dict(chat_type="private", chat_id=7, user_id=7, bot_id=70)
NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)


def account(
    account_id: str,
    name: str,
    *,
    institution_id: str = "tbank",
    account_type: str = "Current",
    currency: str = "RUB",
) -> dict[str, str]:
    return {
        "id": account_id,
        "name": name,
        "institution_id": institution_id,
        "account_type": account_type,
        "currency": currency,
    }


def test_priority_account_resolution_is_exact_and_excludes_other_currencies(tmp_path) -> None:
    rows = [
        account("synthetic-base", "Example Daily"),
        account("synthetic-alt", "Example Credit"),
        account("synthetic-eur", "Example Credit", currency="EUR"),
        account("synthetic-pln", "Example Credit", currency="PLN"),
        account("synthetic-debit", "Example Credit", account_type="Debit"),
        account("synthetic-other-bank", "Example Credit", institution_id="other"),
    ]

    resolved = resolve_priority_account_ids(rows, {})

    assert resolved.account_ids == {"b": "synthetic-base", "k": "synthetic-alt"}
    assert resolved.reasons == {}
    settings = DesktopSettings(tmp_path / "synthetic-settings.json")
    settings.set_telegram_priority_account_ids(resolved.account_ids)
    assert DesktopSettings(settings.path).telegram_priority_account_ids() == resolved.account_ids


def test_missing_or_ambiguous_targets_are_not_approximated() -> None:
    resolved = resolve_priority_account_ids(
        [
            account("synthetic-base-one", "Example Daily"),
            account("synthetic-base-two", "Example Daily"),
        ],
        {"b": "synthetic-base-one"},
    )
    assert resolved.account_ids == {}
    assert resolved.reasons == {
        "b": "priority_account_ambiguous",
        "k": "priority_account_not_found",
    }


def test_balance_notice_filters_accounts_and_marks_only_other_account_gaps() -> None:
    rows = [
        {
            "account_id": "synthetic-base",
            "available_balance": "1234.50",
            "available_currency": "RUB",
        },
        {
            "account_id": "synthetic-alt",
            "own_funds": "500",
            "own_funds_currency": "RUB",
        },
        {
            "account_id": "synthetic-private",
            "available_balance": "987654321",
            "available_currency": "RUB",
        },
    ]
    notice = priority_balance_notice(
        rows,
        {"b": "synthetic-base", "k": "synthetic-alt"},
        {},
        other_accounts_incomplete=True,
    )
    assert "Example Daily · 1 234,50 ₽" in notice.text
    assert "Example Credit · 500 ₽" in notice.text
    assert "По остальным счетам данные неполные." in notice.text
    assert "987654321" not in notice.text
    assert "synthetic-" not in notice.text

    missing_amount = priority_balance_notice(
        [{"account_id": "synthetic-base"}, rows[1]],
        {"b": "synthetic-base", "k": "synthetic-alt"},
        {},
        other_accounts_incomplete=True,
    )
    assert (
        'Example Daily · баланс недоступен · сумма или валюта не подтверждена'
    ) in missing_amount.text
    assert "По остальным счетам данные неполные." not in missing_amount.text

    missing_target = priority_balance_notice(
        [rows[0]],
        {"b": "synthetic-base", "k": "synthetic-alt"},
        {},
        other_accounts_incomplete=True,
    )
    assert "Example Credit · баланс недоступен · не обновлён в этом цикле" in missing_target.text
    assert "По остальным счетам данные неполные." not in missing_target.text


def _insert_transaction(
    repository: SQLiteRepository,
    *,
    transaction_id: str,
    account_id: str,
    occurred_at: datetime,
    description: str,
    amount: str,
) -> None:
    with repository._connect() as db:
        db.execute(
            """INSERT INTO transactions
            (id,dedupe_key,account_id,occurred_at,amount,currency,direction,category,
             description,status,is_internal_transfer,imported_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                transaction_id,
                f"synthetic-dedupe-{transaction_id}",
                account_id,
                occurred_at.isoformat(),
                amount,
                "RUB",
                "out",
                None,
                description,
                "OK",
                0,
                NOW.isoformat(),
            ),
        )


def test_latest_priority_operations_are_filtered_sorted_bounded_and_sanitized(tmp_path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    repository = SQLiteRepository(database)
    with repository._connect() as db:
        for account_id, name in (
            ("synthetic-base", "Example Daily"),
            ("synthetic-alt", "Example Credit"),
            ("synthetic-other", "Other"),
        ):
            db.execute(
                "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                (account_id, "synthetic", "tbank", name, "Current", "RUB", None, NOW.isoformat()),
            )
    for index in range(5):
        _insert_transaction(
            repository,
            transaction_id=f"synthetic-{index}",
            account_id="synthetic-base",
            occurred_at=NOW - timedelta(days=4 - index),
            description=("Cafe 4111 1111 1111 1111" if index == 4 else f"Purchase {index}"),
            amount=str(index + 1),
        )
    _insert_transaction(
        repository,
        transaction_id="synthetic-other-only",
        account_id="synthetic-other",
        occurred_at=NOW,
        description="Do not expose",
        amount="999",
    )
    reader = TelegramFinanceReader(database, timezone="UTC", clock=lambda: NOW)

    result = reader.priority_operations("synthetic-base")

    assert len(result) == 3
    assert result[0].startswith("23.12.2026 12:00")
    assert result[0].endswith("−5 ₽")
    assert "••••" in result[0]
    assert "4111 1111 1111 1111" not in result[0]
    assert all("999 ₽" not in line and "Do not expose" not in line for line in result)
    assert reader.priority_operations("synthetic-alt") == ()


class _Finance:
    def __init__(self) -> None:
        self.account_ids: list[str] = []
        self.empty = False

    def priority_operations(self, account_id: str) -> tuple[str, ...]:
        self.account_ids.append(account_id)
        return () if self.empty else ("23.12.2026 12:00 · Synthetic shop\n−12 ₽",)


def test_priority_callback_expands_collapses_and_requires_owner() -> None:
    finance = _Finance()
    sync_requests: list[bool] = []
    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=type(
            "StatusProvider",
            (),
            {"snapshot": lambda _self: OperationalSnapshot(True, None, "LOCKED", None, None, None)},
        )(),
        finance=finance,  # type: ignore[arg-type]
        priority_account_ids=lambda: {"b": "synthetic-account-id"},
        request_sync=lambda: sync_requests.append(True) or True,
    )
    initial = "Синхронизация завершена.\n\n💰 Баланс\n• Example Daily · 12 ₽"
    opened = service.handle_callback("v1:p:b", current_text=initial, **OWNER)
    assert opened is not None and "Синтетический" not in opened.text
    assert "Последние сохранённые операции · Example Daily" in opened.text
    assert finance.account_ids == ["synthetic-account-id"]
    assert opened.priority_account_buttons
    assert [callback for _, callback in opened.priority_account_buttons] == [
        "v1:p:b",
        "v1:p:k",
    ]
    assert all(
        "synthetic-account-id" not in callback for _, callback in opened.priority_account_buttons
    )

    closed = service.handle_callback("v1:p:b", current_text=opened.text, **OWNER)
    assert closed is not None and closed.text == initial
    assert (
        service.handle_callback("v1:p:b", current_text=initial, **{**OWNER, "user_id": 8}) is None
    )
    assert sync_requests == []
    assert finance.account_ids == ["synthetic-account-id"]
    finance.empty = True
    empty = service.handle_callback("v1:p:b", current_text=initial, **OWNER)
    assert empty is not None and "Операций нет." in empty.text
    assert finance.account_ids == ["synthetic-account-id", "synthetic-account-id"]
    unavailable = service.handle_callback("v1:p:k", current_text=initial, **OWNER)
    assert unavailable is not None and initial in unavailable.text
    assert "Локальные операции недоступны." in unavailable.text
    assert unavailable.priority_account_buttons
    assert finance.account_ids == ["synthetic-account-id", "synthetic-account-id"]
    assert service.handle_callback("v1:s:refresh", **OWNER) is not None
    assert sync_requests == [True]


def test_priority_callback_edits_same_message_with_both_account_buttons(monkeypatch) -> None:
    from aiogram.types import Chat, Message

    finance = _Finance()
    service = TelegramCommandService(
        pairing=PairingManager(owner_id=7, owner_bot_id=70),
        status_provider=SimpleNamespace(
            snapshot=lambda: OperationalSnapshot(True, None, "LOCKED", None, None, None)
        ),
        finance=finance,  # type: ignore[arg-type]
        priority_account_ids=lambda: {"b": "synthetic-base"},
    )
    router = build_router(service)
    callback_handler = next(
        handler.callback
        for handler in router.callback_query.handlers
        if handler.callback.__name__ == "callback_handler"
    )
    message = Message.model_construct(
        chat=Chat(id=7, type="private"),
        message_id=1,
        date=NOW,
        text="Сводка баланса",
        from_user=SimpleNamespace(id=7),
    ).as_(SimpleNamespace(id=70))
    edit = AsyncMock()
    monkeypatch.setattr(Message, "edit_text", edit)
    query = SimpleNamespace(
        message=message,
        from_user=SimpleNamespace(id=7),
        data="v1:p:b",
        answer=AsyncMock(),
    )

    asyncio.run(callback_handler(query))

    edit.assert_awaited_once()
    markup = edit.await_args.kwargs["reply_markup"]
    assert [
        button.callback_data
        for row in markup.inline_keyboard
        for button in row
        if button.callback_data.startswith("v1:p:")
    ] == ["v1:p:b", "v1:p:k"]


def test_out_of_range_persisted_amount_is_skipped_without_raising(tmp_path) -> None:
    """A locally persisted amount outside the money range must not break the callback path."""
    database = tmp_path / "synthetic.sqlite3"
    repository = SQLiteRepository(database)
    with repository._connect() as db:
        db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
            ("synthetic-base", "synthetic", "tbank", "Example Daily", "Current", "RUB", None,
             NOW.isoformat()),
        )
    _insert_transaction(
        repository,
        transaction_id="synthetic-out-of-range",
        account_id="synthetic-base",
        occurred_at=NOW - timedelta(days=1),
        description="Out of range",
        amount="1E+40",
    )
    _insert_transaction(
        repository,
        transaction_id="synthetic-usable",
        account_id="synthetic-base",
        occurred_at=NOW,
        description="Usable",
        amount="7",
    )
    reader = TelegramFinanceReader(database, timezone="UTC", clock=lambda: NOW)

    result = reader.priority_operations("synthetic-base")

    assert len(result) == 1
    assert result[0].endswith("−7 ₽")
    assert all("Out of range" not in line for line in result)


def test_priority_account_names_are_loaded_only_from_explicit_configuration() -> None:
    import pytest

    from easy_finance.account_targets import configured_priority_accounts

    assert configured_priority_accounts({}) == ()
    targets = configured_priority_accounts({
        "EASY_FINANCE_PRIORITY_ACCOUNT_B_NAME": "Example Daily",
    })
    assert len(targets) == 1
    assert (targets[0].key, targets[0].name) == ("b", "Example Daily")
    with pytest.raises(ValueError, match="Invalid priority account name configuration"):
        configured_priority_accounts({"EASY_FINANCE_PRIORITY_ACCOUNT_B_NAME": " invalid "})

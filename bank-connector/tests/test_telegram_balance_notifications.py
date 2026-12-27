from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from easy_finance.desktop.sync_summary import telegram_sync_notice
from easy_finance.desktop.telegram.notification_store import NotificationStore
from easy_finance.desktop.telegram.priority_accounts import priority_balance_notice
from easy_finance.storage.repository import SQLiteRepository


def row(account: str, **values: object) -> dict[str, object]:
    return {
        "account_id": account,
        "institution_id": "tbank",
        "account_number_masked": '••••0000',
        "as_of": "2026-01-02T10:00:00+00:00",
        **values,
    }


def test_priority_balance_contains_only_target_balances_and_one_other_account_notice() -> None:
    notice = priority_balance_notice(
        [
            row("synthetic-base", own_funds="1000.25", own_funds_currency="RUB"),
            row("synthetic-alt", available_balance="20", available_currency="RUB"),
            row("synthetic-private", available_balance="90000", available_currency="RUB"),
        ],
        {"b": "synthetic-base", "k": "synthetic-alt"},
        {},
        other_accounts_incomplete=True,
    )
    assert "Example Daily · 1 000,25 ₽" in notice.text
    assert "Example Credit · 20 ₽" in notice.text
    assert notice.text.count("По остальным счетам данные неполные.") == 1
    assert "90000" not in notice.text
    assert '••••0000' not in notice.text
    assert "Итог по доступным счетам" not in notice.text


def test_empty_target_is_explicit_and_fingerprint_ignores_unselected_rows() -> None:
    empty = priority_balance_notice(
        [], {"b": "synthetic-base"}, {}, other_accounts_incomplete=False
    )
    assert "Example Daily · баланс недоступен · не обновлён в этом цикле" in empty.text
    assert "Example Credit · баланс недоступен · привязка не подтверждена" in empty.text
    assert "balance_unavailable" in empty.reasons
    selected = row("synthetic-base", available_balance="0", available_currency="RUB")
    other = row("synthetic-private", available_balance="999", available_currency="RUB")
    first = priority_balance_notice(
        [selected], {"b": "synthetic-base", "k": "synthetic-alt"}, {},
        other_accounts_incomplete=False,
    )
    second = priority_balance_notice(
        [dict(other, available_balance="1000"), selected],
        {"b": "synthetic-base", "k": "synthetic-alt"}, {},
        other_accounts_incomplete=False,
    )
    assert first.fingerprint == second.fingerprint
    assert "0 ₽" in first.text
    changed = priority_balance_notice(
        [dict(selected, available_balance="1"), other],
        {"b": "synthetic-base", "k": "synthetic-alt"}, {},
        other_accounts_incomplete=False,
    )
    assert first.fingerprint != changed.fingerprint


def test_durable_balance_delivery_and_restart(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    owner = (10, 20)
    store = NotificationStore(path)
    store.observe(owner, (), now=1, enabled=lambda _: True)

    def observe(sync: str, fingerprint: str, enabled: bool = True) -> tuple[str | None, bool]:
        return store.observe_balance(owner, sync_id=sync, fingerprint=fingerprint,
                                     enabled=enabled, now=10)

    assert observe("old", "a") == (None, False)
    assert observe("unchanged", "a") == (None, True)
    event, diagnostic = observe("new", "b")
    assert event and diagnostic
    assert store.claim(owner, event)
    store.finish(owner, event, state="sent", reason="ok", now=10)
    store = NotificationStore(path)
    store.recover_interrupted()
    assert observe("new", "b") == (None, False)
    assert observe("newer", "b") == (None, True)
    changed, _ = observe("changed", "c")
    assert changed and store.claim(owner, changed)
    store.recover_interrupted()
    assert observe("changed", "c") == (None, False)
    assert observe("disabled", "d", False) == (None, True)
    assert observe("reenabled", "d") == (None, True)


def test_partial_sync_explains_missing_currency_without_raw_details() -> None:
    text = telegram_sync_notice("partial", {
        "status": "partial", "accounts": 11, "accounts_received_this_sync": 15,
        "account_rejection_counts": {"missing_currency": 4},
    })
    assert "частичная" in text and "11/15" in text
    assert "у 4 не подтверждена валюта" in text


def test_snapshot_is_limited_to_the_completed_run(tmp_path: Path) -> None:
    path = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(path)
    with repo._connect() as db:
        db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                   ("a", "c", "tbank", "Example Daily", "Current", "RUB", "1234", "now"))
        for run in ("old", "new"):
            db.execute("""INSERT INTO sync_runs
                       (id,started_at,completed_at,status,accounts_status,operations_status,
                        accounts_complete,operations_complete,account_rows_received,accounts_parsed,
                        operation_rows_received,operations_parsed,operations_unusable,identity_conflicts)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (run, "now", "now", "partial", "partial", "success", 0, 1,
                        1, 1, 0, 0, 0, 0))
        db.execute("INSERT INTO balance_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                   ("b", "old", "a", "100", "RUB", None, None, None, None, "now"))
    reader = SQLiteRepository(path, read_only=True)
    assert reader.balance_rows_for_sync("new") == ([], True)
    old = reader.balance_rows_for_sync("old")
    assert old is not None and old[0][0]["available_balance"] == "100"
    assert reader.balance_rows_for_sync("unknown") is None

def test_desktop_sends_only_changed_balance_after_sync(tmp_path: Path, monkeypatch) -> None:
    from easy_finance.desktop.settings import DesktopSettings
    from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator
    from easy_finance.desktop.telegram import desktop_controller
    from easy_finance.desktop.telegram.notifications import NotificationKind

    path = tmp_path / "finance.sqlite3"
    repo = SQLiteRepository(path)
    with repo._connect() as db:
        db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
                   ("a", "c", "tbank", "Example Daily", "Current", "RUB", "1234", "now"))
        for run, amount in (("old", "1"), ("new", "2"), ("same", "2"), ("empty", None),
                            ("success", "3")):
            db.execute("""INSERT INTO sync_runs
                       (id,started_at,completed_at,status,accounts_status,operations_status,
                        accounts_complete,operations_complete,account_rows_received,accounts_parsed,
                        operation_rows_received,operations_parsed,operations_unusable,identity_conflicts)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (run, "now", "now", "partial", "partial", "success", 0, 1,
                        1, 1, 0, 0, 0, 0))
            if amount is not None:
                db.execute("INSERT INTO balance_snapshots VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ("b-" + run, run, "a", amount, "RUB", None, None, None, None,
                            "2026-01-02T10:00:00+00:00"))
    settings = DesktopSettings(tmp_path / "settings.json")
    settings.set_telegram_enabled(True)
    settings.set_telegram_owner_binding(7, 70)
    credentials = MagicMock()
    credentials.get_for.return_value = "synthetic-token"
    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    state = {"last_balance_sync_id": "old", "last_sync_outcome": "success"}
    monkeypatch.setattr(coordinator, "status", lambda **_kwargs: state)
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(desktop_controller, "send_bank_auth_message", send)

    def controller():
        result = desktop_controller.TelegramDesktopController(
            settings=settings, credentials=credentials, coordinator=coordinator,
            status_provider=MagicMock(), database=path,
        )
        monkeypatch.setattr(result, "can_notify_bank_auth", lambda: True)
        monkeypatch.setattr(result, "_can_notify_with_binding", lambda _binding: True)
        monkeypatch.setattr(
            result.worker, "snapshot", lambda: MagicMock(is_healthy=lambda: True)
        )
        return result

    desktop = controller()
    desktop._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    state["in_progress"] = True
    sync_id, notice, _ = desktop._priority_balance_state(state)
    assert sync_id is None and "1 ₽" not in notice.text
    desktop._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    state["in_progress"] = False
    state.update(last_balance_sync_id="new", last_sync_outcome="failed")
    desktop._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    state.update(last_sync_outcome="partial",
                 last_sync_notice={"accounts_response_received": False})
    # A partial run with no account response must not reuse a saved balance.
    state["last_balance_sync_id"] = "empty"
    desktop._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    state.update(last_balance_sync_id="new", last_sync_notice={"accounts_response_received": True})
    settings.set_telegram_notification_enabled(NotificationKind.SYNC_FAILED, True)
    assert desktop.queue_notification(
        NotificationKind.SYNC_FAILED,
        text="⚠️ Синхронизация завершена частично.",
        sync_run_id="local-new",
        balance_sync_id="new",
    )
    thread = desktop._notification_thread
    assert thread is not None
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert send.await_count == 1
    assert "Example Daily · 2 ₽" in send.await_args.args[3]
    assert send.await_args.kwargs["reply_markup"]
    state["last_balance_sync_id"] = "same"
    controller()._deliver_financial_notifications(test=False)
    assert send.await_count == 1
    state.update(last_balance_sync_id="success", last_sync_outcome="success")
    controller()._deliver_financial_notifications(test=False)
    assert send.await_count == 2 and "3 ₽" in send.await_args.args[3]
    assert settings.telegram_notification_enabled(NotificationKind.BALANCE)
    settings.set_telegram_notification_enabled(NotificationKind.BALANCE, False)
    state.update(last_balance_sync_id="new", last_sync_outcome="partial")
    assert desktop.queue_notification(
        NotificationKind.SYNC_FAILED, text="⚠️ Синхронизация завершена частично."
    )
    thread = desktop._notification_thread
    assert thread is not None
    thread.join(timeout=3)
    assert not thread.is_alive()
    assert send.await_count == 3
    assert send.await_args.args[3] == "⚠️ Синхронизация завершена частично."
    assert "Приоритетные счета" not in send.await_args.args[3]
    assert "reply_markup" not in send.await_args.kwargs
    assert desktop._priority_callback_account_ids() == {"b": "a"}
    settings.set_telegram_priority_account_ids({"b": "synthetic-other"})
    assert desktop._priority_callback_account_ids() == {}
    settings.set_telegram_priority_account_ids({"b": "a"})
    with repo._connect() as db:
        db.execute(
            "INSERT INTO accounts VALUES (?,?,?,?,?,?,?,?)",
            ("synthetic-duplicate", "c", "tbank", "Example Daily", "Current", "RUB", None, "now"),
        )
    assert desktop._priority_callback_account_ids() == {}

def test_missing_currency_is_recorded_without_telegram_pairing(tmp_path: Path) -> None:
    from uuid import uuid4

    from easy_finance.desktop.sync_coordinator import LocalSyncCoordinator

    coordinator = LocalSyncCoordinator(tmp_path / "state.json")
    assert coordinator.begin_cli_browser_session()
    sync_id = str(uuid4())
    coordinator.finish_manual_refresh({
        "status": "partial", "bank_sync_id": sync_id,
        "account_rejection_counts": {"missing_currency": 4},
    })
    assert coordinator.status(last_sync_at=None)["last_balance_sync_id"] == sync_id
    events = coordinator.activity_events()
    matching = [event for event in events
                if event["event_type"] == "telegram_balance_data_incomplete"]
    assert len(matching) == 1 and matching[0]["reason"] == "balance_missing_currency"

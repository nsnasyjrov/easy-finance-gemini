"""Synthetic coverage for ledgers written before SYNC payloads named their snapshot."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import pytest
from test_telegram_review_regressions import _fixture, _join

from easy_finance.desktop.telegram import notification_store
from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.notification_store import NotificationStore, _key
from easy_finance.desktop.telegram.notifications import NotificationKind

OWNER = _key("7:70")
BINDINGS = {"b": "synthetic-base", "k": "synthetic-alt"}
TEXT = "Частичный цикл"
LEGACY_PAYLOAD = """CREATE TABLE telegram_sync_payload (
    owner TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, bindings TEXT NOT NULL,
    reasons TEXT NOT NULL, digest TEXT, with_balance INTEGER NOT NULL,
    PRIMARY KEY(owner,event))"""


def _legacy_ledger(controller, *, run_id="A", with_balance=True, state="pending",
                   digest=None, balance_state=None) -> Path:
    """Recreate the previous payload schema with one SYNC row, as that version stored it."""
    store = controller._delivery_store
    store.observe((7, 70), (), now=0.0, enabled=lambda _: False)
    notice = controller._notice_for_run(run_id, BINDINGS, {})
    if digest is None and with_balance:
        digest = hashlib.sha256(notice.text.encode()).hexdigest()
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE telegram_sync_payload")
        db.execute(LEGACY_PAYLOAD)
        db.execute(
            "INSERT INTO telegram_sync_payload VALUES (?,?,?,?,?,?,?,?,?)",
            (OWNER, _key("sync:" + run_id), run_id, "sync_failed", TEXT,
             json.dumps(BINDINGS if with_balance else {}), "{}", digest, int(with_balance)),
        )
        db.execute("INSERT INTO telegram_delivery(owner,event,state) VALUES (?,?,?)",
                   (OWNER, _key("sync:" + run_id), state))
        if balance_state is not None:
            event = _key("balance:" + run_id)
            db.execute("INSERT INTO telegram_delivery(owner,event,state) VALUES (?,?,?)",
                       (OWNER, event, balance_state))
            db.execute("INSERT INTO telegram_balance_delivery VALUES (?,?,?)",
                       (OWNER, event, run_id))
            db.execute("INSERT INTO telegram_balance_state VALUES (1,?,?,?,?)",
                       (OWNER, run_id, notice.fingerprint, event))
    return store.path


def _delivery(path: Path, event: str) -> tuple[str, str | None]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT state,reason FROM telegram_delivery WHERE owner=? AND event=?",
                          (OWNER, _key(event))).fetchone()


def _payload(path: Path) -> list[tuple]:
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT p.event,p.run_id,p.with_balance,s.balance_run_id "
            "FROM telegram_sync_payload p LEFT JOIN telegram_sync_snapshot s "
            "ON s.owner=p.owner AND s.event=p.event"
        ).fetchall()


def _release_retry(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE telegram_delivery SET due=0")
        db.execute("UPDATE telegram_delivery_meta SET blocked_until=0")


def _assert_text_only(send) -> None:
    assert send.await_count == 1
    assert send.await_args.args[3] == TEXT
    assert "reply_markup" not in send.await_args.kwargs


def test_legacy_pending_notice_is_delivered_with_its_proven_snapshot(tmp_path, monkeypatch) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    path = _legacy_ledger(make(), balance_state="pending")
    # A newer cycle exists, but it must never replace the original snapshot.
    state.update(last_balance_sync_id="B", last_sync_run_id="local-B", in_progress=True)

    make()._deliver_financial_notifications(test=False)

    assert _delivery(path, "sync:A") == ("sent", "ok")
    assert send.await_count == 1
    text = send.await_args.args[3]
    assert text.startswith(TEXT + "\n\n") and "Example Daily · 10 ₽" in text and "20 ₽" not in text
    assert "reply_markup" in send.await_args.kwargs
    assert _delivery(path, "balance:A") == ("sent", "ok")
    make()._deliver_financial_notifications(test=False)
    assert send.await_count == 1


def test_legacy_notice_without_balance_block_is_delivered(tmp_path, monkeypatch) -> None:
    _, _, _, send, make = _fixture(tmp_path, monkeypatch)
    path = _legacy_ledger(make(), with_balance=False)
    make()._deliver_financial_notifications(test=False)
    _assert_text_only(send)
    assert _delivery(path, "sync:A") == ("sent", "ok")


@pytest.mark.parametrize("case", ["no_snapshot", "digest", "binding", "database"])
def test_unproven_legacy_balance_falls_back_to_the_original_text(
    tmp_path, monkeypatch, case
) -> None:
    settings, repository, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    # "local-A" is a coordinator run the previous version stored when nothing was persisted.
    run_id = "local-A" if case == "no_snapshot" else "A"
    path = _legacy_ledger(make(), run_id=run_id, digest="0" * 64 if case == "digest" else None)
    if case == "binding":
        with repository._connect() as db:
            db.execute("UPDATE accounts SET name='Renamed' WHERE id='synthetic-base'")
    controller = make()
    if case == "database":
        def unavailable(*_args, **_kwargs):
            raise sqlite3.OperationalError("synthetic")
        monkeypatch.setattr(controller, "_notice_for_run", unavailable)

    controller._deliver_financial_notifications(test=False)

    _assert_text_only(send)
    assert _delivery(path, f"sync:{run_id}") == ("sent", "ok")
    # The row states what was really sent, so the balance is not treated as delivered.
    assert _payload(path) == [(_key("sync:" + run_id), run_id, 0, None)]


def test_legacy_fallback_does_not_suppress_a_separate_balance(tmp_path, monkeypatch) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    path = _legacy_ledger(make(), digest="0" * 64, balance_state="pending")
    make()._deliver_financial_notifications(test=False)
    texts = [call.args[3] for call in send.await_args_list]
    assert texts[0] == TEXT and len(texts) == 2 and "Example Daily · 10 ₽" in texts[1]
    assert _delivery(path, "balance:A") == ("sent", "ok")


def test_legacy_owner_change_cancels_without_sending(tmp_path, monkeypatch) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    path = _legacy_ledger(make())
    settings.set_telegram_owner_binding(8, 80)
    make()._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    assert _delivery(path, "sync:A") == ("cancelled", "owner_changed")


def test_legacy_permission_revoked_keeps_the_notice_pending(tmp_path, monkeypatch) -> None:
    _, _, _, send, make = _fixture(tmp_path, monkeypatch)
    path = _legacy_ledger(make())
    controller = make()
    monkeypatch.setattr(controller, "can_notify_bank_auth", lambda: False)
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    assert _delivery(path, "sync:A") == ("pending", None)


def test_repeated_migration_and_restart_keep_rows_unchanged(tmp_path, monkeypatch) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    path = _legacy_ledger(make())
    for _ in range(3):
        assert NotificationStore(path).status() == (None, None)
        # Migration never guesses: the snapshot is proven at delivery time only.
        assert _payload(path) == [(_key("sync:A"), "A", 1, None)]
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    make()._deliver_financial_notifications(test=False)
    first = send.await_args.args[3]
    assert "Example Daily · 10 ₽" in first and _delivery(path, "sync:A")[0] == "pending"
    _release_retry(path)
    send.side_effect = None
    make()._deliver_financial_notifications(test=False)
    assert [call.args[3] for call in send.await_args_list] == [first, first]
    assert _delivery(path, "sync:A") == ("sent", "ok")


@pytest.mark.parametrize("state", ["sent", "sending", "unknown", "failed"])
def test_settled_legacy_sync_is_never_repeated(tmp_path, monkeypatch, state) -> None:
    """Includes the separate BALANCE of the same cycle and a re-queued SYNC."""
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    path = _legacy_ledger(make(), state=state, balance_state="pending")
    controller = make()
    controller._deliver_financial_notifications(test=False)
    assert controller._delivery_store.has_sync_delivery((7, 70), "A") is True
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text=TEXT, sync_run_id="local-A", balance_sync_id="A"
    )
    _join(controller)
    assert send.await_count == 0
    assert _delivery(path, "sync:A")[0] == ("unknown" if state == "sending" else state)
    assert len(_payload(path)) == 1


@pytest.mark.parametrize("state", ["sent", "unknown"])
def test_legacy_sync_does_not_repeat_an_already_sent_balance(tmp_path, monkeypatch, state) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    path = _legacy_ledger(make(), balance_state=state)
    make()._deliver_financial_notifications(test=False)
    _assert_text_only(send)
    assert _delivery(path, "balance:A")[0] == state


@pytest.mark.parametrize("case,reason", [
    ("binding", "binding_unconfirmed"),
    ("snapshot", "snapshot_mismatch"),
    ("database", "snapshot_unavailable"),
])
def test_new_notice_still_fails_closed_with_an_accurate_reason(
    tmp_path, monkeypatch, case, reason
) -> None:
    _, repository, state, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text=TEXT, sync_run_id="local-A", balance_sync_id="A"
    )
    _join(controller)
    path = controller._delivery_store.path
    assert _payload(path) == [(_key("sync:local-A"), "A", 1, "A")]
    _release_retry(path)
    send.reset_mock(side_effect=True)
    state["in_progress"] = True
    with repository._connect() as db:
        if case == "binding":
            db.execute("UPDATE accounts SET name='Renamed' WHERE id='synthetic-base'")
        elif case == "snapshot":
            db.execute("UPDATE balance_snapshots SET available_balance='11' WHERE sync_run_id='A'")
    if case == "database":
        original = controller._notice_for_run

        def unavailable(run_id, *args):
            if run_id == "A":
                raise sqlite3.OperationalError("synthetic")
            return original(run_id, *args)
        monkeypatch.setattr(controller, "_notice_for_run", unavailable)
    controller._deliver_financial_notifications(test=False)
    assert send.await_count == 0
    assert _delivery(path, "sync:local-A") == ("cancelled", reason)
    assert controller.delivery_status[1] == reason


def test_concurrent_open_migrates_the_legacy_ledger_once(tmp_path, monkeypatch) -> None:
    """Every connection sees the ten-column schema before any of them may convert it."""
    _, _, _, _, make = _fixture(tmp_path, monkeypatch)
    path = _legacy_ledger(make())
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE telegram_sync_payload ADD COLUMN balance_run_id TEXT")
    workers = 6
    barrier = threading.Barrier(workers)
    local = threading.local()

    class Racing(sqlite3.Connection):
        def execute(self, sql, *args):
            result = super().execute(sql, *args)
            if "table_info(telegram_sync_payload)" in sql and not getattr(local, "raced", False):
                local.raced = True
                rows = result.fetchall()
                barrier.wait(timeout=10)
                return iter(rows)
            return result

    connect = sqlite3.connect
    monkeypatch.setattr(
        notification_store.sqlite3, "connect",
        lambda *args, **kwargs: connect(*args, factory=Racing, **kwargs),
    )
    errors: list[BaseException] = []

    def open_store() -> None:
        try:
            pending = NotificationStore(path).pending_sync((7, 70), now=1.0)
            assert [item.run_id for item in pending] == ["A"]
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=open_store) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    monkeypatch.undo()
    assert errors == []
    assert _payload(path) == [(_key("sync:A"), "A", 1, None)]

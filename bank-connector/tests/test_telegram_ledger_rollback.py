"""The ledger must stay readable and writable by the runtime preceding 8d4cb37."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from test_telegram_ledger_migration import (
    BINDINGS,
    LEGACY_PAYLOAD,
    OWNER,
    TEXT,
    _delivery,
    _payload,
    _release_retry,
)
from test_telegram_review_regressions import _fixture, _join

from easy_finance.desktop.telegram.errors import ApiError, ApiErrorKind
from easy_finance.desktop.telegram.notification_store import NotificationStore, _key
from easy_finance.desktop.telegram.notifications import NotificationKind

# Statements copied verbatim from notification_store.py at ddd46dc.
OLD_CREATE = LEGACY_PAYLOAD.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS")
OLD_INSERT = "INSERT OR IGNORE INTO telegram_sync_payload VALUES (?,?,?,?,?,?,?,?,?)"
OLD_PENDING = """SELECT p.* FROM telegram_sync_payload p
                JOIN telegram_delivery d ON d.owner=p.owner AND d.event=p.event
                JOIN telegram_delivery_meta m ON m.singleton=1 AND m.owner=p.owner
                WHERE p.owner=? AND d.state='pending' AND d.due<=? AND m.blocked_until<=?
                ORDER BY d.rowid"""
OLD_HAS_SYNC = """SELECT 1 FROM telegram_sync_payload p
                JOIN telegram_delivery d ON d.owner=p.owner AND d.event=p.event
                WHERE p.owner=? AND p.run_id=? AND p.with_balance=1 AND d.state IN
                ('pending','sending','sent','unknown','failed')"""


def _digest(controller, run_id: str) -> str:
    notice = controller._notice_for_run(run_id, BINDINGS, {})
    return hashlib.sha256(notice.text.encode()).hexdigest()


def _old_enqueue(path: Path, run_id: str, digest: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(OLD_CREATE)
        db.execute("INSERT OR IGNORE INTO telegram_delivery(owner,event,state) "
                   "VALUES (?,?,'pending')", (OWNER, _key("sync:" + run_id)))
        db.execute(OLD_INSERT, (OWNER, _key("sync:" + run_id), run_id, "sync_failed",
                                "Старая запись", json.dumps(BINDINGS), "{}", digest, 1))


def _columns(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as db:
        return [row[1] for row in db.execute("PRAGMA table_info(telegram_sync_payload)")]


def _queue(controller, local: str, saved: str | None, text: str = TEXT) -> None:
    assert controller.queue_notification(
        NotificationKind.SYNC_FAILED, text=text, sync_run_id=local, balance_sync_id=saved
    )
    _join(controller)


def _ten_columns(path: Path) -> None:
    """Rebuild the payload table exactly as 8d4cb37 and d0d32bf stored it."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE telegram_sync_payload")
        db.execute("DROP TABLE IF EXISTS telegram_sync_snapshot")
        db.execute(LEGACY_PAYLOAD)
        db.execute("ALTER TABLE telegram_sync_payload ADD COLUMN balance_run_id TEXT")


def test_old_runtime_writes_after_migration_and_both_formats_are_delivered(
    tmp_path, monkeypatch
) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    state["in_progress"] = True
    controller = make()
    path = controller._delivery_store.path
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    _queue(controller, "local-A", "A", "Новая запись")
    _old_enqueue(path, "B", _digest(controller, "B"))
    _release_retry(path)

    pending = {
        item.text: item for item in NotificationStore(path).pending_sync((7, 70), now=1.0)
    }
    new, old = pending["Новая запись"], pending["Старая запись"]
    assert (new.run_id, new.balance_run_id, new.legacy_balance) == ("local-A", "A", False)
    assert (old.run_id, old.balance_run_id, old.legacy_balance) == ("B", None, True)

    send.reset_mock(side_effect=True)
    make()._deliver_financial_notifications(test=False)
    texts = [call.args[3] for call in send.await_args_list]
    assert len(texts) == 2
    assert texts[0].startswith("Новая запись\n\n") and "Example Daily · 10 ₽" in texts[0]
    assert texts[1].startswith("Старая запись\n\n") and "Example Daily · 20 ₽" in texts[1]
    make()._deliver_financial_notifications(test=False)
    assert send.await_count == 2
    assert len(_columns(path)) == 9


def test_old_runtime_understands_a_new_pending_row(tmp_path, monkeypatch) -> None:
    """Old code renders by run_id, so that column must keep naming the stored snapshot."""
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    controller = make()
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    _queue(controller, "local-A", "A")
    path = controller._delivery_store.path
    _release_retry(path)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(OLD_PENDING, (OWNER, 1.0, 1.0)).fetchall()
        assert len(rows) == 1 and len(rows[0].keys()) == 9
        assert rows[0]["event"] == _key("sync:local-A")
        assert _digest(controller, rows[0]["run_id"]) == rows[0]["digest"]
        assert db.execute(OLD_HAS_SYNC, (OWNER, "A")).fetchone() is not None
        assert db.execute(OLD_HAS_SYNC, (OWNER, "local-A")).fetchone() is None


def test_run_without_snapshot_keeps_the_local_run_for_old_code(tmp_path, monkeypatch) -> None:
    _, _, _, send, make = _fixture(tmp_path, monkeypatch)
    controller = make()
    _queue(controller, "local-F", None)
    path = controller._delivery_store.path
    assert _payload(path) == [(_key("sync:local-F"), "local-F", 0, None)]
    assert send.await_args.args[3] == TEXT


def test_ten_column_ledger_returns_to_nine_without_losing_identifiers(
    tmp_path, monkeypatch
) -> None:
    settings, _, state, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    state["in_progress"] = True
    controller = make()
    store = controller._delivery_store
    store.observe((7, 70), (), now=0.0, enabled=lambda _: False)
    path = store.path
    _ten_columns(path)
    bindings = json.dumps(BINDINGS)
    with closing(sqlite3.connect(path)) as db, db:
        for event, run_id, with_balance, balance_run_id, status in (
            ("local-A", "local-A", 1, "A", "pending"),   # written by 8d4cb37 or later
            ("B", "B", 1, None, "pending"),              # migrated from the old runtime
            ("local-F", "local-F", 0, None, "pending"),  # nothing was persisted
            ("local-C", "local-C", 1, "C", "sent"),
        ):
            db.execute("INSERT INTO telegram_delivery(owner,event,state) VALUES (?,?,?)",
                       (OWNER, _key("sync:" + event), status))
            db.execute(
                "INSERT INTO telegram_sync_payload VALUES (?,?,?,?,?,?,?,?,?,?)",
                (OWNER, _key("sync:" + event), run_id, "sync_failed", event,
                 bindings if with_balance else "{}", "{}",
                 _digest(controller, balance_run_id or run_id) if with_balance else None,
                 with_balance, balance_run_id),
            )
    for _ in range(2):
        pending = NotificationStore(path).pending_sync((7, 70), now=1.0)
        assert [(d.run_id, d.balance_run_id, d.legacy_balance) for d in pending] == [
            ("local-A", "A", False), ("B", None, True), ("local-F", None, False),
        ]
        assert len(_columns(path)) == 9
    assert store.has_sync_delivery((7, 70), "C") is True
    make()._deliver_financial_notifications(test=False)
    texts = [call.args[3] for call in send.await_args_list]
    assert len(texts) == 3 and texts[2] == "local-F"
    assert "Example Daily · 10 ₽" in texts[0] and "Example Daily · 20 ₽" in texts[1]
    _old_enqueue(path, "empty", "0" * 64)
    assert len(_payload(path)) == 5


@pytest.mark.parametrize("failing", ["UPDATE telegram_sync_payload", "ALTER TABLE"])
def test_interrupted_conversion_rolls_back_completely(tmp_path, monkeypatch, failing) -> None:
    _, _, _, _, make = _fixture(tmp_path, monkeypatch)
    store = make()._delivery_store
    store.observe((7, 70), (), now=0.0, enabled=lambda _: False)
    _ten_columns(store.path)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("INSERT INTO telegram_sync_payload VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (OWNER, _key("sync:local-A"), "local-A", "sync_failed", TEXT, "{}", "{}",
                    "digest", 1, "A"))

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith(failing):
                raise sqlite3.OperationalError("synthetic interruption")
            return super().execute(sql, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect",
                      lambda *args, **kwargs: connect(*args, factory=Interrupted, **kwargs))
        with pytest.raises(sqlite3.OperationalError, match="synthetic"):
            store.status()
    assert len(_columns(store.path)) == 10
    store.status()
    assert _payload(store.path) == [(_key("sync:local-A"), "A", 1, "A")]


@pytest.mark.parametrize("state", ["sent", "sending", "unknown", "failed"])
def test_events_settled_by_the_old_runtime_are_not_repeated(tmp_path, monkeypatch, state) -> None:
    settings, _, _, send, make = _fixture(tmp_path, monkeypatch)
    settings.set_telegram_priority_account_ids(BINDINGS)
    controller = make()
    send.side_effect = ApiError(ApiErrorKind.RATE_LIMITED, retry_after=60)
    _queue(controller, "local-A", "A")
    path = controller._delivery_store.path
    _old_enqueue(path, "B", _digest(controller, "B"))
    _release_retry(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE telegram_delivery SET state=?", (state,))
    send.reset_mock(side_effect=True)
    restarted = make()
    restarted._deliver_financial_notifications(test=False)
    for local, saved in (("local-A", "A"), ("local-B", "B")):
        assert restarted._delivery_store.has_sync_delivery((7, 70), saved) is True
        _queue(restarted, local, saved)
    assert send.await_count == 0
    assert _delivery(path, "sync:B")[0] == ("unknown" if state == "sending" else state)
    assert len(_payload(path)) == 2

"""Durable, conservative delivery ledger in the local Activity Journal."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from easy_finance.desktop.telegram.finance import OperationNotice


def _key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SyncDelivery:
    event: str
    run_id: str
    kind: str
    text: str
    bindings: dict[str, str]
    reasons: dict[str, str]
    digest: str | None
    with_balance: bool
    balance_run_id: str | None

    @property
    def legacy_balance(self) -> bool:
        """A balance row written by a runtime that did not name its snapshot separately.

        That version stored the persistence run in ``run_id`` and fell back to the
        local run, so the value is only a candidate. ``enqueue_sync`` always adds
        the snapshot row that such a notice lacks.
        """
        return self.with_balance and self.balance_run_id is None


def _fingerprints(value: str | None) -> dict[str, str]:
    try:
        parsed = json.loads(value) if value else {}
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if isinstance(k, str) and isinstance(v, str)}


class NotificationStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.row_factory = sqlite3.Row
            self._ensure_schema(db)
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _ensure_schema(db: sqlite3.Connection) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_delivery_meta (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL,
            baseline REAL NOT NULL, last_success REAL, last_reason TEXT,
            blocked_until REAL NOT NULL DEFAULT 0, history_seeded_owner TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_delivery (
            owner TEXT NOT NULL, event TEXT NOT NULL, state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
            reason TEXT, PRIMARY KEY(owner,event))""")
        def has_seeded_owner_column() -> bool:
            return any(row["name"] == "history_seeded_owner" for row in
                       db.execute("PRAGMA table_info(telegram_delivery_meta)"))

        if not has_seeded_owner_column():
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not has_seeded_owner_column():
                    db.execute("ALTER TABLE telegram_delivery_meta "
                               "ADD COLUMN history_seeded_owner TEXT")
                    # Previously skipped history proves that this owner was already seeded.
                    db.execute("UPDATE telegram_delivery_meta SET history_seeded_owner=owner "
                               "WHERE EXISTS (SELECT 1 FROM telegram_delivery d "
                               "WHERE d.owner=telegram_delivery_meta.owner AND d.state='skipped')")
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_balance_state (
            singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL,
            sync_id TEXT, fingerprint TEXT, event TEXT)""")
        # Runtimes before 8d4cb37 insert nine positional values and read ``run_id`` as the
        # stored snapshot, falling back to the local run. Keep both properties, so that a
        # rolled back runtime can use this table; newer facts go to telegram_sync_snapshot.
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_sync_payload (
            owner TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
            kind TEXT NOT NULL, text TEXT NOT NULL, bindings TEXT NOT NULL,
            reasons TEXT NOT NULL, digest TEXT, with_balance INTEGER NOT NULL,
            PRIMARY KEY(owner,event))""")
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_sync_snapshot (
            owner TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
            balance_run_id TEXT NOT NULL, PRIMARY KEY(owner,event))""")

        def has_snapshot_column() -> bool:
            return any(
                row["name"] == "balance_run_id"
                for row in db.execute("PRAGMA table_info(telegram_sync_payload)")
            )

        if has_snapshot_column():
            # 8d4cb37 and d0d32bf added a tenth column. Another connection may be converting
            # too: decide again under the write lock. Rows without a snapshot stay unproven.
            with db:
                db.execute("BEGIN IMMEDIATE")
                if has_snapshot_column():
                    db.execute(
                        "INSERT OR IGNORE INTO telegram_sync_snapshot "
                        "SELECT owner,event,run_id,balance_run_id FROM telegram_sync_payload "
                        "WHERE balance_run_id IS NOT NULL"
                    )
                    db.execute("UPDATE telegram_sync_payload SET run_id=balance_run_id "
                               "WHERE balance_run_id IS NOT NULL")
                    db.execute("ALTER TABLE telegram_sync_payload DROP COLUMN balance_run_id")
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_balance_delivery (
            owner TEXT NOT NULL, event TEXT NOT NULL, run_id TEXT NOT NULL,
            PRIMARY KEY(owner,event))""")

    def enqueue_sync(
        self, binding: tuple[int, int], *, run_id: str, kind: str, text: str,
        bindings: dict[str, str], reasons: dict[str, str], digest: str | None,
        with_balance: bool, balance_run_id: str | None = None, new_state: bool = False,
        sync_outcome: str | None = None,
    ) -> str | None:
        """``run_id`` identifies the event; ``balance_run_id`` names the stored snapshot."""
        owner = _key(f"{binding[0]}:{binding[1]}")
        event = _key("sync:" + run_id)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            meta = db.execute(
                "SELECT owner FROM telegram_delivery_meta WHERE singleton=1"
            ).fetchone()
            if not meta or meta["owner"] != owner:
                raise ValueError("delivery owner unavailable")
            existing = db.execute(
                "SELECT 1 FROM telegram_sync_payload WHERE owner=? AND event=?", (owner, event)
            ).fetchone()
            if existing:
                return event
            # The previous version keyed the event of a stored run by its persistence run.
            legacy = db.execute(
                "SELECT event FROM telegram_sync_payload p WHERE owner=? AND event=? "
                "AND NOT EXISTS (SELECT 1 FROM telegram_sync_snapshot s "
                "WHERE s.owner=p.owner AND s.event=p.event)",
                (owner, _key("sync:" + balance_run_id)),
            ).fetchone() if balance_run_id else None
            if legacy:
                return str(legacy["event"])
            # A balance scan may have delivered this run before the sync notice arrived.
            prior = db.execute(
                "SELECT state FROM telegram_delivery WHERE owner=? AND event=?",
                (owner, _key("balance:" + balance_run_id)),
            ).fetchone() if balance_run_id else None
            if balance_run_id is None or (
                prior and prior["state"] in {"sending", "sent", "unknown"}
            ):
                with_balance = False
                digest = None
                bindings, reasons = {}, {}
                balance_run_id = None
            if not new_state and sync_outcome == "partial":
                previous = db.execute("""SELECT p.kind,p.text,p.digest,d.state
                    FROM telegram_sync_payload p JOIN telegram_delivery d
                    ON d.owner=p.owner AND d.event=p.event
                    WHERE p.owner=? ORDER BY p.rowid DESC LIMIT 1""", (owner,)).fetchone()
                if (
                    previous and previous["kind"] == kind
                    and previous["text"].partition("\n")[2] == text.partition("\n")[2]
                    and previous["digest"] == digest
                    and previous["state"] in {"pending", "sending", "sent", "unknown"}
                ):
                    return None
            db.execute("INSERT OR IGNORE INTO telegram_delivery(owner,event,state) "
                       "VALUES (?,?,'pending')", (owner, event))
            inserted = db.execute(
                "INSERT OR IGNORE INTO telegram_sync_payload"
                "(owner,event,run_id,kind,text,bindings,reasons,digest,with_balance) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (owner, event, balance_run_id or run_id, kind, text, json.dumps(bindings),
                 json.dumps(reasons), digest, int(with_balance)),
            ).rowcount
            if inserted and balance_run_id:
                db.execute("INSERT INTO telegram_sync_snapshot VALUES (?,?,?,?)",
                           (owner, event, run_id, balance_run_id))
        return event

    def pending_sync(self, binding: tuple[int, int], *, now: float) -> list[SyncDelivery]:
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db:
            rows = db.execute("""SELECT p.event,COALESCE(s.run_id,p.run_id) AS run_id,
                p.kind,p.text,p.bindings,p.reasons,p.digest,p.with_balance,s.balance_run_id
                FROM telegram_sync_payload p
                LEFT JOIN telegram_sync_snapshot s ON s.owner=p.owner AND s.event=p.event
                JOIN telegram_delivery d ON d.owner=p.owner AND d.event=p.event
                JOIN telegram_delivery_meta m ON m.singleton=1 AND m.owner=p.owner
                WHERE p.owner=? AND d.state='pending' AND d.due<=? AND m.blocked_until<=?
                ORDER BY d.rowid""", (owner, now, now)).fetchall()
        return [SyncDelivery(r["event"], r["run_id"], r["kind"], r["text"],
                             json.loads(r["bindings"]), json.loads(r["reasons"]),
                             r["digest"], bool(r["with_balance"]),
                             r["balance_run_id"]) for r in rows]

    def has_sync_delivery(self, binding: tuple[int, int], run_id: str | None) -> bool:
        if not run_id:
            return False
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db:
            row = db.execute("""SELECT 1 FROM telegram_sync_payload p
                JOIN telegram_delivery d ON d.owner=p.owner AND d.event=p.event
                WHERE p.owner=? AND p.run_id=? AND p.with_balance=1 AND d.state IN
                ('pending','sending','sent','unknown','failed')""", (owner, run_id)).fetchone()
            return row is not None

    def balance_attempted(self, binding: tuple[int, int], run_id: str) -> bool:
        """Whether a separate BALANCE for this run was, or may have been, delivered."""
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db:
            return db.execute(
                "SELECT 1 FROM telegram_delivery WHERE owner=? AND event=? "
                "AND state IN ('sending','sent','unknown')",
                (owner, _key("balance:" + run_id)),
            ).fetchone() is not None

    def drop_legacy_balance(self, binding: tuple[int, int], event: str) -> None:
        """Record that a claimed legacy notice goes out without its balance block."""
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE telegram_sync_payload SET with_balance=0,digest=NULL,"
                "bindings='{}',reasons='{}' "
                "WHERE owner=? AND event=? AND with_balance=1 AND NOT EXISTS "
                "(SELECT 1 FROM telegram_sync_snapshot s WHERE s.owner=? AND s.event=?)",
                (owner, event, owner, event),
            )

    def balance_run_id(self, binding: tuple[int, int], event: str) -> str | None:
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db:
            row = db.execute("SELECT run_id FROM telegram_balance_delivery "
                             "WHERE owner=? AND event=?", (owner, event)).fetchone()
            return row[0] if row else None

    def settle_balance_for_sync(
        self, binding: tuple[int, int], run_id: str | None, state: str
    ) -> None:
        if run_id is None or state not in {"sent", "unknown", "failed"}:
            return
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            db.execute("UPDATE telegram_delivery SET state=?,reason=? "
                       "WHERE owner=? AND event=? AND state='pending'",
                       (state, "ok" if state == "sent" else "unknown", owner,
                        _key("balance:" + run_id)))

    def observe_balance(
        self, binding: tuple[int, int], *, sync_id: str | None,
        fingerprint: str | None, enabled: bool, now: float,
    ) -> tuple[str | None, bool]:
        """Return a due delivery and whether this run needs a diagnostic record.

        Baseline existing history on first use. A claimed but interrupted send
        remains unknown in the shared delivery ledger after restart.
        """
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM telegram_balance_state WHERE singleton=1").fetchone()
            if row is None or row["owner"] != owner:
                if row is not None and row["event"]:
                    db.execute(
                        "UPDATE telegram_delivery SET state='cancelled',reason='owner_changed' "
                        "WHERE owner=? AND event=? AND state='pending'",
                        (row["owner"], row["event"]),
                    )
                db.execute(
                    "INSERT OR REPLACE INTO telegram_balance_state VALUES (1,?,?,?,NULL)",
                    (owner, sync_id if fingerprint else None, fingerprint),
                )
                return None, False
            event = row["event"]
            new_run = bool(sync_id and fingerprint and sync_id != row["sync_id"])
            if new_run:
                previous = _fingerprints(row["fingerprint"])
                observed = _fingerprints(fingerprint)
                merged: str | None
                if observed:
                    # A target confirmed for the first time is new information; a target
                    # missing from this run keeps its previous fingerprint untouched.
                    changed = any(previous.get(key) != value for key, value in observed.items())
                    merged = json.dumps({**previous, **observed}, sort_keys=True)
                else:
                    # Compatibility with older opaque fingerprints.
                    changed = bool(row["fingerprint"] and fingerprint != row["fingerprint"])
                    merged = fingerprint
                if changed:
                    if event:
                        db.execute(
                            "UPDATE telegram_delivery SET state='cancelled',reason='disabled' "
                            "WHERE owner=? AND event=? AND state='pending'", (owner, event),
                        )
                    event = _key("balance:" + str(sync_id)) if enabled else None
                    if event:
                        db.execute(
                            "INSERT OR IGNORE INTO telegram_delivery(owner,event,state) "
                            "VALUES (?,?,'pending')", (owner, event),
                        )
                        db.execute("INSERT OR IGNORE INTO telegram_balance_delivery VALUES (?,?,?)",
                                   (owner, event, sync_id))
                db.execute(
                    "UPDATE telegram_balance_state SET sync_id=?,fingerprint=?,event=? "
                    "WHERE singleton=1", (sync_id, merged, event),
                )
            if not enabled and event:
                db.execute(
                    "UPDATE telegram_delivery SET state='cancelled',reason='disabled' "
                    "WHERE owner=? AND event=? AND state='pending'", (owner, event),
                )
                db.execute("UPDATE telegram_balance_state SET event=NULL WHERE singleton=1")
                event = None
            if event:
                delivery = db.execute(
                    "SELECT state,due FROM telegram_delivery WHERE owner=? AND event=?",
                    (owner, event),
                ).fetchone()
                meta = db.execute(
                    "SELECT owner,blocked_until FROM telegram_delivery_meta WHERE singleton=1"
                ).fetchone()
                if not (delivery and delivery["state"] == "pending" and delivery["due"] <= now
                        and meta and meta["owner"] == owner and meta["blocked_until"] <= now):
                    event = None
            return event, new_run

    def observe(
        self,
        binding: tuple[int, int] | None,
        operations: Iterable[OperationNotice],
        *,
        now: float,
        enabled: Callable[[OperationNotice], bool],
    ) -> dict[str, OperationNotice]:
        owner = _key(f"{binding[0]}:{binding[1]}") if binding else ""
        candidates: dict[str, OperationNotice] = {}
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            meta = db.execute("SELECT * FROM telegram_delivery_meta WHERE singleton=1").fetchone()
            reset = meta is None or meta["owner"] != owner
            if reset:
                db.execute(
                    "UPDATE telegram_delivery SET state='cancelled', reason='owner_changed' "
                    "WHERE state='pending'"
                )
                db.execute(
                    "INSERT INTO telegram_delivery_meta "
                    "(singleton,owner,baseline,last_success,last_reason) VALUES (1,?,?,NULL,NULL) "
                    "ON CONFLICT(singleton) DO UPDATE SET owner=excluded.owner, "
                    "baseline=excluded.baseline, last_success=NULL, last_reason=NULL, "
                    "blocked_until=0, history_seeded_owner=NULL",
                    (owner, now),
                )
            baseline = now if reset else float(meta["baseline"])
            existing_events: dict[str, tuple[str, float]] = {
                row["event"]: (row["state"], row["due"])
                for row in db.execute(
                    "SELECT event,state,due FROM telegram_delivery WHERE owner=?", (owner,)
                )
            }
            saw_operations = False
            for operation in operations:
                saw_operations = True
                if operation.occurred_at.timestamp() > now:
                    continue
                event = _key(operation.identity + ":" + operation.status)
                existing = existing_events.get(event)
                if existing is None:
                    prior = _key(operation.identity + ":pending") in existing_events
                    old_history = (
                        operation.occurred_at.timestamp() < baseline
                        and not prior
                        and (operation.status != "pending")
                    )
                    eligible = (
                        not reset
                        and bool(owner)
                        and operation.status == "booked"
                        and (not old_history or meta["history_seeded_owner"] == owner)
                        and enabled(operation)
                    )
                    state = "pending" if eligible else "skipped"
                    db.execute(
                        "INSERT INTO telegram_delivery(owner,event,state) VALUES (?,?,?)",
                        (owner, event, state),
                    )
                    existing_events[event] = (state, 0.0)
                    if eligible:
                        candidates[event] = operation
                elif existing[0] == "pending":
                    if not enabled(operation):
                        db.execute(
                            "UPDATE telegram_delivery SET state='cancelled', reason='disabled' "
                            "WHERE owner=? AND event=?",
                            (owner, event),
                        )
                    elif existing[1] <= now:
                        candidates[event] = operation
            if saw_operations:
                db.execute("UPDATE telegram_delivery_meta SET history_seeded_owner=? "
                           "WHERE singleton=1 AND owner=?", (owner, owner))
            blocked_until = db.execute(
                "SELECT blocked_until FROM telegram_delivery_meta WHERE singleton=1"
            ).fetchone()[0]
        return candidates if now >= blocked_until else {}

    def recover_interrupted(self) -> None:
        """Call once at Desktop startup, before starting its delivery worker."""
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE telegram_delivery SET state='unknown', reason='interrupted' "
                "WHERE state='sending'"
            )

    def claim(self, binding: tuple[int, int], event: str) -> bool:
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            cursor = db.execute(
                "UPDATE telegram_delivery SET state='sending', attempts=attempts+1 "
                "WHERE owner=? AND event=? AND state='pending' AND EXISTS "
                "(SELECT 1 FROM telegram_delivery_meta WHERE singleton=1 AND owner=?)",
                (owner, event, owner),
            )
            return cursor.rowcount == 1

    def retry_due(self, binding: tuple[int, int], event: str, *, now: float) -> bool:
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT d.state,d.attempts,d.due,m.blocked_until,m.owner AS current_owner
                FROM telegram_delivery d JOIN telegram_delivery_meta m ON m.singleton=1
                WHERE d.owner=? AND d.event=?""",
                (owner, event),
            ).fetchone()
            return bool(
                row
                and row["current_owner"] == owner
                and row["state"] == "pending"
                and row["attempts"] > 0
                and row["due"] <= now
                and row["blocked_until"] <= now
            )

    def finish(
        self,
        binding: tuple[int, int],
        event: str,
        *,
        state: str,
        reason: str,
        now: float,
        delay: float = 0,
    ) -> None:
        if state not in {"sent", "unknown", "failed", "pending", "cancelled"}:
            raise ValueError("invalid delivery state")
        if reason not in {
            "ok",
            "rate_limited",
            "network_error",
            "server_error",
            "unknown",
            "interrupted",
            "disabled",
            "owner_changed",
            "binding_unconfirmed",
            "snapshot_mismatch",
            "snapshot_unavailable",
            "failed",
        }:
            raise ValueError("invalid delivery reason")
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            if state == "pending":
                row = db.execute(
                    "SELECT attempts FROM telegram_delivery WHERE owner=? AND event=?",
                    (owner, event),
                ).fetchone()
                if row is None or row["attempts"] >= 3:
                    state = "failed"
            if reason == "rate_limited":
                db.execute(
                    "UPDATE telegram_delivery_meta SET blocked_until=MAX(blocked_until,?) "
                    "WHERE singleton=1 AND owner=?",
                    (now + max(0, delay), owner),
                )
            db.execute(
                "UPDATE telegram_delivery SET state=?,reason=?,due=? "
                "WHERE owner=? AND event=? AND state='sending'",
                (state, reason, now + max(0, delay), owner, event),
            )
            if state == "sent":
                db.execute(
                    "UPDATE telegram_delivery_meta SET last_success=?,last_reason=NULL "
                    "WHERE singleton=1 AND owner=?",
                    (now, owner),
                )
            else:
                db.execute(
                    "UPDATE telegram_delivery_meta SET last_reason=? WHERE singleton=1 AND owner=?",
                    (reason, owner),
                )

    def status(self) -> tuple[float | None, str | None]:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT last_success,last_reason FROM telegram_delivery_meta WHERE singleton=1"
            ).fetchone()
            return (row["last_success"], row["last_reason"]) if row else (None, None)

    def record_result(self, binding: tuple[int, int], *, sent: bool, now: float) -> None:
        owner = _key(f"{binding[0]}:{binding[1]}")
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO telegram_delivery_meta "
                "(singleton,owner,baseline) VALUES (1,?,?)",
                (owner, now),
            )
            if sent:
                db.execute(
                    "UPDATE telegram_delivery_meta SET last_success=?,last_reason=NULL "
                    "WHERE singleton=1 AND owner=?",
                    (now, owner),
                )
            else:
                db.execute(
                    "UPDATE telegram_delivery_meta SET last_reason='unknown' "
                    "WHERE singleton=1 AND owner=?",
                    (owner,),
                )

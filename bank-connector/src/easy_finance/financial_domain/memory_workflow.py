"""Bounded preview, confirmation, and append workflow for local memory."""

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import uuid4

from .engine import Category
from .financial_memory import MemoryEntry, MemoryKind, memory_heads
from .memory_store import SqliteMemoryStore, classification_rules

_TTL = timedelta(minutes=15)
_MAX_PENDING_PREVIEWS = 128
_MAX_COMPLETED_PREVIEWS = 64
_KEY = re.compile(r"[a-z][a-z0-9_-]*:[A-Za-z0-9._:-]{1,160}\Z")
_TXN = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z")


@dataclass(frozen=True, slots=True)
class MemoryPreview:
    id: str
    digest: str
    challenge: str
    expires_at: datetime
    current_revision: str | None
    kind: MemoryKind
    key: str
    current_value: dict[str, object] | None
    value: dict[str, object] | None


@dataclass(slots=True)
class _Pending:
    kind: MemoryKind
    key: str
    value: str | None
    current_value: str | None
    expected_revision: str | None
    digest: str
    challenge: str
    expires_at: datetime
    confirmed: bool = False
    result: MemoryEntry | None = None
    idempotency_key: str | None = None


class MemoryChangeService:
    """Use a dedicated SQLite file; the bank database is never opened for writing."""

    def __init__(
        self, path: Path, *, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self._path = path
        self._clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path, autocommit=True) as connection:
            SqliteMemoryStore(connection).initialize()

    @property
    def pending_count(self) -> int:
        self._expire(self._now())
        with sqlite3.connect(self._path, autocommit=True) as connection:
            return int(
                connection.execute(
                    "SELECT count(*) FROM ef_memory_preview_v1 "
                    "WHERE state IN ('pending','confirmed')"
                ).fetchone()[0]
            )

    def _entries(self) -> tuple[MemoryEntry, ...]:
        with sqlite3.connect(self._path, autocommit=True) as connection:
            return SqliteMemoryStore(connection).entries()

    def history(self) -> tuple[MemoryEntry, ...]:
        return self._entries()

    def preview(
        self,
        *,
        kind: MemoryKind,
        key: str,
        value: dict[str, object] | None,
        expected_revision: str | None,
    ) -> MemoryPreview:
        if not isinstance(kind, MemoryKind) or not _KEY.fullmatch(key):
            raise ValueError("unsupported memory key or kind")
        now = self._now()
        self._expire(now)
        if self.pending_count >= _MAX_PENDING_PREVIEWS:
            raise ValueError("preview capacity reached; confirm or let pending previews expire")
        serialized = None if value is None else _validate_payload(kind, key, value)
        entries = self._entries()
        as_of = max((now, *(row.confirmed_at for row in entries)))
        heads = memory_heads(entries, as_of)
        old = heads.get((kind, key))
        current_revision = old.id if old else None
        if expected_revision != current_revision:
            raise ValueError("memory revision conflict")
        if serialized is None and (old is None or old.value is None):
            raise ValueError("cannot remove missing memory")
        canonical = json.dumps(
            [kind.value, key, serialized, current_revision],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        challenge = secrets.token_urlsafe(24)
        preview_id = str(uuid4())
        expires_at = now + _TTL
        payload = json.dumps(
            {
                "kind": kind.value,
                "key": key,
                "value": serialized,
                "current_value": old.value if old is not None else None,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with sqlite3.connect(self._path, autocommit=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_in(connection, now)
            count = connection.execute(
                "SELECT count(*) FROM ef_memory_preview_v1 WHERE state IN ('pending','confirmed')"
            ).fetchone()[0]
            if count >= _MAX_PENDING_PREVIEWS:
                connection.execute("ROLLBACK")
                raise ValueError("preview capacity reached; confirm or let pending previews expire")
            connection.execute(
                "INSERT INTO ef_memory_preview_v1 VALUES(?,?,?,?,?,?,?,?)",
                (
                    preview_id,
                    payload,
                    digest,
                    challenge,
                    current_revision,
                    expires_at.isoformat(),
                    "pending",
                    now.isoformat(),
                ),
            )
            connection.execute("COMMIT")
        return MemoryPreview(
            preview_id,
            digest,
            challenge,
            expires_at,
            current_revision,
            kind,
            key,
            json.loads(old.value) if old is not None and old.value is not None else None,
            json.loads(serialized) if serialized is not None else None,
        )

    def preview_revert(
        self,
        *,
        kind: MemoryKind,
        key: str,
        target_revision: str,
        expected_revision: str | None,
    ) -> MemoryPreview:
        entries = self._entries()
        target = next(
            (
                row
                for row in entries
                if row.id == target_revision and row.kind == kind and row.key == key
            ),
            None,
        )
        if target is None or target.value is None:
            raise ValueError("revert target must be an earlier active value")
        value = json.loads(target.value)
        if not isinstance(value, dict):
            raise ValueError("invalid revert target")
        return self.preview(kind=kind, key=key, value=value, expected_revision=expected_revision)

    def confirm(self, preview_id: str, challenge: str) -> None:
        now = self._now()
        with sqlite3.connect(self._path, autocommit=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_preview(connection, preview_id, now)
            if row is None:
                connection.execute("ROLLBACK")
                raise ValueError("preview missing or expired")
            if not secrets.compare_digest(row[2], challenge):
                connection.execute("ROLLBACK")
                raise ValueError("confirmation challenge mismatch")
            if row[5] == "declined":
                connection.execute("ROLLBACK")
                raise ValueError("declined preview cannot be confirmed")
            if row[5] == "applied":
                connection.execute("ROLLBACK")
                return
            self._assert_preview_current(connection, row, now)
            connection.execute(
                "UPDATE ef_memory_preview_v1 SET state='confirmed' WHERE preview_id=?",
                (preview_id,),
            )
            connection.execute("COMMIT")

    def confirm_digest(self, preview_id: str, digest: str) -> None:
        now = self._now()
        with sqlite3.connect(self._path, autocommit=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_preview(connection, preview_id, now)
            if row is None:
                connection.execute("ROLLBACK")
                raise ValueError("preview missing or expired")
            if not secrets.compare_digest(row[1], digest):
                connection.execute("ROLLBACK")
                raise ValueError("confirmation does not match preview content")
            if row[5] == "declined":
                connection.execute("ROLLBACK")
                raise ValueError("declined preview cannot be confirmed")
            if row[5] == "applied":
                connection.execute("ROLLBACK")
                return
            self._assert_preview_current(connection, row, now)
            connection.execute(
                "UPDATE ef_memory_preview_v1 SET state='confirmed' WHERE preview_id=?",
                (preview_id,),
            )
            connection.execute("COMMIT")

    def decline(self, preview_id: str, digest: str) -> None:
        now = self._now()
        with sqlite3.connect(self._path, autocommit=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = self._get_preview(connection, preview_id, now)
            if row is None or not secrets.compare_digest(row[1], digest):
                connection.execute("ROLLBACK")
                raise ValueError("preview missing, expired, or digest mismatch")
            if row[5] == "applied":
                connection.execute("ROLLBACK")
                raise ValueError("applied preview cannot be declined")
            connection.execute(
                "UPDATE ef_memory_preview_v1 SET state='declined' WHERE preview_id=?",
                (preview_id,),
            )
            connection.execute("COMMIT")

    def preview_details(self, preview_id: str) -> dict[str, object]:
        now = self._now()
        self._expire(now)
        with sqlite3.connect(self._path, autocommit=True) as connection:
            row = self._get_preview(connection, preview_id, now)
        if row is None:
            raise ValueError("preview missing or expired")
        payload = json.loads(row[0])
        return {
            "kind": payload["kind"],
            "key": payload["key"],
            "current_value": (
                json.loads(payload["current_value"])
                if payload["current_value"] is not None
                else None
            ),
            "value": json.loads(payload["value"]) if payload["value"] is not None else None,
            "digest": row[1],
            "expected_revision": row[3],
            "expires_at": row[4],
        }

    def apply(
        self,
        preview_id: str,
        idempotency_key: str,
        *,
        expected_revision: str | None,
    ) -> MemoryEntry:
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", idempotency_key):
            raise ValueError("invalid idempotency key")
        now = self._now()
        with sqlite3.connect(self._path, autocommit=True) as connection:
            row = self._get_preview(connection, preview_id, now)
            if row is None:
                stored = SqliteMemoryStore(connection).resolve_request(
                    preview_id, "mcp:" + idempotency_key, expected_revision
                )
                if stored is not None:
                    return stored
                raise ValueError("explicit confirmation is required")
        payload = json.loads(row[0])
        if row[5] not in {"confirmed", "applied"}:
            raise ValueError("explicit confirmation is required")
        if expected_revision != row[3]:
            raise ValueError("memory revision conflict")
        evidence_ref = "mcp:" + idempotency_key
        entries = self._entries()
        kind = MemoryKind(payload["kind"])
        key = str(payload["key"])
        old = memory_heads(entries, max((now, *(row.confirmed_at for row in entries)))).get(
            (kind, key)
        )
        confirmed_at = max(
            now,
            old.confirmed_at + timedelta(microseconds=1) if old is not None else now,
        )
        entry = MemoryEntry(
            preview_id,
            payload["key"],
            MemoryKind(payload["kind"]),
            payload["value"],
            confirmed_at,
            evidence_ref,
            row[3],
        )
        with sqlite3.connect(self._path, autocommit=True) as connection:
            applied = SqliteMemoryStore(connection).append_idempotent(
                entry,
                expected_revision=row[3],
                preview_id=preview_id,
                now=now,
            )
        self._expire(now)
        return applied

    def _expire(self, now: datetime) -> None:
        with sqlite3.connect(self._path, autocommit=True) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_in(connection, now)
            connection.execute("COMMIT")

    @staticmethod
    def _expire_in(connection: sqlite3.Connection, now: datetime) -> None:
        connection.execute(
            "DELETE FROM ef_memory_preview_v1 WHERE state IN ('pending','confirmed') "
            "AND expires_at<=?",
            (now.isoformat(),),
        )
        connection.execute(
            "DELETE FROM ef_memory_preview_v1 WHERE preview_id NOT IN "
            "(SELECT preview_id FROM ef_memory_preview_v1 "
            "WHERE state IN ('pending','confirmed') ORDER BY created_at DESC LIMIT ?) "
            "AND state IN ('pending','confirmed')",
            (_MAX_PENDING_PREVIEWS,),
        )
        connection.execute(
            "DELETE FROM ef_memory_preview_v1 WHERE state='applied' AND preview_id NOT IN "
            "(SELECT preview_id FROM ef_memory_preview_v1 WHERE state='applied' "
            "ORDER BY created_at DESC LIMIT ?)",
            (_MAX_COMPLETED_PREVIEWS,),
        )
        connection.execute(
            "DELETE FROM ef_memory_preview_v1 WHERE state='declined' AND preview_id NOT IN "
            "(SELECT preview_id FROM ef_memory_preview_v1 WHERE state='declined' "
            "ORDER BY created_at DESC LIMIT 64)"
        )

    @staticmethod
    def _get_preview(
        connection: sqlite3.Connection, preview_id: str, now: datetime
    ) -> tuple[str, str, str, str | None, str, str] | None:
        row = connection.execute(
            "SELECT payload,digest,challenge,expected_revision,expires_at,state "
            "FROM ef_memory_preview_v1 WHERE preview_id=?",
            (preview_id,),
        ).fetchone()
        if row is None or datetime.fromisoformat(row[4]) <= now:
            return None
        return cast(tuple[str, str, str, str | None, str, str], row)

    @staticmethod
    def _assert_preview_current(
        connection: sqlite3.Connection,
        row: tuple[str, str, str, str | None, str, str],
        now: datetime,
    ) -> None:
        payload = json.loads(row[0])
        canonical = json.dumps(
            [payload["kind"], payload["key"], payload["value"], row[3]],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        if not secrets.compare_digest(row[1], digest):
            raise ValueError("stored preview digest mismatch")
        entries = SqliteMemoryStore(connection).entries()
        as_of = max((now, *(entry.confirmed_at for entry in entries)))
        current = memory_heads(entries, as_of).get((MemoryKind(payload["kind"]), payload["key"]))
        if (current.id if current else None) != row[3]:
            raise ValueError("memory revision conflict")

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise ValueError("aware clock required")
        return now.astimezone(UTC)


def _validate_payload(kind: MemoryKind, key: str, value: dict[str, object]) -> str:
    if not isinstance(value, dict) or any(not isinstance(field, str) for field in value):
        raise ValueError("memory value must be an object with string keys")
    required: set[str]
    optional: set[str]
    if kind == MemoryKind.RULE and key.startswith("classification:"):
        # Reuse the classifier's strict allowlist and semantic validation.
        payload = _canonical(value)
        entry = MemoryEntry("validation", key, kind, payload, datetime.now(UTC), "validation")
        classification_rules((entry,), datetime.now(UTC))
        if len(payload) > 4096:
            raise ValueError("memory payload exceeds size limit")
        return payload
    if kind == MemoryKind.CORRECTION and key.startswith("correction:"):
        txn_id = key.removeprefix("correction:")
        if not _TXN.fullmatch(txn_id):
            raise ValueError("invalid correction transaction ID")
        required, optional = {"category"}, set()
        if "category" in value:
            category = value["category"]
            if not isinstance(category, str):
                raise ValueError("invalid operation correction category")
            Category(category)
    elif kind == MemoryKind.FACT and key.startswith("fact:"):
        required, optional = {"label", "value"}, {"currency", "effective_on"}
    elif kind == MemoryKind.INCOME_SOURCE and key.startswith("income-source:"):
        if not _TXN.fullmatch(key.removeprefix("income-source:")):
            raise ValueError("invalid income operation ID")
        required, optional = {"source"}, set()
    elif kind == MemoryKind.TRANSFER_CONFIRMATION and key.startswith("transfer:"):
        required, optional = {"outgoing_id", "incoming_id"}, set()
        if value.get("outgoing_id") == value.get("incoming_id"):
            raise ValueError("transfer legs must be different")
    elif kind == MemoryKind.GOAL and key.startswith("goal:"):
        required, optional = {"name"}, {"target_amount", "currency", "target_date", "notes"}
    elif kind == MemoryKind.DECISION and key.startswith("decision:"):
        required, optional = {"statement"}, {"effective_on", "notes"}
    elif kind == MemoryKind.PROFILE and key.startswith("profile:"):
        required, optional = {"value"}, {"label"}
    else:
        raise ValueError("unsupported memory kind and key combination")
    if not required <= value.keys() or not value.keys() <= required | optional:
        raise ValueError("invalid memory payload fields")
    text_values: dict[str, str] = {}
    for field, item in value.items():
        if not isinstance(item, str):
            raise ValueError("memory payload values must be text")
        text_values[field] = item
    if any(not text_values[field].strip() for field in required):
        raise ValueError("required memory fields must be nonempty text")
    if "target_amount" in value:
        from decimal import Decimal, InvalidOperation

        try:
            amount = Decimal(text_values["target_amount"])
        except (InvalidOperation, TypeError):
            raise ValueError("invalid target amount") from None
        if not amount.is_finite() or amount < 0:
            raise ValueError("invalid target amount")
    serialized = _canonical(value)
    if len(serialized) > 4096:
        raise ValueError("memory payload exceeds size limit")
    return serialized


def _canonical(value: dict[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def confirm_existing_preview_locally(
    database: Path,
    preview_id: str,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    """Confirm an MCP-created preview only through an explicit local terminal action."""
    service = MemoryChangeService(database, clock=clock)
    details = service.preview_details(preview_id)
    output_fn(json.dumps(details, ensure_ascii=False, sort_keys=True, indent=2))
    phrase = "APPLY MEMORY " + str(details["digest"])[:12]
    if input_fn(f"Type exactly {phrase} to authorize this change: ") != phrase:
        raise ValueError("local financial-memory confirmation did not match")
    service.confirm_digest(preview_id, str(details["digest"]))
    return "confirmed"

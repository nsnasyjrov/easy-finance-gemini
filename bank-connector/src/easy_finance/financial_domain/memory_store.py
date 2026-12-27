"""Explicit, local SQLite memory store. No application DB migration or MCP writes."""

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Protocol

from .engine import Category, Direction, Kind, Rule
from .financial_memory import MemoryEntry, MemoryKind, memory_at, memory_heads
from .transfer_review import ConfirmedPair


class MemoryReader(Protocol):
    def entries(self) -> tuple[MemoryEntry, ...]: ...


class MemoryStore(MemoryReader, Protocol):
    def append(self, entry: MemoryEntry) -> bool: ...


class SqliteMemoryStore:
    """Caller owns an explicitly dedicated connection and validates confirmation.

    Initialization is opt-in. The store owns only its versioned table and its
    own transactions. Do not pass an application connection with open work.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._db = connection

    def _begin(self) -> None:
        if self._db.in_transaction:
            raise RuntimeError("memory store requires its own transaction")
        self._db.execute("BEGIN IMMEDIATE")

    def initialize(self) -> None:
        self._begin()
        try:
            self._db.execute("""CREATE TABLE IF NOT EXISTS ef_memory_v1 (
                id TEXT PRIMARY KEY NOT NULL, memory_key TEXT NOT NULL,
                kind TEXT NOT NULL, value TEXT, confirmed_at TEXT NOT NULL,
                evidence_ref TEXT NOT NULL, supersedes TEXT
            )""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS ef_memory_request_v1 (
                preview_id TEXT PRIMARY KEY NOT NULL,
                evidence_ref TEXT NOT NULL,
                payload_digest TEXT NOT NULL,
                expected_revision TEXT,
                memory_entry_id TEXT NOT NULL
            )""")
            self._db.execute("""CREATE TABLE IF NOT EXISTS ef_memory_preview_v1 (
                preview_id TEXT PRIMARY KEY NOT NULL, payload TEXT NOT NULL,
                digest TEXT NOT NULL, challenge TEXT NOT NULL,
                expected_revision TEXT, expires_at TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('pending','confirmed','declined','applied')),
                created_at TEXT NOT NULL
            )""")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def entries(self) -> tuple[MemoryEntry, ...]:
        rows = self._db.execute("""SELECT id, memory_key, kind, value,
            confirmed_at, evidence_ref, supersedes FROM ef_memory_v1
            ORDER BY confirmed_at, id""").fetchall()
        return tuple(
            MemoryEntry(
                row[0],
                row[1],
                MemoryKind(row[2]),
                row[3],
                datetime.fromisoformat(row[4]),
                row[5],
                row[6],
            )
            for row in rows
        )

    def append(self, entry: MemoryEntry) -> bool:
        """Atomic compare-and-append; identical retries are idempotent."""
        if entry.value is not None and not isinstance(entry.value, str):
            raise ValueError("memory payload must be text or tombstone")
        normalized = MemoryEntry(
            entry.id,
            entry.key,
            entry.kind,
            entry.value,
            entry.confirmed_at.astimezone(UTC),
            entry.evidence_ref,
            entry.supersedes,
        )
        self._begin()
        try:
            rows = self.entries()
            _validate_history(rows)
            existing = next((row for row in rows if row.id == normalized.id), None)
            if existing is not None:
                if existing != normalized:
                    raise ValueError("conflicting memory identity")
                self._db.execute("COMMIT")
                return False
            _validate_history((*rows, normalized))
            self._insert(normalized)
            self._db.execute("COMMIT")
            return True
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def append_idempotent(
        self,
        entry: MemoryEntry,
        *,
        expected_revision: str | None,
        preview_id: str,
        now: datetime | None = None,
    ) -> MemoryEntry:
        """Atomically deduplicate an intent or compare-and-append its revision."""
        if entry.value is not None and not isinstance(entry.value, str):
            raise ValueError("memory payload must be text or tombstone")
        if entry.supersedes != expected_revision:
            raise ValueError("memory revision conflict")
        payload_digest = _request_digest(entry, expected_revision)
        normalized = MemoryEntry(
            entry.id,
            entry.key,
            entry.kind,
            entry.value,
            entry.confirmed_at.astimezone(UTC),
            entry.evidence_ref,
            entry.supersedes,
        )
        self._begin()
        try:
            preview = self._db.execute(
                "SELECT state,expires_at,payload,digest,expected_revision "
                "FROM ef_memory_preview_v1 WHERE preview_id=?",
                (preview_id,),
            ).fetchone()
            if preview is None or preview[0] not in {"confirmed", "applied"}:
                raise ValueError("explicit confirmation is required")
            if preview[0] != "applied" and datetime.fromisoformat(preview[1]) <= (
                now or datetime.now(UTC)
            ):
                raise ValueError("confirmation expired")
            intent = json.loads(preview[2])
            intent_digest = hashlib.sha256(
                json.dumps(
                    [intent["kind"], intent["key"], intent["value"], preview[4]],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            if not hmac.compare_digest(intent_digest, preview[3]) or (
                intent["kind"],
                intent["key"],
                intent["value"],
                preview[4],
            ) != (entry.kind.value, entry.key, entry.value, expected_revision):
                raise ValueError("preview authorization mismatch")
            rows = self.entries()
            _validate_history(rows)
            request = self._db.execute(
                """SELECT evidence_ref, payload_digest, expected_revision, memory_entry_id
                FROM ef_memory_request_v1 WHERE preview_id=?""",
                (preview_id,),
            ).fetchone()
            if request is not None:
                if request[:3] != (entry.evidence_ref, payload_digest, expected_revision):
                    raise ValueError("idempotency key or preview content mismatch")
                prior = next((row for row in rows if row.id == request[3]), None)
                if prior is None:
                    raise ValueError("broken memory request history")
                self._db.execute(
                    "UPDATE ef_memory_preview_v1 SET state='applied' WHERE preview_id=?",
                    (preview_id,),
                )
                self._db.execute("COMMIT")
                return prior

            requests = [row for row in rows if row.evidence_ref == normalized.evidence_ref]
            if requests:
                if len(requests) != 1:
                    raise ValueError("conflicting idempotency history")
                prior = requests[0]
                if (
                    prior.kind,
                    prior.key,
                    prior.value,
                    prior.supersedes,
                ) != (
                    normalized.kind,
                    normalized.key,
                    normalized.value,
                    expected_revision,
                ):
                    raise ValueError("idempotency key reused for different content")
                self._record_request(
                    preview_id, normalized, expected_revision, payload_digest, prior.id
                )
                self._db.execute(
                    "UPDATE ef_memory_preview_v1 SET state='applied' WHERE preview_id=?",
                    (preview_id,),
                )
                self._db.execute("COMMIT")
                return prior

            existing = next((row for row in rows if row.id == normalized.id), None)
            if existing is not None:
                raise ValueError("conflicting memory identity")
            as_of = max([normalized.confirmed_at, *(row.confirmed_at for row in rows)])
            current = memory_heads(rows, as_of).get((normalized.kind, normalized.key))
            if (current.id if current is not None else None) != expected_revision:
                raise ValueError("memory revision conflict")
            _validate_history((*rows, normalized))
            self._insert(normalized)
            self._record_request(
                preview_id, normalized, expected_revision, payload_digest, normalized.id
            )
            self._db.execute(
                "UPDATE ef_memory_preview_v1 SET state='applied' WHERE preview_id=?",
                (preview_id,),
            )
            self._db.execute("COMMIT")
            return normalized
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def resolve_request(
        self,
        preview_id: str,
        evidence_ref: str,
        expected_revision: str | None,
    ) -> MemoryEntry | None:
        """Resolve only an already-applied, exact server-recorded request."""
        request = self._db.execute(
            """SELECT evidence_ref, expected_revision, memory_entry_id
            FROM ef_memory_request_v1 WHERE preview_id=?""",
            (preview_id,),
        ).fetchone()
        if request is None:
            return None
        if request[1] != expected_revision:
            raise ValueError("memory revision conflict")
        if request[0] != evidence_ref:
            raise ValueError("idempotency key mismatch")
        entry = next((row for row in self.entries() if row.id == request[2]), None)
        if entry is None:
            raise ValueError("broken memory request history")
        return entry

    def _record_request(
        self,
        preview_id: str,
        entry: MemoryEntry,
        expected_revision: str | None,
        payload_digest: str,
        memory_entry_id: str,
    ) -> None:
        self._db.execute(
            """INSERT INTO ef_memory_request_v1
            (preview_id, evidence_ref, payload_digest, expected_revision, memory_entry_id)
            VALUES (?, ?, ?, ?, ?)""",
            (preview_id, entry.evidence_ref, payload_digest, expected_revision, memory_entry_id),
        )

    def _insert(self, entry: MemoryEntry) -> None:
        self._db.execute(
            """INSERT INTO ef_memory_v1
            (id, memory_key, kind, value, confirmed_at, evidence_ref, supersedes)
            VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                entry.id,
                entry.key,
                entry.kind.value,
                entry.value,
                entry.confirmed_at.isoformat(),
                entry.evidence_ref,
                entry.supersedes,
            ),
        )


def _validate_history(rows: Iterable[MemoryEntry]) -> None:
    items = tuple(rows)
    if items:
        memory_at(items, max(row.confirmed_at for row in items))


def _request_digest(entry: MemoryEntry, expected_revision: str | None) -> str:
    canonical = json.dumps(
        [entry.kind.value, entry.key, entry.value, expected_revision],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def classification_rules(entries: Iterable[MemoryEntry], as_of: datetime) -> tuple[Rule, ...]:
    """Strict schema for confirmed classification:* entries; never execute payloads."""
    result = []
    for (kind, key), entry in sorted(memory_at(entries, as_of).items()):
        if kind != MemoryKind.RULE or not key.startswith("classification:"):
            continue
        if entry.value is None:
            raise ValueError("missing classification rule payload")
        data = json.loads(entry.value, object_pairs_hook=_unique_object)
        required = {"description", "direction", "kind"}
        allowed = required | {"provider", "category", "income_source"}
        if not isinstance(data, dict) or not required <= data.keys() <= allowed:
            raise ValueError("invalid classification rule schema")
        if any(not isinstance(data[name], str) or not data[name].strip() for name in required):
            raise ValueError("invalid classification rule fields")
        provider, category = data.get("provider"), data.get("category")
        income_source = data.get("income_source")
        if provider is not None and (not isinstance(provider, str) or not provider.strip()):
            raise ValueError("invalid rule provider")
        if category is not None and not isinstance(category, str):
            raise ValueError("invalid rule category")
        if income_source is not None and (
            not isinstance(income_source, str) or not income_source.strip()
        ):
            raise ValueError("invalid income source")
        direction, event_kind = Direction(data["direction"]), Kind(data["kind"])
        if (
            direction == Direction.UNKNOWN
            or event_kind
            in {
                Kind.INTERNAL_TRANSFER,
                Kind.TRANSFER_CANDIDATE,
                Kind.NOT_BOOKED,
            }
            or (category is not None and event_kind != Kind.PURCHASE)
        ):
            raise ValueError("unsupported classification rule")
        result.append(
            Rule(
                entry.id,
                data["description"],
                direction,
                event_kind,
                Category(category) if category is not None else None,
                provider,
                income_source,
            )
        )
    return tuple(result)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def classification_corrections(
    entries: Iterable[MemoryEntry], as_of: datetime
) -> dict[str, tuple[Category, str]]:
    result = {}
    for (kind, key), entry in memory_at(entries, as_of).items():
        if kind != MemoryKind.CORRECTION or not key.startswith("correction:"):
            continue
        data = _payload(entry)
        if set(data) != {"category"} or not isinstance(data["category"], str):
            raise ValueError("invalid operation correction")
        result[key.removeprefix("correction:")] = (Category(data["category"]), entry.id)
    return result


def confirmed_income_sources(entries: Iterable[MemoryEntry], as_of: datetime) -> dict[str, str]:
    result = {}
    for (kind, key), entry in memory_at(entries, as_of).items():
        if kind != MemoryKind.INCOME_SOURCE or not key.startswith("income-source:"):
            continue
        data = _payload(entry)
        source = data.get("source")
        if set(data) != {"source"} or not isinstance(source, str) or not source.strip():
            raise ValueError("invalid confirmed income source")
        result[key.removeprefix("income-source:")] = source
    return result


def confirmed_transfer_pairs(
    entries: Iterable[MemoryEntry], as_of: datetime
) -> tuple[ConfirmedPair, ...]:
    result = []
    for (kind, key), entry in memory_at(entries, as_of).items():
        if kind != MemoryKind.TRANSFER_CONFIRMATION or not key.startswith("transfer:"):
            continue
        data = _payload(entry)
        outgoing, incoming = data.get("outgoing_id"), data.get("incoming_id")
        if (
            set(data) != {"outgoing_id", "incoming_id"}
            or not isinstance(outgoing, str)
            or not isinstance(incoming, str)
            or not outgoing.strip()
            or not incoming.strip()
            or outgoing == incoming
        ):
            raise ValueError("invalid confirmed transfer pair")
        result.append(ConfirmedPair(outgoing, incoming, entry.id))
    return tuple(result)


def _payload(entry: MemoryEntry) -> dict[str, object]:
    if entry.value is None:
        raise ValueError("missing memory payload")
    value = json.loads(entry.value, object_pairs_hook=_unique_object)
    if not isinstance(value, dict):
        raise ValueError("memory payload must be an object")
    return value

"""Atomic, local persistence for explicitly reviewed credit-history evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import RLock
from typing import Any, Literal, overload

from easy_finance.financial_domain.debt import Allocation, DebtSnapshot, debt_view
from easy_finance.financial_domain.debt_registry import (
    ConfirmedAlias,
    Contract,
    ContractAlias,
    DebtRegistry,
    DebtType,
)
from easy_finance.financial_domain.debt_terms import DebtTerm, DebtTermObservation, DebtTermsHistory
from easy_finance.financial_domain.recurring import ConfirmedDue

from .credit_import import (
    DebtAllocationDraft,
    DebtPaymentDraft,
    DebtScheduleDraft,
    DebtSnapshotDraft,
    payment_fingerprint,
    schedule_fingerprint,
    snapshot_fingerprint,
)
from .credit_review_workflow import PREVIEW_SCHEMA

MAX_PACKAGE_BYTES = 2_000_000
MAX_PENDING_PREVIEW_BYTES = 16_000_000
PREVIEW_TTL = timedelta(minutes=10)


@dataclass(frozen=True, slots=True)
class CreditImportPreview:
    id: str
    digest: str
    registry_revision: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class CreditApplyResult:
    disposition: str
    package_digest: str
    registry_revision: str


def _credit_result_json(result: CreditApplyResult) -> str:
    return _canonical(
        {
            "disposition": result.disposition,
            "package_digest": result.package_digest,
            "registry_revision": result.registry_revision,
        }
    )


def _stored_credit_result(value: str, digest: str, revision: str) -> CreditApplyResult:
    try:
        stored = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        stored = None
    if isinstance(stored, dict) and set(stored) == {
        "disposition",
        "package_digest",
        "registry_revision",
    }:
        return CreditApplyResult(**stored)
    return CreditApplyResult("already_applied", digest, revision)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _required(mapping: dict[str, Any], key: str, kind: type) -> Any:
    value = mapping.get(key)
    if not isinstance(value, kind) or (kind is bool and type(value) is not bool):
        raise ValueError(f"invalid preview field: {key}")
    return value


@overload
def _money(value: Any, *, optional: Literal[False] = False) -> Decimal: ...


@overload
def _money(value: Any, *, optional: Literal[True]) -> Decimal | None: ...


def _money(value: Any, *, optional: bool = False) -> Decimal | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise ValueError("money values must be decimal strings or unknown")
    result = Decimal(value)
    if not result.is_finite() or result < 0:
        raise ValueError("invalid monetary value")
    return result


def _money_identity(value: Decimal) -> str:
    """Normalize Decimal scale before hashing economic identities."""
    return format(value.normalize(), "f")


def _parse_allocation(value: Any) -> DebtAllocationDraft:
    if not isinstance(value, dict):
        raise ValueError("invalid allocation")
    return DebtAllocationDraft(
        _money(value.get("total")),
        _money(value.get("principal"), optional=True),
        _money(value.get("interest"), optional=True),
        _money(value.get("other"), optional=True),
    )


def _validate_provenance(value: Any, document_sha256: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("source provenance is required")
    if value.get("document_sha256") != document_sha256:
        raise ValueError("source provenance document mismatch")
    if not _required(value, "source_record_id", str).strip():
        raise ValueError("source provenance record identity is missing")
    for key in ("page_number", "row_number", "duplicate_ordinal"):
        number = value.get(key)
        minimum = 0 if key == "duplicate_ordinal" else 1
        if type(number) is not int or number < minimum:
            raise ValueError("invalid source provenance location")
    return value


def _validate_package(
    package: Any, import_scope: Literal["all", "current_confirmed"] = "all"
) -> tuple[dict[str, Any], str]:
    if not isinstance(package, dict) or package.get("schema") != PREVIEW_SCHEMA:
        raise ValueError("unsupported credit-history preview schema")
    expected_fields = {
        "schema",
        "applied",
        "document_identity",
        "review_manifest_schema",
        "contract_registration_drafts",
        "contract_mappings",
        "contract_alias_drafts",
        "current_snapshots",
        "historical_snapshots",
        "historical_debt_payment_evidence",
        "schedule_evidence",
        "upcoming_payment_candidates",
        "debt_terms_evidence",
        "source_diagnostics",
        "section_assessments",
        "items",
        "dispositions",
        "history_snapshot_items",
        "upcoming_payment_candidate_count",
        "diagnostic_count",
        "validation",
        "idempotency",
    }
    if set(package) != expected_fields:
        raise ValueError("credit preview package fields do not match the v1 contract")
    if package.get("applied") is not False:
        raise ValueError("preview package must be unapplied")
    identity = package.get("document_identity")
    if not isinstance(identity, dict) or not isinstance(identity.get("sha256"), str):
        raise ValueError("invalid document identity")
    if len(identity["sha256"]) != 64 or any(
        c not in "0123456789abcdef" for c in identity["sha256"]
    ):
        raise ValueError("invalid document fingerprint")
    for field in (
        "contract_registration_drafts",
        "contract_mappings",
        "contract_alias_drafts",
        "current_snapshots",
        "historical_snapshots",
        "historical_debt_payment_evidence",
        "schedule_evidence",
        "upcoming_payment_candidates",
        "debt_terms_evidence",
    ):
        if not isinstance(package.get(field), list):
            raise ValueError(f"invalid preview collection: {field}")
    if not isinstance(package.get("validation"), dict):
        raise ValueError("missing preview validation")
    if package["validation"].get("applied") is not False:
        raise ValueError("preview package claims prior application")
    for key in ("blocked", "conflicts"):
        value = package["validation"].get(key)
        if type(value) is not int or (value != 0 and import_scope == "all"):
            raise ValueError("preview contains blocked or conflicting evidence")

    registrations: dict[str, Contract] = {}
    for row in package["contract_registration_drafts"]:
        if not isinstance(row, dict) or row.get("confirmed") is not True:
            raise ValueError("unconfirmed contract registration")
        contract_id = _required(row, "contract_id", str)
        creditor = _required(row, "creditor_id", str)
        debt_type = DebtType(_required(row, "debt_type", str))
        currency = _required(row, "currency", str)
        if contract_id in registrations:
            raise ValueError("duplicate contract registration")
        registrations[contract_id] = Contract(contract_id, creditor, currency, debt_type)

    mappings: dict[str, tuple[str, str, str, Contract]] = {}
    for row in package["contract_mappings"]:
        if not isinstance(row, dict) or row.get("state") != "confirmed":
            continue
        source_ref = _required(row, "source_contract_ref", str)
        contract_id = _required(row, "canonical_contract_id", str)
        external_id = _required(row, "source_external_id", str)
        evidence = _required(row, "evidence_ref", str)
        registry_contract = row.get("registry_contract")
        if not isinstance(registry_contract, dict):
            raise ValueError("confirmed mapping lacks Registry facts")
        currency = _required(registry_contract, "currency", str)
        creditor = registry_contract.get("creditor_id")
        registry_kind = registry_contract.get("debt_type")
        if not isinstance(creditor, str) or not isinstance(registry_kind, str):
            raise ValueError("mapping lacks complete Registry identity")
        mapped_contract = Contract(contract_id, creditor, currency, DebtType(registry_kind))
        if contract_id in registrations and registrations[contract_id] != mapped_contract:
            raise ValueError("Registry contract identity mismatch")
        if source_ref in mappings:
            raise ValueError("multiple mappings for source contract")
        mappings[source_ref] = (contract_id, external_id, evidence, mapped_contract)

    for alias in package["contract_alias_drafts"]:
        if not isinstance(alias, dict):
            raise ValueError("invalid alias draft")
        source = _required(alias, "source", str)
        external_id = _required(alias, "external_id", str)
        contract_id = _required(alias, "contract_id", str)
        evidence = _required(alias, "evidence_ref", str)
        if source != "credistory" or not any(
            values[:3] == (contract_id, external_id, evidence) for values in mappings.values()
        ):
            raise ValueError("alias draft does not match confirmed mapping")

    contract_facts = dict(registrations)
    for _, _, _, mapped_contract in mappings.values():
        prior_contract = contract_facts.get(mapped_contract.id)
        if prior_contract is not None and prior_contract != mapped_contract:
            raise ValueError("mapping targets conflicting Registry facts")
        contract_facts[mapped_contract.id] = mapped_contract

    snapshots: list[tuple[str, DebtSnapshotDraft, str]] = []
    snapshot_collections = (
        ("current_snapshots",)
        if import_scope == "current_confirmed"
        else ("current_snapshots", "historical_snapshots")
    )
    for collection in snapshot_collections:
        for row in package[collection]:
            if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
                raise ValueError("invalid snapshot preview row")
            item = row["snapshot"]
            snapshot = DebtSnapshotDraft(
                _required(item, "contract_id", str),
                _required(item, "currency", str),
                datetime.fromisoformat(_required(item, "effective_date", str)).date(),
                datetime.fromisoformat(_required(item, "observed_date", str)).date(),
                _required(item, "source_ref", str),
                _parse_allocation(item.get("balance")),
                _money(item.get("overdue"), optional=True),
                _money(item.get("credit_limit"), optional=True),
                _required(item, "closed", bool),
            )
            if snapshot.contract_id not in contract_facts:
                raise ValueError("snapshot references unknown Registry contract")
            contract = contract_facts[snapshot.contract_id]
            if snapshot.currency != contract.currency:
                raise ValueError("snapshot currency conflicts with Registry")
            if snapshot.effective_date > snapshot.observed_date:
                raise ValueError("snapshot effective date is after observation")
            if snapshot.credit_limit is not None and contract.kind is not DebtType.REVOLVING:
                raise ValueError("credit limit is not valid for this contract type")
            DebtSnapshot(
                snapshot.contract_id,
                snapshot.currency,
                snapshot.effective_date,
                snapshot.observed_date,
                snapshot.source_ref,
                Allocation(
                    snapshot.balance.total,
                    snapshot.balance.principal,
                    snapshot.balance.interest,
                    snapshot.balance.other,
                ),
                snapshot.overdue,
                snapshot.credit_limit,
                snapshot.closed,
            )
            fingerprint = _required(row, "fingerprint", str)
            if snapshot_fingerprint(snapshot) != fingerprint:
                raise ValueError("snapshot fingerprint mismatch")
            if row.get("disposition") not in {"ready", "already_imported"}:
                raise ValueError("blocked snapshot cannot be applied")
            snapshot_key = row.get("idempotency_key")
            if not isinstance(snapshot_key, str) or not snapshot_key:
                raise ValueError("snapshot idempotency key missing")
            snapshots.append((snapshot_key, snapshot, fingerprint))

    payments: list[tuple[str, DebtPaymentDraft, str, dict[str, Any]]] = []
    payment_rows = package["historical_debt_payment_evidence"] if import_scope == "all" else ()
    for row in payment_rows:
        if not isinstance(row, dict) or row.get("payment") is None:
            continue
        item = row["payment"]
        payment = DebtPaymentDraft(
            _required(item, "event_id", str),
            _required(item, "contract_id", str),
            _required(item, "currency", str),
            datetime.fromisoformat(_required(item, "paid_on", str)).date(),
            _parse_allocation(item.get("allocation")),
        )
        if not payment.event_id.strip() or not payment.contract_id.strip():
            raise ValueError("payment event and contract identities are required")
        if payment.contract_id not in contract_facts:
            raise ValueError("payment references unknown Registry contract")
        if payment.currency != contract_facts[payment.contract_id].currency:
            raise ValueError("payment currency conflicts with Registry")
        provenance = _validate_provenance(row.get("provenance"), identity["sha256"])
        fingerprint = _required(row, "fingerprint", str)
        if payment_fingerprint(payment) != fingerprint:
            raise ValueError("payment fingerprint mismatch")
        key = _required(row, "idempotency_key", str)
        if row.get("disposition") not in {"ready", "already_imported"}:
            raise ValueError("blocked payment cannot be applied")
        payments.append((key, payment, fingerprint, provenance))

    schedules: list[tuple[str, DebtScheduleDraft, str, dict[str, Any]]] = []
    schedule_rows = package["schedule_evidence"] if import_scope == "all" else ()
    for row in schedule_rows:
        if not isinstance(row, dict) or row.get("schedule") is None:
            continue
        item = row["schedule"]
        schedule = DebtScheduleDraft(
            _required(item, "schedule_id", str),
            _required(item, "contract_id", str),
            _required(item, "currency", str),
            datetime.fromisoformat(_required(item, "due_on", str)).date(),
            _money(item.get("total")),
            _money(item.get("principal"), optional=True),
            _money(item.get("interest"), optional=True),
            _money(item.get("other"), optional=True),
        )
        if not schedule.schedule_id.strip() or not schedule.contract_id.strip():
            raise ValueError("schedule and contract identities are required")
        if schedule.contract_id not in contract_facts:
            raise ValueError("schedule references unknown Registry contract")
        if schedule.currency != contract_facts[schedule.contract_id].currency:
            raise ValueError("schedule currency conflicts with Registry")
        provenance = _validate_provenance(row.get("provenance"), identity["sha256"])
        fingerprint = _required(row, "fingerprint", str)
        if schedule_fingerprint(schedule) != fingerprint:
            raise ValueError("schedule fingerprint mismatch")
        key = _required(row, "idempotency_key", str)
        if row.get("disposition") not in {"ready", "already_imported"}:
            raise ValueError("blocked schedule cannot be applied")
        schedules.append((key, schedule, fingerprint, provenance))

    for row in package["upcoming_payment_candidates"]:
        if not isinstance(row, dict) or row.get("user_confirmed") is not True:
            raise ValueError("unconfirmed due candidate")
        if row.get("record_kind") != "recurring_due_candidate":
            raise ValueError("unsupported confirmed due kind")
        contract_id = _required(row, "contract_id", str)
        if contract_id not in contract_facts:
            raise ValueError("due references unknown Registry contract")
        currency = _required(row, "currency", str)
        amount = _money(row.get("total"))
        due_on = datetime.fromisoformat(_required(row, "due_on", str)).date()
        evidence_ref = _required(row, "source_ref", str)
        if currency != contract_facts[contract_id].currency:
            raise ValueError("due currency conflicts with Registry")
        ConfirmedDue(
            hashlib.sha256(
                f"{identity['sha256']}:{contract_id}:{due_on}:{evidence_ref}".encode()
            ).hexdigest(),
            currency,
            amount,
            due_on,
            evidence_ref,
        )

    terms: list[DebtTermObservation] = []
    for row in package["debt_terms_evidence"]:
        if not isinstance(row, dict) or row.get("confirmed") is not True:
            raise ValueError("unconfirmed debt term")
        source_ref = _required(row, "source_contract_ref", str)
        if source_ref not in mappings:
            raise ValueError("term evidence lacks confirmed contract mapping")
        contract_id = mappings[source_ref][0]
        field = _required(row, "field", str)
        term = (
            DebtTerm.NOMINAL_ANNUAL_RATE
            if field == "nominal_rate"
            else (DebtTerm.EFFECTIVE_COST if field == "effective_cost" else None)
        )
        if term is None:
            raise ValueError("unsupported debt term")
        value = row.get("value")
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            raise ValueError("invalid rate evidence")
        rate = Decimal(str(value))
        unit = _required(row, "unit", str)
        if unit == "percent":
            rate /= Decimal(100)
        elif unit != "fraction":
            raise ValueError("unsupported rate unit")
        if not rate.is_finite() or rate < 0:
            raise ValueError("invalid rate evidence")
        effective = datetime.fromisoformat(_required(row, "effective_date", str)).date()
        observed = datetime.fromisoformat(_required(row, "observed_date", str)).date()
        terms.append(
            DebtTermObservation(
                contract_id,
                term,
                rate,
                effective,
                observed,
                _required(row, "source_ref", str),
                True,
            )
        )

    # Package-level `confirmed` is evidence metadata, never apply authorization.
    return {
        "document": identity["sha256"],
        "registrations": registrations,
        "contract_facts": contract_facts,
        "mappings": mappings,
        "snapshots": snapshots,
        "payments": payments,
        "schedules": schedules,
        "dues": package["upcoming_payment_candidates"],
        "terms": terms,
        "import_scope": import_scope,
        "excluded": {
            name: len(package[name])
            for name in (
                ("historical_snapshots", "historical_debt_payment_evidence", "schedule_evidence")
                if import_scope == "current_confirmed"
                else ()
            )
        },
        "source_package": package,
    }, hashlib.sha256(
        _canonical(
            package if import_scope == "all" else {"package": package, "import_scope": import_scope}
        ).encode("utf-8")
    ).hexdigest()


class CreditObligationStore:
    """The sidecar owns all credit evidence; apply is a single BEGIN IMMEDIATE."""

    def __init__(self, database: Path | str) -> None:
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            self._initialize(db)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _initialize(db: sqlite3.Connection) -> None:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS ef_credit_contract_v1(
          id TEXT PRIMARY KEY, creditor_id TEXT NOT NULL, currency TEXT NOT NULL,
          kind TEXT NOT NULL, source_document TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ef_credit_alias_v1(
          source TEXT NOT NULL, external_id TEXT NOT NULL, contract_id TEXT NOT NULL,
          evidence_ref TEXT NOT NULL, PRIMARY KEY(source, external_id),
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_snapshot_v1(
          idempotency_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, contract_id TEXT NOT NULL,
          currency TEXT NOT NULL, effective_date TEXT NOT NULL, observed_date TEXT NOT NULL,
          source_ref TEXT NOT NULL, payload TEXT NOT NULL,
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_payment_evidence_v1(
          idempotency_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, contract_id TEXT NOT NULL,
          event_id TEXT NOT NULL, payload TEXT NOT NULL,
          UNIQUE(contract_id,event_id),
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_schedule_evidence_v1(
          idempotency_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, contract_id TEXT NOT NULL,
          schedule_id TEXT NOT NULL, payload TEXT NOT NULL, UNIQUE(contract_id,schedule_id),
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_due_v1(
          id TEXT PRIMARY KEY, contract_id TEXT NOT NULL, currency TEXT NOT NULL,
          amount TEXT NOT NULL, due_on TEXT NOT NULL, evidence_ref TEXT NOT NULL,
          source_document TEXT NOT NULL,
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_due_source_v1(
          due_id TEXT NOT NULL, evidence_ref TEXT NOT NULL, source_document TEXT NOT NULL,
          PRIMARY KEY(due_id,evidence_ref,source_document),
          FOREIGN KEY(due_id) REFERENCES ef_credit_due_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_term_v1(
          contract_id TEXT NOT NULL, term TEXT NOT NULL, value TEXT NOT NULL,
          effective_on TEXT NOT NULL, observed_on TEXT NOT NULL, evidence_ref TEXT NOT NULL,
          PRIMARY KEY(contract_id, term, effective_on, evidence_ref),
          FOREIGN KEY(contract_id) REFERENCES ef_credit_contract_v1(id));
        CREATE TABLE IF NOT EXISTS ef_credit_import_v1(
          import_id INTEGER PRIMARY KEY AUTOINCREMENT, document_sha256 TEXT NOT NULL,
          package_digest TEXT NOT NULL, applied_at TEXT NOT NULL,
          request_key TEXT NOT NULL UNIQUE, package_payload TEXT NOT NULL,
          import_scope TEXT NOT NULL DEFAULT 'all',
          UNIQUE(document_sha256,package_digest));
        CREATE TABLE IF NOT EXISTS ef_credit_preview_request_v1(
          preview_id TEXT PRIMARY KEY, package_digest TEXT NOT NULL, request_key TEXT NOT NULL,
          registry_revision TEXT NOT NULL, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS ef_credit_pending_preview_v1(
          preview_id TEXT PRIMARY KEY, package_json TEXT NOT NULL, package_digest TEXT NOT NULL,
          import_scope TEXT NOT NULL, registry_revision TEXT NOT NULL, expires_at TEXT NOT NULL,
          state TEXT NOT NULL CHECK(state IN ('pending','confirmed','declined','applied')),
          created_at TEXT NOT NULL);
        """)
        db.execute("BEGIN IMMEDIATE")
        # Older v1 allowed one import per PDF; retain every explicitly approved revision.
        import_columns = db.execute("PRAGMA table_info(ef_credit_import_v1)").fetchall()
        if any(row["name"] == "document_sha256" and row["pk"] for row in import_columns):
            db.execute("ALTER TABLE ef_credit_import_v1 RENAME TO ef_credit_import_v1_legacy")
            db.execute("""CREATE TABLE ef_credit_import_v1(
              import_id INTEGER PRIMARY KEY AUTOINCREMENT, document_sha256 TEXT NOT NULL,
              package_digest TEXT NOT NULL, applied_at TEXT NOT NULL,
              request_key TEXT NOT NULL UNIQUE, package_payload TEXT NOT NULL,
              import_scope TEXT NOT NULL DEFAULT 'all',
              UNIQUE(document_sha256,package_digest))""")
            db.execute("""INSERT INTO ef_credit_import_v1
              (document_sha256,package_digest,applied_at,request_key,package_payload,import_scope)
              SELECT document_sha256,package_digest,applied_at,request_key,package_payload,'all'
              FROM ef_credit_import_v1_legacy""")
            db.execute("DROP TABLE ef_credit_import_v1_legacy")
        elif not any(row["name"] == "import_scope" for row in import_columns):
            db.execute(
                "ALTER TABLE ef_credit_import_v1 "
                "ADD COLUMN import_scope TEXT NOT NULL DEFAULT 'all'"
            )
        db.execute("""INSERT OR IGNORE INTO ef_credit_due_source_v1
          (due_id,evidence_ref,source_document)
          SELECT id,evidence_ref,source_document FROM ef_credit_due_v1""")
        # Normalize due IDs created by the earlier source-reference-based v1 scheme.
        for row in db.execute("SELECT * FROM ef_credit_due_v1").fetchall():
            canonical_id = hashlib.sha256(
                f"{row['contract_id']}:{row['due_on']}:{row['currency']}:{_money_identity(Decimal(row['amount']))}".encode()
            ).hexdigest()
            if canonical_id == row["id"]:
                continue
            db.execute(
                "INSERT OR IGNORE INTO ef_credit_due_v1 "
                "(id,contract_id,currency,amount,due_on,evidence_ref,source_document) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    canonical_id,
                    row["contract_id"],
                    row["currency"],
                    row["amount"],
                    row["due_on"],
                    row["evidence_ref"],
                    row["source_document"],
                ),
            )
            old_sources = db.execute(
                "SELECT evidence_ref,source_document FROM ef_credit_due_source_v1 WHERE due_id=?",
                (row["id"],),
            ).fetchall()
            for source in old_sources:
                db.execute(
                    "INSERT OR IGNORE INTO ef_credit_due_source_v1 VALUES(?,?,?)",
                    (canonical_id, source[0], source[1]),
                )
            db.execute("DELETE FROM ef_credit_due_source_v1 WHERE due_id=?", (row["id"],))
            db.execute("DELETE FROM ef_credit_due_v1 WHERE id=?", (row["id"],))
        db.execute("COMMIT")

    def _registry(self, db: sqlite3.Connection) -> DebtRegistry:
        contracts = tuple(
            Contract(row["id"], row["creditor_id"], row["currency"], DebtType(row["kind"]))
            for row in db.execute("SELECT * FROM ef_credit_contract_v1")
        )
        aliases = tuple(
            ConfirmedAlias(
                ContractAlias(row["source"], row["external_id"]),
                row["contract_id"],
                row["evidence_ref"],
            )
            for row in db.execute("SELECT * FROM ef_credit_alias_v1")
        )
        return DebtRegistry(contracts, aliases)

    def registry(self) -> DebtRegistry:
        with closing(self._connect()) as db:
            return self._registry(db)

    def revision(self) -> str:
        registry = self.registry()
        payload = {
            "contracts": [
                (c.id, c.creditor_id, c.currency, c.kind.value) for c in registry.contracts
            ],
            "aliases": [
                (a.alias.source, a.alias.external_id, a.contract_id, a.evidence_ref)
                for a in registry.links
            ],
        }
        return hashlib.sha256(_canonical(payload).encode()).hexdigest()

    def import_history(self) -> tuple[dict[str, Any], ...]:
        with closing(self._connect()) as db:
            return tuple(
                dict(row)
                for row in db.execute(
                    "SELECT document_sha256, package_digest, applied_at, request_key, import_id, "
                    "import_scope "
                    "FROM ef_credit_import_v1 ORDER BY import_id"
                )
            )

    def resolve_applied_request(
        self, preview_id: str, request_key: str
    ) -> CreditApplyResult | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT package_digest, request_key, registry_revision, result "
                "FROM ef_credit_preview_request_v1 WHERE preview_id=?",
                (preview_id,),
            ).fetchone()
        if row is None:
            return None
        if row[1] != request_key:
            raise ValueError("idempotency request key mismatch")
        return _stored_credit_result(row[3], row[0], row[2])

    def snapshots(self) -> tuple[dict[str, Any], ...]:
        with closing(self._connect()) as db:
            return tuple(
                dict(row)
                for row in db.execute("SELECT * FROM ef_credit_snapshot_v1 ORDER BY effective_date")
            )

    def obligations(self, as_of: datetime) -> tuple[dict[str, Any], ...]:
        with closing(self._connect()) as db:
            registry = self._registry(db)
            snapshots = tuple(
                dict(row)
                for row in db.execute(
                    "SELECT * FROM ef_credit_snapshot_v1 WHERE observed_date<=?",
                    (as_of.date().isoformat(),),
                )
            )
            terms = self.terms()
        domain_rows = []
        by_id: dict[str, list[dict[str, Any]]] = {}
        for row in snapshots:
            payload = json.loads(row["payload"])
            balance = payload["balance"]
            domain_snapshot = DebtSnapshot(
                row["contract_id"],
                row["currency"],
                datetime.fromisoformat(row["effective_date"]).date(),
                datetime.fromisoformat(row["observed_date"]).date(),
                row["source_ref"],
                Allocation(
                    Decimal(balance["total"]),
                    _decimal(balance["principal"]),
                    _decimal(balance["interest"]),
                    _decimal(balance["other"]),
                ),
                _decimal(payload["overdue"]),
                _decimal(payload["credit_limit"]),
                payload["closed"],
            )
            domain_rows.append(domain_snapshot)
            by_id.setdefault(domain_snapshot.contract_id, []).append(row)
        view = debt_view(domain_rows, as_of.date())
        conflicted = set(view.conflicts)
        selected = {row.contract_id: row for row in view.selected}
        result = []
        for contract in registry.contracts:
            chosen_snapshot = selected.get(contract.id)
            candidate = max(
                by_id.get(contract.id, ()), key=lambda row: row["effective_date"], default=None
            )
            term_values = {}
            for kind in DebtTerm:
                chosen = terms.select(contract.id, kind, as_of.date())
                term_values[kind.value] = {
                    "value": None if chosen.value is None else str(chosen.value),
                    "effective_on": None
                    if chosen.effective_on is None
                    else chosen.effective_on.isoformat(),
                    "observed_on": None
                    if chosen.observed_on is None
                    else chosen.observed_on.isoformat(),
                    "evidence_refs": list(chosen.evidence_refs),
                    "conflict": chosen.conflict,
                }
            result.append(
                {
                    "contract_id": contract.id,
                    "creditor_id": contract.creditor_id,
                    "debt_type": contract.kind.value,
                    "currency": contract.currency,
                    "snapshot": None
                    if chosen_snapshot is None
                    else {
                        "balance": str(chosen_snapshot.balance.total),
                        "principal": _str(chosen_snapshot.balance.principal),
                        "interest": _str(chosen_snapshot.balance.interest),
                        "other": _str(chosen_snapshot.balance.other),
                        "overdue": _str(chosen_snapshot.overdue),
                        "credit_limit": _str(chosen_snapshot.credit_limit),
                        "utilization": (
                            None
                            if chosen_snapshot.utilization is None
                            else str(chosen_snapshot.utilization)
                        ),
                        "effective_date": chosen_snapshot.effective_date.isoformat(),
                        "observed_date": chosen_snapshot.observed_date.isoformat(),
                        "source_ref": chosen_snapshot.source_ref,
                        "closed": chosen_snapshot.closed,
                    },
                    "conflict": contract.id in conflicted,
                    "incomplete": (
                        chosen_snapshot is None or contract.id in set(view.incomplete_contracts)
                    ),
                    "terms": term_values,
                    "source": "credit_history",
                    "data_as_of": None if candidate is None else candidate["observed_date"],
                }
            )
        return tuple(result)

    def upcoming_dues(self, start: datetime, end: datetime) -> tuple[dict[str, Any], ...]:
        with closing(self._connect()) as db:
            rows = db.execute(
                """SELECT d.id,d.contract_id,c.creditor_id,d.currency,d.amount,d.due_on,
                d.evidence_ref,d.source_document,
                (SELECT group_concat(s.evidence_ref, char(10)) FROM ef_credit_due_source_v1 s
                  WHERE s.due_id=d.id) AS evidence_refs,
                (SELECT group_concat(s.source_document, char(10)) FROM ef_credit_due_source_v1 s
                  WHERE s.due_id=d.id) AS source_documents,
                (SELECT count(DISTINCT other.amount) FROM ef_credit_due_v1 other
                  WHERE other.contract_id=d.contract_id AND other.due_on=d.due_on)>1 AS conflict
                FROM ef_credit_due_v1 d
                JOIN ef_credit_contract_v1 c ON c.id=d.contract_id
                WHERE d.due_on>=? AND d.due_on<? ORDER BY d.due_on,d.id""",
                (start.date().isoformat(), end.date().isoformat()),
            ).fetchall()
        return tuple(
            {
                **dict(row),
                "evidence_refs": row["evidence_refs"].split("\n")
                if row["evidence_refs"]
                else [row["evidence_ref"]],
                "provenance": [
                    {"evidence_ref": evidence_ref, "source_document": source_document}
                    for evidence_ref, source_document in zip(
                        row["evidence_refs"].split("\n") if row["evidence_refs"] else [],
                        row["source_documents"].split("\n") if row["source_documents"] else [],
                        strict=True,
                    )
                ],
                "conflict": bool(row["conflict"]),
            }
            for row in rows
        )

    def terms(self) -> DebtTermsHistory:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM ef_credit_term_v1").fetchall()
        return DebtTermsHistory(
            tuple(
                DebtTermObservation(
                    row["contract_id"],
                    DebtTerm(row["term"]),
                    Decimal(row["value"]),
                    datetime.fromisoformat(row["effective_on"]).date(),
                    datetime.fromisoformat(row["observed_on"]).date(),
                    row["evidence_ref"],
                    True,
                )
                for row in rows
            )
        )

    def apply(
        self,
        parsed: dict[str, Any],
        digest: str,
        request_key: str,
        preview_id: str,
        expected_revision: str,
        now: datetime | None = None,
    ) -> CreditApplyResult:
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            preview = db.execute(
                "SELECT package_digest,request_key,registry_revision,result "
                "FROM ef_credit_preview_request_v1 WHERE preview_id=?",
                (preview_id,),
            ).fetchone()
            if preview:
                if (
                    preview[0] != digest
                    or preview[1] != request_key
                    or preview[2] != expected_revision
                ):
                    raise ValueError("preview authorization mismatch")
                db.execute("COMMIT")
                return _stored_credit_result(preview[3], digest, expected_revision)
            pending = db.execute(
                "SELECT package_digest,registry_revision,expires_at,state "
                "FROM ef_credit_pending_preview_v1 WHERE preview_id=?",
                (preview_id,),
            ).fetchone()
            if pending is None or pending[3] != "confirmed":
                raise ValueError("explicit confirmation required")
            if pending[0] != digest or pending[1] != expected_revision:
                raise ValueError("preview authorization mismatch")
            if datetime.fromisoformat(pending[2]) <= (now or datetime.now(UTC)):
                raise ValueError("confirmation expired")
            imported = db.execute(
                "SELECT package_digest, request_key FROM ef_credit_import_v1 "
                "WHERE document_sha256=? AND package_digest=?",
                (parsed["document"], digest),
            ).fetchone()
            if imported:
                if imported[1] != request_key:
                    raise ValueError("document already applied with different package or request")
                result = CreditApplyResult("already_applied", digest, expected_revision)
                db.execute(
                    "INSERT INTO ef_credit_preview_request_v1 VALUES(?,?,?,?,?)",
                    (
                        preview_id,
                        digest,
                        request_key,
                        expected_revision,
                        _credit_result_json(result),
                    ),
                )
                db.execute(
                    "UPDATE ef_credit_pending_preview_v1 SET state='applied' WHERE preview_id=?",
                    (preview_id,),
                )
                db.execute("COMMIT")
                return result
            revision = self.revision_in(db)
            if revision != expected_revision:
                raise ValueError("Registry revision conflict")
            key_row = db.execute(
                "SELECT document_sha256,package_digest FROM ef_credit_import_v1 "
                "WHERE request_key=?",
                (request_key,),
            ).fetchone()
            if key_row:
                raise ValueError("document already applied with different package or request")
            current = self._registry(db)
            for contract in parsed["registrations"].values():
                prior_contract = next((c for c in current.contracts if c.id == contract.id), None)
                if prior_contract and prior_contract != contract:
                    raise ValueError("canonical contract identity conflict")
                if not prior_contract:
                    db.execute(
                        "INSERT INTO ef_credit_contract_v1 VALUES(?,?,?,?,?)",
                        (
                            contract.id,
                            contract.creditor_id,
                            contract.currency,
                            contract.kind.value,
                            parsed["document"],
                        ),
                    )
            current = self._registry(db)
            for _, (contract_id, external_id, evidence, mapped_contract) in parsed[
                "mappings"
            ].items():
                current_contract = next(
                    (contract for contract in current.contracts if contract.id == contract_id),
                    None,
                )
                if current_contract != mapped_contract:
                    raise ValueError("mapping target is absent or conflicting in current Registry")
                alias = ContractAlias("credistory", external_id)
                resolved = self._registry(db).resolve(alias)
                if resolved and resolved.id != contract_id:
                    raise ValueError("alias identity conflict")
                if not resolved:
                    db.execute(
                        "INSERT INTO ef_credit_alias_v1 VALUES(?,?,?,?)",
                        (alias.source, alias.external_id, contract_id, evidence),
                    )
            for key, snapshot, fingerprint in parsed["snapshots"]:
                # Package revisions append evidence instead of replacing its earlier version.
                key = f"{digest}:{key}"
                prior_row = db.execute(
                    "SELECT fingerprint FROM ef_credit_snapshot_v1 WHERE idempotency_key=?", (key,)
                ).fetchone()
                if prior_row and prior_row[0] != fingerprint:
                    raise ValueError("snapshot idempotency conflict")
                if not prior_row:
                    payload = _canonical(
                        {
                            "balance": snapshot.balance.__dict__
                            if hasattr(snapshot.balance, "__dict__")
                            else {
                                "total": str(snapshot.balance.total),
                                "principal": _str(snapshot.balance.principal),
                                "interest": _str(snapshot.balance.interest),
                                "other": _str(snapshot.balance.other),
                            },
                            "overdue": _str(snapshot.overdue),
                            "credit_limit": _str(snapshot.credit_limit),
                            "closed": snapshot.closed,
                        }
                    )
                    db.execute(
                        "INSERT INTO ef_credit_snapshot_v1 VALUES(?,?,?,?,?,?,?,?)",
                        (
                            key,
                            fingerprint,
                            snapshot.contract_id,
                            snapshot.currency,
                            snapshot.effective_date.isoformat(),
                            snapshot.observed_date.isoformat(),
                            snapshot.source_ref,
                            payload,
                        ),
                    )
            for key, payment, fingerprint, provenance in parsed["payments"]:
                prior_row = db.execute(
                    "SELECT fingerprint FROM ef_credit_payment_evidence_v1 WHERE idempotency_key=?",
                    (key,),
                ).fetchone()
                event_row = db.execute(
                    "SELECT fingerprint FROM ef_credit_payment_evidence_v1 "
                    "WHERE contract_id=? AND event_id=?",
                    (payment.contract_id, payment.event_id),
                ).fetchone()
                if prior_row and prior_row[0] != fingerprint:
                    raise ValueError("payment idempotency conflict")
                if event_row and event_row[0] != fingerprint:
                    raise ValueError("conflicting payment evidence identity")
                if not prior_row and not event_row:
                    db.execute(
                        "INSERT INTO ef_credit_payment_evidence_v1 VALUES(?,?,?,?,?)",
                        (
                            key,
                            fingerprint,
                            payment.contract_id,
                            payment.event_id,
                            _canonical(
                                {
                                    "currency": payment.currency,
                                    "paid_on": payment.paid_on.isoformat(),
                                    "total": str(payment.allocation.total),
                                    "principal": _str(payment.allocation.principal),
                                    "interest": _str(payment.allocation.interest),
                                    "other": _str(payment.allocation.other),
                                    "provenance": provenance,
                                }
                            ),
                        ),
                    )
            for key, schedule, fingerprint, provenance in parsed["schedules"]:
                prior_row = db.execute(
                    "SELECT fingerprint FROM ef_credit_schedule_evidence_v1 "
                    "WHERE idempotency_key=?",
                    (key,),
                ).fetchone()
                if prior_row and prior_row[0] != fingerprint:
                    raise ValueError("schedule idempotency conflict")
                schedule_row = db.execute(
                    "SELECT fingerprint FROM ef_credit_schedule_evidence_v1 "
                    "WHERE contract_id=? AND schedule_id=?",
                    (schedule.contract_id, schedule.schedule_id),
                ).fetchone()
                if schedule_row and schedule_row[0] != fingerprint:
                    raise ValueError("conflicting schedule evidence identity")
                if not prior_row and not schedule_row:
                    db.execute(
                        "INSERT INTO ef_credit_schedule_evidence_v1 VALUES(?,?,?,?,?)",
                        (
                            key,
                            fingerprint,
                            schedule.contract_id,
                            schedule.schedule_id,
                            _canonical(
                                {
                                    "due_on": schedule.due_on.isoformat(),
                                    "total": str(schedule.total),
                                    "principal": _str(schedule.principal),
                                    "interest": _str(schedule.interest),
                                    "other": _str(schedule.other),
                                    "provenance": provenance,
                                }
                            ),
                        ),
                    )
            for due in parsed["dues"]:
                amount = str(_money(due["total"]))
                amount_identity = _money_identity(Decimal(amount))
                due_id = hashlib.sha256(
                    f"{due['contract_id']}:{due['due_on']}:{due['currency']}:{amount_identity}".encode()
                ).hexdigest()
                prior_due = db.execute(
                    "SELECT currency,amount FROM ef_credit_due_v1 WHERE id=?", (due_id,)
                ).fetchone()
                if prior_due and (
                    prior_due[0] != due["currency"] or Decimal(prior_due[1]) != Decimal(amount)
                ):
                    raise ValueError("conflicting confirmed due identity")
                db.execute(
                    "INSERT OR IGNORE INTO ef_credit_due_v1 VALUES(?,?,?,?,?,?,?)",
                    (
                        due_id,
                        due["contract_id"],
                        due["currency"],
                        amount,
                        due["due_on"],
                        due["source_ref"],
                        parsed["document"],
                    ),
                )
                db.execute(
                    "INSERT OR IGNORE INTO ef_credit_due_source_v1 VALUES(?,?,?)",
                    (due_id, due["source_ref"], parsed["document"]),
                )
            for term in parsed["terms"]:
                prior_term = db.execute(
                    "SELECT value FROM ef_credit_term_v1 WHERE contract_id=? AND term=? "
                    "AND effective_on=? AND evidence_ref=?",
                    (
                        term.contract_id,
                        term.term.value,
                        term.effective_on.isoformat(),
                        term.evidence_ref,
                    ),
                ).fetchone()
                if prior_term and prior_term[0] != str(term.value):
                    raise ValueError("conflicting debt term evidence identity")
                if not prior_term:
                    db.execute(
                        "INSERT INTO ef_credit_term_v1 VALUES(?,?,?,?,?,?)",
                        (
                            term.contract_id,
                            term.term.value,
                            str(term.value),
                            term.effective_on.isoformat(),
                            term.observed_on.isoformat(),
                            term.evidence_ref,
                        ),
                    )
            applied_at = datetime.now(UTC).isoformat()
            db.execute(
                "INSERT INTO ef_credit_import_v1 "
                "(document_sha256,package_digest,applied_at,request_key,package_payload,"
                "import_scope) "
                "VALUES(?,?,?,?,?,?)",
                (
                    parsed["document"],
                    digest,
                    applied_at,
                    request_key,
                    _canonical(parsed["source_package"]),
                    parsed["import_scope"],
                ),
            )
            new_revision = self.revision_in(db)
            result = CreditApplyResult("applied", digest, new_revision)
            db.execute(
                "INSERT INTO ef_credit_preview_request_v1 VALUES(?,?,?,?,?)",
                (preview_id, digest, request_key, revision, _credit_result_json(result)),
            )
            db.execute(
                "UPDATE ef_credit_pending_preview_v1 SET state='applied' WHERE preview_id=?",
                (preview_id,),
            )
            db.execute("COMMIT")
            return result
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def revision_in(self, db: sqlite3.Connection) -> str:
        registry = self._registry(db)
        payload = {
            "contracts": [
                (c.id, c.creditor_id, c.currency, c.kind.value) for c in registry.contracts
            ],
            "aliases": [
                (a.alias.source, a.alias.external_id, a.contract_id, a.evidence_ref)
                for a in registry.links
            ],
        }
        return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _decimal(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


class CreditImportService:
    """Persisted preview; apply requires a server-issued, digest-bound confirmation."""

    def __init__(self, database: Path | str, *, clock: Any = None) -> None:
        self.store = CreditObligationStore(database)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = RLock()

    def _expire(self) -> None:
        now = self._clock()
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM ef_credit_pending_preview_v1 "
                "WHERE state IN ('pending','confirmed') AND expires_at<=?",
                (now.isoformat(),),
            )
            db.execute(
                "DELETE FROM ef_credit_pending_preview_v1 "
                "WHERE state IN ('pending','confirmed') AND preview_id NOT IN ("
                "SELECT preview_id FROM ef_credit_pending_preview_v1 "
                "WHERE state IN ('pending','confirmed') ORDER BY created_at DESC LIMIT 64)"
            )
            db.execute(
                "DELETE FROM ef_credit_pending_preview_v1 WHERE state='applied' "
                "AND preview_id NOT IN (SELECT preview_id FROM ef_credit_pending_preview_v1 "
                "WHERE state='applied' ORDER BY created_at DESC LIMIT 64)"
            )
            db.execute(
                "DELETE FROM ef_credit_pending_preview_v1 WHERE state='declined' "
                "AND preview_id NOT IN (SELECT preview_id FROM ef_credit_pending_preview_v1 "
                "WHERE state='declined' ORDER BY created_at DESC LIMIT 64)"
            )
            db.commit()

    def preview(
        self, package_json: str, import_scope: Literal["all", "current_confirmed"] = "all"
    ) -> CreditImportPreview:
        if (
            not isinstance(package_json, str)
            or len(package_json.encode("utf-8")) > MAX_PACKAGE_BYTES
        ):
            raise ValueError("credit preview package exceeds size limit")
        package = json.loads(
            package_json,
            object_pairs_hook=_unique_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid JSON number")),
        )
        if import_scope not in {"all", "current_confirmed"}:
            raise ValueError("unsupported credit-history import scope")
        parsed, digest = _validate_package(package, import_scope)
        with self._lock:
            self._expire()
            preview_id = str(uuid.uuid4())
            expires = self._clock() + PREVIEW_TTL
            revision = self.store.revision()
            with closing(self.store._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                active, pending_bytes = db.execute(
                    "SELECT count(*),coalesce(sum(length(cast(package_json AS blob))),0) "
                    "FROM ef_credit_pending_preview_v1 WHERE state IN ('pending','confirmed')"
                ).fetchone()
                if (
                    active >= 64
                    or pending_bytes + len(package_json.encode("utf-8")) > MAX_PENDING_PREVIEW_BYTES
                ):
                    db.rollback()
                    raise ValueError("credit preview capacity reached")
                db.execute(
                    "INSERT INTO ef_credit_pending_preview_v1 VALUES(?,?,?,?,?,?,?,?)",
                    (
                        preview_id,
                        package_json,
                        digest,
                        import_scope,
                        revision,
                        expires.isoformat(),
                        "pending",
                        self._clock().isoformat(),
                    ),
                )
                db.commit()
            return CreditImportPreview(preview_id, digest, revision, expires)

    def confirm(self, preview_id: str, digest: str) -> None:
        with self._lock:
            self._expire()
            now = self._clock()
            with closing(self.store._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                pending = db.execute(
                    "SELECT package_digest,expires_at,state "
                    "FROM ef_credit_pending_preview_v1 WHERE preview_id=?",
                    (preview_id,),
                ).fetchone()
                if (
                    pending is None
                    or datetime.fromisoformat(pending[1]) <= now
                    or pending[0] != digest
                ):
                    db.rollback()
                    raise ValueError("confirmation does not match an active preview")
                if pending[2] == "declined":
                    db.rollback()
                    raise ValueError("declined preview cannot be confirmed")
                if pending[2] == "applied":
                    db.rollback()
                    return
                full = db.execute(
                    "SELECT package_json,import_scope,registry_revision FROM "
                    "ef_credit_pending_preview_v1 WHERE preview_id=?",
                    (preview_id,),
                ).fetchone()
                _, checked_digest = _validate_package(
                    json.loads(full[0], object_pairs_hook=_unique_pairs), full[1]
                )
                if checked_digest != digest or self.store.revision_in(db) != full[2]:
                    db.rollback()
                    raise ValueError("Registry revision conflict or preview content mismatch")
                db.execute(
                    "UPDATE ef_credit_pending_preview_v1 SET state='confirmed' WHERE preview_id=?",
                    (preview_id,),
                )
                db.commit()

    def decline(self, preview_id: str, digest: str) -> None:
        with self._lock:
            self._expire()
            now = self._clock()
            with closing(self.store._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute(
                    "SELECT package_digest,expires_at,state FROM ef_credit_pending_preview_v1 "
                    "WHERE preview_id=?",
                    (preview_id,),
                ).fetchone()
                if row is None or row[0] != digest or datetime.fromisoformat(row[1]) <= now:
                    db.rollback()
                    raise ValueError("preview missing, expired, or digest mismatch")
                if row[2] == "applied":
                    db.rollback()
                    raise ValueError("applied preview cannot be declined")
                db.execute(
                    "UPDATE ef_credit_pending_preview_v1 SET state='declined' WHERE preview_id=?",
                    (preview_id,),
                )
                db.commit()

    def preview_details(self, preview_id: str) -> dict[str, Any]:
        with self._lock:
            self._expire()
            with closing(self.store._connect()) as db:
                row = db.execute(
                    "SELECT package_json,package_digest,import_scope,registry_revision,"
                    "expires_at,state FROM ef_credit_pending_preview_v1 WHERE preview_id=?",
                    (preview_id,),
                ).fetchone()
            if row is None or datetime.fromisoformat(row[4]) <= self._clock():
                raise ValueError("active credit-history preview not found")
            package = json.loads(row[0], object_pairs_hook=_unique_pairs)
            parsed, checked_digest = _validate_package(package, row[2])
            digest, revision = row[1], row[3]
            if checked_digest != digest:
                raise ValueError("stored credit preview digest mismatch")
            expires_at = datetime.fromisoformat(row[4])
            return {
                "preview_id": preview_id,
                "digest": digest,
                "expires_at": expires_at.isoformat(),
                "expected_registry_revision": revision.removesuffix(":confirmed"),
                "import_scope": parsed["import_scope"],
                "excluded_unapplied": parsed["excluded"],
                "package_validation": parsed["source_package"]["validation"],
                "source_conflicts": parsed["source_package"].get("source_diagnostics", []),
                "conflict_summary": {
                    "count": parsed["source_package"]["validation"].get("conflicts", 0),
                    "evidence": parsed["source_package"].get("source_diagnostics", []),
                },
                "section_assessments": parsed["source_package"].get("section_assessments", []),
                "snapshot_changes": [
                    {
                        "period": period,
                        "included": period == "current" or parsed["import_scope"] == "all",
                        **item,
                    }
                    for period, collection in (
                        ("current", "current_snapshots"),
                        ("historical", "historical_snapshots"),
                    )
                    for item in parsed["source_package"][collection]
                ],
                "unapplied_excluded_evidence": (
                    {name: parsed["source_package"][name] for name in parsed["excluded"]}
                ),
                "document_sha256": parsed["document"],
                "contracts": [
                    {
                        "id": contract.id,
                        "creditor_id": contract.creditor_id,
                        "debt_type": contract.kind.value,
                        "currency": contract.currency,
                    }
                    for contract in parsed["contract_facts"].values()
                ],
                "aliases": [
                    {
                        "source": "credistory",
                        "external_id": external_id,
                        "contract_id": contract_id,
                        "evidence_ref": evidence,
                    }
                    for contract_id, external_id, evidence, _ in parsed["mappings"].values()
                ],
                "snapshots": [
                    {
                        "contract_id": snapshot.contract_id,
                        "balance": str(snapshot.balance.total),
                        "principal": _str(snapshot.balance.principal),
                        "interest": _str(snapshot.balance.interest),
                        "other": _str(snapshot.balance.other),
                        "overdue": _str(snapshot.overdue),
                        "credit_limit": _str(snapshot.credit_limit),
                        "currency": snapshot.currency,
                        "effective_date": snapshot.effective_date.isoformat(),
                        "observed_date": snapshot.observed_date.isoformat(),
                        "source_ref": snapshot.source_ref,
                        "closed": snapshot.closed,
                        "unknown_allocation": any(
                            value is None
                            for value in (
                                snapshot.balance.principal,
                                snapshot.balance.interest,
                                snapshot.balance.other,
                            )
                        ),
                    }
                    for _, snapshot, _ in parsed["snapshots"]
                ],
                "unknown_values": [
                    {
                        "contract_id": snapshot.contract_id,
                        "field": field,
                        "source_ref": snapshot.source_ref,
                    }
                    for _, snapshot, _ in parsed["snapshots"]
                    for field, value in (
                        ("principal", snapshot.balance.principal),
                        ("interest", snapshot.balance.interest),
                        ("other", snapshot.balance.other),
                        ("overdue", snapshot.overdue),
                        ("credit_limit", snapshot.credit_limit),
                    )
                    if value is None
                ],
                "confirmed_dues": parsed["dues"],
                "historical_payment_evidence": [
                    {
                        "event_id": payment.event_id,
                        "contract_id": payment.contract_id,
                        "paid_on": payment.paid_on.isoformat(),
                        "currency": payment.currency,
                        "total": str(payment.allocation.total),
                        "principal": _str(payment.allocation.principal),
                        "interest": _str(payment.allocation.interest),
                        "other": _str(payment.allocation.other),
                        "provenance": provenance,
                    }
                    for _, payment, _, provenance in parsed["payments"]
                ],
                "schedule_evidence": [
                    {
                        "schedule_id": schedule.schedule_id,
                        "contract_id": schedule.contract_id,
                        "due_on": schedule.due_on.isoformat(),
                        "currency": schedule.currency,
                        "total": str(schedule.total),
                        "principal": _str(schedule.principal),
                        "interest": _str(schedule.interest),
                        "other": _str(schedule.other),
                        "provenance": provenance,
                    }
                    for _, schedule, _, provenance in parsed["schedules"]
                ],
                "rate_evidence": [
                    {
                        "contract_id": term.contract_id,
                        "term": term.term.value,
                        "value": str(term.value),
                        "effective_on": term.effective_on.isoformat(),
                        "observed_on": term.observed_on.isoformat(),
                        "evidence_ref": term.evidence_ref,
                    }
                    for term in parsed["terms"]
                ],
                "requires_explicit_confirmation": True,
            }

    def apply(self, preview_id: str, request_key: str) -> CreditApplyResult:
        if not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 200:
            raise ValueError("valid idempotency request key required")
        with self._lock:
            self._expire()
            with closing(self.store._connect()) as db:
                row = db.execute(
                    "SELECT package_json,package_digest,import_scope,registry_revision,"
                    "expires_at,state FROM ef_credit_pending_preview_v1 WHERE preview_id=?",
                    (preview_id,),
                ).fetchone()
            if row is None:
                prior = self.store.resolve_applied_request(preview_id, request_key)
                if prior is not None:
                    return prior
                raise ValueError("confirmed preview required")
            if row[5] == "applied":
                prior = self.store.resolve_applied_request(preview_id, request_key)
                if prior is not None:
                    return prior
                raise ValueError("idempotency request key mismatch")
            if row[5] != "confirmed":
                raise ValueError("explicit confirmation required")
            if datetime.fromisoformat(row[4]) <= self._clock():
                raise ValueError("confirmation expired")
            parsed, digest = _validate_package(
                json.loads(row[0], object_pairs_hook=_unique_pairs), row[2]
            )
            if digest != row[1]:
                raise ValueError("stored credit preview digest mismatch")
            expected = row[3]
            result = self.store.apply(
                parsed, digest, request_key, preview_id, expected, now=self._clock()
            )
            self._expire()
            return result

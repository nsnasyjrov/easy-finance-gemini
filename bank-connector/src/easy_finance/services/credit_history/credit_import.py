"""Read-only contract review and import preview for credit-history evidence."""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from .credistory import (
    AdapterIssue,
    DebtContractObservation,
    DebtHistoryObservation,
    DebtReport,
    SourceReference,
)
from .section_parsers import SectionAssessment

type EvidenceScalar = str | Decimal | date | bool


class EvidenceOrigin(StrEnum):
    AUTOMATIC = "automatic"
    MANUAL_CONFIRMED = "manual_confirmed"
    UNCONFIRMED = "unconfirmed"


class MappingState(StrEnum):
    UNREVIEWED = "unreviewed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class ImportDisposition(StrEnum):
    READY = "ready"
    BLOCKED = "blocked"
    CONFLICT = "conflict"
    ALREADY_IMPORTED = "already_imported"


@dataclass(frozen=True, slots=True)
class DocumentIdentity:
    sha256: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("document identity must be a SHA-256 digest")


@dataclass(frozen=True, slots=True)
class SourceRecordIdentity:
    document: DocumentIdentity
    section: str
    source_record_id: str
    page_number: int
    row_number: int
    duplicate_ordinal: int

    @property
    def identity(self) -> str:
        return _digest(
            self.document.sha256,
            self.section,
            self.source_record_id,
            str(self.page_number),
            str(self.row_number),
            str(self.duplicate_ordinal),
        )


@dataclass(frozen=True, slots=True)
class CanonicalEconomicEventIdentity:
    identity: str
    event_kind: str
    merge_policy: str
    evidence_refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RegistryContractRef:
    """Minimal caller-supplied Registry facts needed for preview validation."""

    contract_id: str
    currency: str
    revolving: bool
    creditor_id: str | None = None
    debt_type: str | None = None

    def __post_init__(self) -> None:
        if not self.contract_id.strip():
            raise ValueError("canonical contract identity is required")
        if (
            len(self.currency) != 3
            or not self.currency.isascii()
            or not self.currency.isalpha()
            or not self.currency.isupper()
        ):
            raise ValueError("explicit Registry currency is required")
        if type(self.revolving) is not bool:
            raise ValueError("explicit Registry product kind is required")
        if self.creditor_id is not None and not self.creditor_id.strip():
            raise ValueError("Registry creditor identity cannot be blank")
        if self.debt_type is not None:
            if self.debt_type not in {"installment", "revolving", "personal", "other"}:
                raise ValueError("unsupported Registry debt type")
            if (self.debt_type == "revolving") != self.revolving:
                raise ValueError("Registry debt type and revolving flag disagree")


@dataclass(frozen=True, slots=True)
class ContractMappingReview:
    """A proposed card-to-contract association and its explicit review state."""

    source_contract_ref: str
    canonical_contract_id: str | None
    state: MappingState
    evidence_ref: str | None = None
    reviewed_by: str | None = None
    reviewed_at: datetime | None = None
    source_external_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, MappingState):
            raise ValueError("mapping review state must be explicit")
        if not self.source_contract_ref.strip():
            raise ValueError("source contract reference is required")
        if self.canonical_contract_id is not None and not self.canonical_contract_id.strip():
            raise ValueError("canonical contract identity cannot be blank")
        if self.source_external_id is not None and not self.source_external_id.strip():
            raise ValueError("source external contract identity cannot be blank")
        if self.state is MappingState.CONFIRMED:
            if not self.canonical_contract_id:
                raise ValueError("confirmed mapping requires a canonical contract")
            if not self.evidence_ref or not self.evidence_ref.strip():
                raise ValueError("confirmed mapping requires review evidence")
            if not self.reviewed_by or not self.reviewed_by.strip():
                raise ValueError("confirmed mapping requires a reviewer")
            if self.reviewed_at is None or self.reviewed_at.utcoffset() is None:
                raise ValueError("confirmed mapping requires a timezone-aware review time")


_DECIMAL_FIELDS = {
    "balance_total",
    "principal",
    "interest",
    "other",
    "overdue",
    "credit_limit",
    "nominal_rate",
    "effective_cost",
}
_AMOUNT_FIELDS = {
    "balance_total",
    "principal",
    "interest",
    "other",
    "overdue",
    "credit_limit",
}
_RATE_FIELDS = {"nominal_rate", "effective_cost"}
_DATE_FIELDS = {"effective_date", "contract_start_date"}
_STRING_FIELDS = {"currency", "creditor", "source_status"}
_ALLOWED_FIELDS = _DECIMAL_FIELDS | _DATE_FIELDS | _STRING_FIELDS | {"closed"}


@dataclass(frozen=True, slots=True)
class ManualFieldAssertion:
    """A human-entered fact; unconfirmed assertions remain visible but unused."""

    source_contract_ref: str
    field: str
    value: EvidenceScalar
    source_ref: str
    effective_date: date
    confirmed: bool
    unit: str | None = None
    reviewed_by: str | None = None

    def __post_init__(self) -> None:
        if not self.source_contract_ref.strip() or not self.source_ref.strip():
            raise ValueError("source contract and evidence references are required")
        if not isinstance(self.effective_date, date) or isinstance(self.effective_date, datetime):
            raise ValueError("manual field requires an effective date")
        if self.field not in _ALLOWED_FIELDS:
            raise ValueError("unsupported manual field")
        if type(self.confirmed) is not bool:
            raise ValueError("manual confirmation must be explicit")
        if self.confirmed and (self.reviewed_by is None or not self.reviewed_by.strip()):
            raise ValueError("confirmed manual field requires a reviewer")
        if self.field in _DECIMAL_FIELDS:
            if not isinstance(self.value, Decimal) or not self.value.is_finite() or self.value < 0:
                raise ValueError("manual monetary/rate fields require a finite nonnegative Decimal")
            if self.field in _AMOUNT_FIELDS and (
                self.unit is None
                or len(self.unit) != 3
                or not self.unit.isascii()
                or not self.unit.isalpha()
                or not self.unit.isupper()
            ):
                raise ValueError("manual money requires an explicit ISO-style currency unit")
            if self.field in _RATE_FIELDS and self.unit not in {"fraction", "percent"}:
                raise ValueError("manual rate requires an explicit fraction or percent unit")
        elif self.field in _DATE_FIELDS:
            if not isinstance(self.value, date) or isinstance(self.value, datetime):
                raise ValueError("manual date field requires a date")
            if self.field == "effective_date" and self.value != self.effective_date:
                raise ValueError("manual effective date must match its actuality date")
            if self.field == "contract_start_date" and self.value > self.effective_date:
                raise ValueError("contract start date cannot follow its actuality date")
        elif self.field in _STRING_FIELDS:
            if not isinstance(self.value, str) or not self.value.strip():
                raise ValueError("manual text field requires a nonblank string")
            if self.field == "currency" and (
                len(self.value) != 3
                or not self.value.isascii()
                or not self.value.isalpha()
                or not self.value.isupper()
            ):
                raise ValueError("manual currency must be an explicit ISO-style code")
        elif self.field == "closed" and type(self.value) is not bool:
            raise ValueError("manual closed state requires an explicit boolean")
        elif self.field not in _DECIMAL_FIELDS and self.unit is not None:
            raise ValueError("unit is not applicable to this manual field")


@dataclass(frozen=True, slots=True)
class ExistingRegistryAlias:
    source: str
    external_id: str
    contract_id: str

    def __post_init__(self) -> None:
        if not self.source.strip() or not self.external_id.strip() or not self.contract_id.strip():
            raise ValueError("existing Registry alias identity is incomplete")


@dataclass(frozen=True, slots=True)
class ExistingImportRecord:
    idempotency_key: str
    contract_id: str
    record_kind: str
    effective_date: date
    fingerprint: str

    def __post_init__(self) -> None:
        if not all(
            (self.idempotency_key.strip(), self.contract_id.strip(), self.fingerprint.strip())
        ):
            raise ValueError("existing import identity and fingerprint are required")
        if self.record_kind not in {"snapshot", "payment", "schedule"}:
            raise ValueError("unsupported existing import record kind")
        if not isinstance(self.effective_date, date) or isinstance(self.effective_date, datetime):
            raise ValueError("existing import record requires an effective date")


@dataclass(frozen=True, slots=True)
class EvidenceValue:
    value: EvidenceScalar
    origin: EvidenceOrigin
    source_ref: str
    effective_date: date
    unit: str | None = None
    provenance: SourceReference | None = None
    reviewed_by: str | None = None


@dataclass(frozen=True, slots=True)
class FieldEvidence:
    name: str
    automatic: tuple[EvidenceValue, ...] = ()
    manual_confirmed: tuple[EvidenceValue, ...] = ()
    unconfirmed: tuple[EvidenceValue, ...] = ()
    selected: EvidenceValue | None = None


@dataclass(frozen=True, slots=True)
class ImportIssue:
    code: str
    field: str | None = None
    severity: str = "error"


@dataclass(frozen=True, slots=True)
class ConfirmedAliasDraft:
    source: str
    external_id: str
    contract_id: str
    evidence_ref: str


@dataclass(frozen=True, slots=True)
class DebtAllocationDraft:
    total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None


@dataclass(frozen=True, slots=True)
class DebtSnapshotDraft:
    """DebtSnapshot-shaped preview data; the integrator creates the domain object."""

    contract_id: str
    currency: str
    effective_date: date
    observed_date: date
    source_ref: str
    balance: DebtAllocationDraft
    overdue: Decimal | None
    credit_limit: Decimal | None
    closed: bool


@dataclass(frozen=True, slots=True)
class DebtPaymentDraft:
    """DebtPayment-shaped preview data; it is never a bank operation."""

    event_id: str
    contract_id: str
    currency: str
    paid_on: date
    allocation: DebtAllocationDraft


@dataclass(frozen=True, slots=True)
class DebtScheduleDraft:
    """Schedule evidence; it is not a confirmed Recurring Payment."""

    schedule_id: str
    contract_id: str
    currency: str
    due_on: date
    total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None


@dataclass(frozen=True, slots=True)
class SnapshotPreviewItem:
    source_contract_ref: str
    canonical_contract_id: str | None
    mapping_review: ContractMappingReview | None
    disposition: ImportDisposition
    completeness: float
    fields: tuple[FieldEvidence, ...]
    snapshot: DebtSnapshotDraft | None
    alias: ConfirmedAliasDraft | None
    alias_already_confirmed: bool
    idempotency_key: str | None
    fingerprint: str | None
    issues: tuple[ImportIssue, ...]
    document_identity: DocumentIdentity | None = None
    source_record_identities: tuple[SourceRecordIdentity, ...] = ()
    economic_event_identity: CanonicalEconomicEventIdentity | None = None

    @property
    def fields_by_name(self) -> dict[str, FieldEvidence]:
        return {field.name: field for field in self.fields}


@dataclass(frozen=True, slots=True)
class PaymentPreviewItem:
    source_contract_ref: str
    source_event_ref: str
    canonical_contract_id: str | None
    mapping_review: ContractMappingReview | None
    disposition: ImportDisposition
    provenance: SourceReference
    payment: DebtPaymentDraft | None
    idempotency_key: str | None
    fingerprint: str | None
    issues: tuple[ImportIssue, ...]
    document_identity: DocumentIdentity | None = None
    source_record_identity: SourceRecordIdentity | None = None
    economic_event_identity: CanonicalEconomicEventIdentity | None = None

    @property
    def bank_operation(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class SchedulePreviewItem:
    source_contract_ref: str
    source_schedule_ref: str
    canonical_contract_id: str | None
    mapping_review: ContractMappingReview | None
    disposition: ImportDisposition
    provenance: SourceReference
    schedule: DebtScheduleDraft | None
    idempotency_key: str | None
    fingerprint: str | None
    issues: tuple[ImportIssue, ...]

    @property
    def recurring_obligation_confirmed(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class ImportPreview:
    document_sha256: str
    snapshots: tuple[SnapshotPreviewItem, ...]
    payments: tuple[PaymentPreviewItem, ...]
    schedules: tuple[SchedulePreviewItem, ...]
    retained_history_count: int
    source_diagnostics: tuple[AdapterIssue, ...]
    section_assessments: tuple[SectionAssessment, ...]
    history_snapshots: tuple[HistoricalSnapshotPreviewItem, ...] = ()

    @property
    def applied(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class HistoricalSnapshotPreviewItem:
    source_contract_ref: str
    canonical_contract_id: str | None
    effective_date: date
    disposition: ImportDisposition
    completeness: float
    snapshot: DebtSnapshotDraft | None
    document_identity: DocumentIdentity
    source_record_identity: SourceRecordIdentity
    economic_event_identity: CanonicalEconomicEventIdentity | None
    issues: tuple[ImportIssue, ...]


def _token(value: EvidenceScalar) -> str:
    if isinstance(value, Decimal):
        return f"decimal:{format(value.normalize(), 'f')}"
    if isinstance(value, date):
        return f"date:{value.isoformat()}"
    if type(value) is bool:
        return f"bool:{str(value).lower()}"
    return f"str:{value}"


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _observation_values(
    observation: DebtContractObservation | DebtHistoryObservation,
) -> tuple[tuple[str, EvidenceScalar | None], ...]:
    values: list[tuple[str, EvidenceScalar | None]] = [
        ("currency", observation.currency),
        ("effective_date", observation.effective_date),
        ("balance_total", observation.balance_total),
        ("principal", observation.principal),
        ("interest", observation.interest),
        ("other", observation.other),
        ("overdue", observation.overdue),
    ]
    if isinstance(observation, DebtContractObservation):
        values.extend(
            (
                ("credit_limit", observation.credit_limit),
                ("nominal_rate", observation.nominal_rate),
                ("effective_cost", observation.effective_cost),
                ("closed", observation.closed),
                ("contract_start_date", observation.contract_start_date),
                ("creditor", observation.creditor),
                ("source_status", observation.source_status),
            )
        )
    return tuple(values)


def _automatic_fields(report: DebtReport, source_ref: str) -> dict[str, list[EvidenceValue]]:
    candidates: dict[str, list[EvidenceValue]] = defaultdict(list)
    observations: tuple[DebtContractObservation | DebtHistoryObservation, ...] = (
        *(item for item in report.contracts if item.source_contract_ref == source_ref),
        *(item for item in report.history if item.source_contract_ref == source_ref),
    )
    for observation in observations:
        for field_name, value in _observation_values(observation):
            if value is None:
                continue
            unit = (
                observation.currency
                if field_name in _AMOUNT_FIELDS
                else "fraction"
                if field_name in _RATE_FIELDS
                else None
            )
            candidates[field_name].append(
                EvidenceValue(
                    value,
                    EvidenceOrigin.AUTOMATIC,
                    observation.provenance.source_record_id,
                    observation.effective_date,
                    unit,
                    observation.provenance,
                )
            )
    return candidates


def _field_layers(
    automatic: dict[str, list[EvidenceValue]],
    assertions: tuple[ManualFieldAssertion, ...],
    *,
    observed_date: date,
) -> tuple[tuple[FieldEvidence, ...], tuple[ImportIssue, ...]]:
    manual_values: dict[str, list[EvidenceValue]] = defaultdict(list)
    unconfirmed_values: dict[str, list[EvidenceValue]] = defaultdict(list)
    issues: list[ImportIssue] = []
    for assertion in assertions:
        value = EvidenceValue(
            assertion.value,
            EvidenceOrigin.MANUAL_CONFIRMED if assertion.confirmed else EvidenceOrigin.UNCONFIRMED,
            assertion.source_ref,
            assertion.effective_date,
            assertion.unit,
            None,
            assertion.reviewed_by,
        )
        target = manual_values if assertion.confirmed else unconfirmed_values
        target[assertion.field].append(value)
        if assertion.confirmed and assertion.effective_date > observed_date:
            issues.append(ImportIssue("manual_field_after_report_date", assertion.field))

    output: list[FieldEvidence] = []
    for name in sorted(set(automatic) | set(manual_values) | set(unconfirmed_values)):
        automatic_rows = tuple(automatic.get(name, ()))
        manual_rows = tuple(manual_values.get(name, ()))
        unconfirmed_rows = tuple(unconfirmed_values.get(name, ()))
        eligible = tuple(
            value
            for value in (*automatic_rows, *manual_rows)
            if value.effective_date <= observed_date
        )
        selected: EvidenceValue | None = None
        if eligible:
            latest = max(value.effective_date for value in eligible)
            at_latest = tuple(value for value in eligible if value.effective_date == latest)
            if len({(_token(value.value), value.unit) for value in at_latest}) > 1:
                issues.append(ImportIssue("field_evidence_conflict", name))
            else:
                selected = next(
                    (
                        value
                        for value in reversed(at_latest)
                        if value.origin is EvidenceOrigin.MANUAL_CONFIRMED
                    ),
                    at_latest[0],
                )
        output.append(FieldEvidence(name, automatic_rows, manual_rows, unconfirmed_rows, selected))
    return tuple(output), tuple(issues)


def _selected(fields: tuple[FieldEvidence, ...], name: str) -> EvidenceValue | None:
    return next((field.selected for field in fields if field.name == name), None)


def _selected_current(
    fields: tuple[FieldEvidence, ...], name: str, effective_date: date | None
) -> EvidenceValue | None:
    value = _selected(fields, name)
    if value is None or effective_date is None or value.effective_date != effective_date:
        return None
    return value


def _record_result(
    key: str | None,
    fingerprint: str,
    contract_id: str,
    record_kind: str,
    effective_date: date,
    existing: tuple[ExistingImportRecord, ...],
) -> tuple[ImportDisposition | None, tuple[ImportIssue, ...]]:
    if key is None:
        return None, ()
    matches = tuple(record for record in existing if record.idempotency_key == key)
    if len(matches) > 1:
        return ImportDisposition.CONFLICT, (ImportIssue("duplicate_existing_idempotency_key"),)
    if matches:
        if matches[0].fingerprint == fingerprint:
            return ImportDisposition.ALREADY_IMPORTED, ()
        return ImportDisposition.CONFLICT, (ImportIssue("idempotency_payload_mismatch"),)
    for record in existing:
        if (
            record_kind == "payment"
            and record.contract_id == contract_id
            and record.record_kind == record_kind
            and record.effective_date == effective_date
            and record.fingerprint == fingerprint
        ):
            return ImportDisposition.CONFLICT, (
                ImportIssue("possible_cross_document_payment_duplicate_review_required"),
            )
        if (
            record_kind == "snapshot"
            and record.contract_id == contract_id
            and record.record_kind == record_kind
            and record.effective_date == effective_date
        ):
            if record.fingerprint == fingerprint:
                return ImportDisposition.ALREADY_IMPORTED, (
                    ImportIssue("same_canonical_snapshot_in_prior_document", severity="info"),
                )
            return ImportDisposition.CONFLICT, (ImportIssue("existing_observation_conflict"),)
    return None, ()


def _source_refs(
    report: DebtReport,
    assertions: tuple[ManualFieldAssertion, ...],
) -> set[str]:
    refs = {item.source_contract_ref for item in report.contracts}
    refs.update(item.source_contract_ref for item in report.history)
    refs.update(item.source_contract_ref for item in assertions)
    if report.native_extraction is not None:
        refs.update(anchor.source_contract_ref for anchor in report.native_extraction.anchors)
    return refs


def _historical_snapshot_previews(
    report: DebtReport,
    reviews_by_ref: dict[str, list[ContractMappingReview]],
    contracts_by_id: dict[str, RegistryContractRef],
    assertions_by_ref: dict[str, list[ManualFieldAssertion]],
    existing: tuple[ExistingImportRecord, ...],
) -> tuple[HistoricalSnapshotPreviewItem, ...]:
    document = DocumentIdentity(report.document_sha256)
    candidates: list[HistoricalSnapshotPreviewItem] = []
    fingerprints: dict[tuple[str, date], set[str]] = defaultdict(set)
    for row in report.history:
        issues: list[ImportIssue] = []
        reviews = reviews_by_ref.get(row.source_contract_ref, [])
        review = reviews[0] if len(reviews) == 1 else None
        if len(reviews) > 1:
            issues.append(ImportIssue("multiple_mapping_decisions"))
        elif review is None or review.state is not MappingState.CONFIRMED:
            issues.append(ImportIssue("mapping_not_confirmed"))
        target = (
            contracts_by_id.get(review.canonical_contract_id or "")
            if review is not None and review.state is MappingState.CONFIRMED
            else None
        )
        if review is not None and review.state is MappingState.CONFIRMED and target is None:
            issues.append(ImportIssue("mapping_target_not_in_registry"))
        if row.effective_date > report.observed_date:
            issues.append(ImportIssue("snapshot_effective_date_after_report", "effective_date"))
        if target is not None and target.currency != row.currency:
            issues.append(ImportIssue("registry_currency_mismatch", "currency"))

        assertions = [
            item
            for item in assertions_by_ref.get(row.source_contract_ref, [])
            if item.confirmed and item.effective_date == row.effective_date
        ]
        manual_closed = [item for item in assertions if item.field == "closed"]
        contract_rows = [
            item
            for item in report.contracts
            if item.source_contract_ref == row.source_contract_ref
            and item.effective_date == row.effective_date
        ]
        closed_values: set[bool] = {
            item.value for item in manual_closed if type(item.value) is bool
        }
        closed_values.update(item.closed for item in contract_rows if item.closed is not None)
        if len(closed_values) > 1:
            issues.append(ImportIssue("field_evidence_conflict", "closed"))
        closed = next(iter(closed_values)) if len(closed_values) == 1 else None
        if closed is None:
            issues.append(ImportIssue("required_field_missing", "closed"))

        balance = DebtAllocationDraft(row.balance_total, row.principal, row.interest, row.other)
        overdue = row.overdue
        limit_values: list[Decimal] = [
            item.value
            for item in assertions
            if item.field == "credit_limit" and isinstance(item.value, Decimal)
        ]
        same_date_limits = [
            item.credit_limit for item in contract_rows if item.credit_limit is not None
        ]
        limit_values.extend(same_date_limits)
        if len(set(limit_values)) > 1:
            issues.append(ImportIssue("field_evidence_conflict", "credit_limit"))
        limit = limit_values[0] if limit_values else None
        if target is not None:
            fingerprints[(target.contract_id, row.effective_date)].add(
                _digest(
                    "history-source-state-v1",
                    target.contract_id,
                    row.currency,
                    row.effective_date.isoformat(),
                    *(
                        _token(value) if value is not None else "unknown"
                        for value in (
                            row.balance_total,
                            row.principal,
                            row.interest,
                            row.other,
                            overdue,
                            limit,
                            closed,
                        )
                    ),
                )
            )
        if limit is not None and target is not None and not target.revolving:
            issues.append(ImportIssue("credit_limit_for_non_revolving_contract", "credit_limit"))

        completeness = (int(target is not None) + int(closed is not None) + 3) / 5
        snapshot: DebtSnapshotDraft | None = None
        event: CanonicalEconomicEventIdentity | None = None
        disposition = ImportDisposition.BLOCKED
        if (
            target is not None
            and closed is not None
            and not any(issue.severity == "error" for issue in issues)
        ):
            snapshot = DebtSnapshotDraft(
                target.contract_id,
                row.currency,
                row.effective_date,
                report.observed_date,
                _digest(
                    "credistory-history-source-v1",
                    report.document_sha256,
                    row.provenance.source_record_id,
                    row.source_contract_ref,
                ),
                balance,
                overdue,
                limit,
                bool(closed),
            )
            issues.extend(_debt_engine_diagnostics(snapshot))
            fingerprint = _snapshot_fingerprint(snapshot)
            event_key = _digest(
                "debt-snapshot-event-v1",
                target.contract_id,
                row.effective_date.isoformat(),
                fingerprint,
            )
            disposition = ImportDisposition.BLOCKED
            prior, prior_issues = _record_result(
                _digest(
                    "credistory-import-v2",
                    target.contract_id,
                    "snapshot",
                    row.effective_date.isoformat(),
                    fingerprint,
                ),
                fingerprint,
                target.contract_id,
                "snapshot",
                row.effective_date,
                existing,
            )
            issues.extend(prior_issues)
            if prior is not None:
                disposition = prior
            event = CanonicalEconomicEventIdentity(
                event_key,
                "debt_snapshot",
                "exact_state_only",
                (row.provenance.source_record_id,),
            )
        source_id = SourceRecordIdentity(
            document,
            "debt_history",
            row.provenance.source_record_id,
            row.provenance.page_number,
            row.provenance.row_number,
            row.provenance.duplicate_ordinal,
        )
        candidates.append(
            HistoricalSnapshotPreviewItem(
                row.source_contract_ref,
                target.contract_id if target else None,
                row.effective_date,
                disposition,
                completeness,
                snapshot,
                document,
                source_id,
                event,
                tuple(issues),
            )
        )

    grouped: dict[tuple[str, date], list[int]] = defaultdict(list)
    for index, item in enumerate(candidates):
        if item.canonical_contract_id is not None:
            grouped[(item.canonical_contract_id, item.effective_date)].append(index)
    for key, indexes in grouped.items():
        event_fingerprints = fingerprints.get(key, set())
        if len(event_fingerprints) > 1:
            for index in indexes:
                item = candidates[index]
                candidates[index] = replace(
                    item,
                    disposition=ImportDisposition.CONFLICT,
                    snapshot=None,
                    issues=(*item.issues, ImportIssue("canonical_snapshot_group_conflict")),
                )
        elif len(indexes) > 1:
            # Keep each source row/evidence visible; only a deterministic member is importable.
            ordered = sorted(indexes, key=lambda i: candidates[i].source_record_identity.identity)
            ready_indexes = [i for i in ordered if candidates[i].snapshot is not None]
            for index in ready_indexes[1:]:
                item = candidates[index]
                candidates[index] = replace(
                    item,
                    disposition=ImportDisposition.ALREADY_IMPORTED,
                    issues=(
                        *item.issues,
                        ImportIssue("same_snapshot_duplicate_in_report", severity="info"),
                    ),
                )
            if ready_indexes:
                first = candidates[ready_indexes[0]]
                if first.disposition is ImportDisposition.BLOCKED:
                    candidates[ready_indexes[0]] = replace(
                        first, disposition=ImportDisposition.READY
                    )
        else:
            item = candidates[indexes[0]]
            if item.snapshot is not None and item.disposition is ImportDisposition.BLOCKED:
                candidates[indexes[0]] = replace(item, disposition=ImportDisposition.READY)
    return tuple(candidates)


def build_import_preview(
    report: DebtReport,
    mapping_reviews: tuple[ContractMappingReview, ...],
    registry_contracts: tuple[RegistryContractRef, ...],
    *,
    manual_assertions: tuple[ManualFieldAssertion, ...] = (),
    existing: tuple[ExistingImportRecord, ...] = (),
    existing_aliases: tuple[ExistingRegistryAlias, ...] = (),
) -> ImportPreview:
    """Build immutable drafts only; this function has no persistence side effects."""
    if not re.fullmatch(r"[0-9a-f]{64}", report.document_sha256):
        raise ValueError("report document SHA-256 is required")
    contracts_by_id = {contract.contract_id: contract for contract in registry_contracts}
    if len(contracts_by_id) != len(registry_contracts):
        raise ValueError("duplicate Registry contract identity")
    reviews_by_ref: dict[str, list[ContractMappingReview]] = defaultdict(list)
    for mapping_decision in mapping_reviews:
        reviews_by_ref[mapping_decision.source_contract_ref].append(mapping_decision)
    assertions_by_ref: dict[str, list[ManualFieldAssertion]] = defaultdict(list)
    for assertion in manual_assertions:
        assertions_by_ref[assertion.source_contract_ref].append(assertion)

    confirmed_targets: Counter[str] = Counter()
    target_sources: dict[str, set[str]] = defaultdict(set)
    for reviews in reviews_by_ref.values():
        if len(reviews) == 1 and reviews[0].state is MappingState.CONFIRMED:
            if reviews[0].canonical_contract_id in contracts_by_id:
                confirmed_targets[reviews[0].canonical_contract_id] += 1
                target_sources[reviews[0].canonical_contract_id].add(reviews[0].source_contract_ref)
    multiply_mapped_sources = {
        source_ref
        for source_refs in target_sources.values()
        if len(source_refs) > 1
        for source_ref in source_refs
    }

    snapshots: list[SnapshotPreviewItem] = []
    for source_ref in sorted(_source_refs(report, manual_assertions)):
        issues: list[ImportIssue] = []
        reviews = reviews_by_ref.get(source_ref, [])
        review: ContractMappingReview | None = reviews[0] if len(reviews) == 1 else None
        if len(reviews) > 1:
            issues.append(ImportIssue("multiple_mapping_decisions"))
        elif review is None:
            issues.append(ImportIssue("mapping_not_confirmed"))
        elif review.state is MappingState.REJECTED:
            issues.append(ImportIssue("mapping_rejected"))
        elif review.state is not MappingState.CONFIRMED:
            issues.append(ImportIssue("mapping_not_confirmed"))
        target = (
            contracts_by_id.get(review.canonical_contract_id or "")
            if review is not None and review.state is MappingState.CONFIRMED
            else None
        )
        if review is not None and review.state is MappingState.CONFIRMED and target is None:
            issues.append(ImportIssue("mapping_target_not_in_registry"))
        if target is not None and confirmed_targets[target.contract_id] > 1:
            issues.append(ImportIssue("multiple_sources_mapped_to_contract"))

        alias_exists = False
        if target is not None:
            alias_external_id = (
                review.source_external_id if review and review.source_external_id else source_ref
            )
            matches = [
                alias
                for alias in existing_aliases
                if alias.source == "credistory" and alias.external_id == alias_external_id
            ]
            if any(alias.contract_id != target.contract_id for alias in matches):
                issues.append(ImportIssue("registry_alias_conflict"))
            else:
                alias_exists = bool(matches)

        automatic = _automatic_fields(report, source_ref)
        assertions = tuple(assertions_by_ref.get(source_ref, ()))
        fields, field_issues = _field_layers(
            automatic, assertions, observed_date=report.observed_date
        )
        issues.extend(field_issues)
        required = ("balance_total", "currency", "effective_date", "closed")
        selected_effective_date = _selected(fields, "effective_date")
        snapshot_date = (
            selected_effective_date.value
            if selected_effective_date is not None
            and isinstance(selected_effective_date.value, date)
            else None
        )
        complete_fields = sum(
            _selected_current(fields, name, snapshot_date) is not None for name in required
        )
        completeness = (int(target is not None) + complete_fields) / (len(required) + 1)

        values = {name: _selected_current(fields, name, snapshot_date) for name in required}
        for name, value in values.items():
            if value is None:
                issue_code = (
                    "snapshot_field_not_current"
                    if _selected(fields, name) is not None
                    else "required_field_missing"
                )
                issues.append(ImportIssue(issue_code, name))

        for field_name in _AMOUNT_FIELDS | _RATE_FIELDS:
            selected_value = _selected(fields, field_name)
            if (
                selected_value is not None
                and snapshot_date is not None
                and selected_value.effective_date != snapshot_date
            ):
                issues.append(ImportIssue("field_not_current_for_snapshot", field_name, "warning"))
        currency_value = values["currency"]
        effective_value = values["effective_date"]
        balance_value = values["balance_total"]
        closed_value = values["closed"]
        if (
            currency_value is not None
            and target is not None
            and currency_value.value != target.currency
        ):
            issues.append(ImportIssue("registry_currency_mismatch", "currency"))
        if currency_value is not None:
            for field_name in _AMOUNT_FIELDS:
                field_value = _selected_current(fields, field_name, snapshot_date)
                if field_value is not None and field_value.unit != currency_value.value:
                    issues.append(ImportIssue("field_currency_mismatch", field_name))
        if (
            effective_value is not None
            and isinstance(effective_value.value, date)
            and effective_value.value > report.observed_date
        ):
            issues.append(ImportIssue("snapshot_effective_date_after_report", "effective_date"))

        selected_credit_limit = _selected_current(fields, "credit_limit", snapshot_date)
        if selected_credit_limit is not None and target is not None and not target.revolving:
            issues.append(ImportIssue("credit_limit_for_non_revolving_contract", "credit_limit"))

        issue_codes = {issue.code for issue in issues}
        conflict_codes = {
            "field_evidence_conflict",
            "multiple_mapping_decisions",
            "multiple_sources_mapped_to_contract",
            "registry_alias_conflict",
            "registry_currency_mismatch",
            "field_currency_mismatch",
            "credit_limit_for_non_revolving_contract",
            "idempotency_payload_mismatch",
            "existing_observation_conflict",
        }
        has_conflict = bool(issue_codes & conflict_codes)
        has_blocker = any(issue.severity == "error" for issue in issues)
        valid_values = (
            target is not None
            and balance_value is not None
            and isinstance(balance_value.value, Decimal)
            and currency_value is not None
            and isinstance(currency_value.value, str)
            and effective_value is not None
            and isinstance(effective_value.value, date)
            and snapshot_date == effective_value.value
            and closed_value is not None
            and type(closed_value.value) is bool
        )
        snapshot: DebtSnapshotDraft | None = None
        alias: ConfirmedAliasDraft | None = None
        key: str | None = None
        fingerprint: str | None = None
        disposition = ImportDisposition.CONFLICT if has_conflict else ImportDisposition.BLOCKED
        if target is not None and review is not None and review.state is MappingState.CONFIRMED:
            if not alias_exists:
                alias = ConfirmedAliasDraft(
                    "credistory",
                    review.source_external_id or source_ref,
                    target.contract_id,
                    review.evidence_ref or "",
                )
            key = _digest(
                "credistory-import-v1",
                report.document_sha256,
                "snapshot",
                source_ref,
                target.contract_id,
            )
        if valid_values:
            assert target is not None
            assert balance_value is not None and isinstance(balance_value.value, Decimal)
            assert currency_value is not None and isinstance(currency_value.value, str)
            assert effective_value is not None and isinstance(effective_value.value, date)
            assert closed_value is not None and type(closed_value.value) is bool
            snapshot = DebtSnapshotDraft(
                target.contract_id,
                currency_value.value,
                effective_value.value,
                report.observed_date,
                _digest(
                    "credistory-source-v1",
                    report.document_sha256,
                    source_ref,
                    *(field.selected.source_ref for field in fields if field.selected is not None),
                ),
                DebtAllocationDraft(
                    balance_value.value,
                    _decimal_field(fields, "principal", snapshot_date),
                    _decimal_field(fields, "interest", snapshot_date),
                    _decimal_field(fields, "other", snapshot_date),
                ),
                _decimal_field(fields, "overdue", snapshot_date),
                _decimal_field(fields, "credit_limit", snapshot_date),
                closed_value.value,
            )
            issues.extend(_debt_engine_diagnostics(snapshot))
            if any(issue.severity == "error" for issue in issues):
                has_blocker = True
            fingerprint = _snapshot_fingerprint(snapshot)
            prior_disposition, existing_issues = _record_result(
                key,
                fingerprint,
                snapshot.contract_id,
                "snapshot",
                snapshot.effective_date,
                existing,
            )
            issues.extend(existing_issues)
            if prior_disposition is ImportDisposition.CONFLICT:
                disposition = ImportDisposition.CONFLICT
                has_conflict = True
            elif has_conflict:
                disposition = ImportDisposition.CONFLICT
            elif has_blocker:
                disposition = ImportDisposition.BLOCKED
            elif prior_disposition is not None:
                disposition = prior_disposition
            elif not has_blocker:
                disposition = ImportDisposition.READY
        snapshots.append(
            SnapshotPreviewItem(
                source_ref,
                target.contract_id if target is not None else None,
                review,
                disposition,
                completeness,
                fields,
                snapshot if not has_conflict else None,
                alias,
                alias_exists,
                key,
                fingerprint,
                tuple(issues),
                DocumentIdentity(report.document_sha256),
                tuple(
                    SourceRecordIdentity(
                        DocumentIdentity(report.document_sha256),
                        "contract_snapshot",
                        value.provenance.source_record_id,
                        value.provenance.page_number,
                        value.provenance.row_number,
                        value.provenance.duplicate_ordinal,
                    )
                    for field in fields
                    for value in (*field.automatic, *field.manual_confirmed)
                    if value.provenance is not None
                ),
                CanonicalEconomicEventIdentity(
                    _digest(
                        "debt-snapshot-event-v1",
                        snapshot.contract_id,
                        snapshot.effective_date.isoformat(),
                        fingerprint or "",
                    ),
                    "debt_snapshot",
                    "exact_state_only",
                    (snapshot.source_ref,),
                )
                if snapshot is not None
                else None,
            )
        )

    payments = _payment_previews(
        report,
        reviews_by_ref,
        contracts_by_id,
        existing,
        existing_aliases,
        multiply_mapped_sources,
    )
    schedules = _schedule_previews(
        report,
        reviews_by_ref,
        contracts_by_id,
        existing,
        existing_aliases,
        multiply_mapped_sources,
    )
    history_snapshots = _historical_snapshot_previews(
        report, reviews_by_ref, contracts_by_id, assertions_by_ref, existing
    )
    return ImportPreview(
        report.document_sha256,
        tuple(snapshots),
        payments,
        schedules,
        len(report.history),
        report.issues,
        report.section_assessments,
        history_snapshots,
    )


def _decimal_field(
    fields: tuple[FieldEvidence, ...], name: str, effective_date: date | None
) -> Decimal | None:
    selected = _selected_current(fields, name, effective_date)
    return selected.value if selected is not None and isinstance(selected.value, Decimal) else None


def _snapshot_fingerprint(snapshot: DebtSnapshotDraft) -> str:
    return _digest(
        snapshot.contract_id,
        snapshot.currency,
        snapshot.effective_date.isoformat(),
        _token(snapshot.balance.total),
        *(
            _token(value) if value is not None else "unknown"
            for value in (
                snapshot.balance.principal,
                snapshot.balance.interest,
                snapshot.balance.other,
                snapshot.overdue,
                snapshot.credit_limit,
            )
        ),
        _token(snapshot.closed),
    )


def snapshot_fingerprint(snapshot: DebtSnapshotDraft) -> str:
    """Return the canonical economic-state fingerprint for a debt snapshot draft."""
    return _snapshot_fingerprint(snapshot)


def _debt_engine_diagnostics(snapshot: DebtSnapshotDraft) -> tuple[ImportIssue, ...]:
    issues: list[ImportIssue] = []
    values = (
        snapshot.balance.total,
        snapshot.balance.principal,
        snapshot.balance.interest,
        snapshot.balance.other,
        snapshot.overdue,
        snapshot.credit_limit,
    )
    if any(value is not None and (not value.is_finite() or value < 0) for value in values):
        issues.append(ImportIssue("debt_engine_invalid_money"))
    components = (
        snapshot.balance.principal,
        snapshot.balance.interest,
        snapshot.balance.other,
    )
    known = tuple(value for value in components if isinstance(value, Decimal))
    if len(known) != 3:
        issues.append(ImportIssue("debt_engine_allocation_incomplete", severity="warning"))
    elif sum(known, Decimal(0)) != snapshot.balance.total:
        issues.append(ImportIssue("debt_engine_allocation_unreconciled", severity="warning"))
    if snapshot.overdue is None:
        issues.append(ImportIssue("debt_engine_overdue_unknown", severity="warning"))
    elif snapshot.overdue > snapshot.balance.total:
        issues.append(ImportIssue("debt_engine_overdue_exceeds_balance", severity="warning"))
    if snapshot.closed and snapshot.balance.total != 0:
        issues.append(ImportIssue("debt_engine_closed_nonzero_balance", severity="warning"))
    return tuple(issues)


def _payment_fingerprint(payment: DebtPaymentDraft) -> str:
    return _digest(
        payment.contract_id,
        payment.currency,
        payment.paid_on.isoformat(),
        _token(payment.allocation.total),
        *(
            _token(value) if value is not None else "unknown"
            for value in (
                payment.allocation.principal,
                payment.allocation.interest,
                payment.allocation.other,
            )
        ),
    )


def payment_fingerprint(payment: DebtPaymentDraft) -> str:
    """Return the canonical event fingerprint for debt-payment evidence."""
    return _payment_fingerprint(payment)


def _has_alias_conflict(
    alias_external_id: str,
    contract_id: str,
    existing_aliases: tuple[ExistingRegistryAlias, ...],
) -> bool:
    return any(
        alias.source == "credistory"
        and alias.external_id == alias_external_id
        and alias.contract_id != contract_id
        for alias in existing_aliases
    )


def _schedule_fingerprint(schedule: DebtScheduleDraft) -> str:
    return _digest(
        schedule.contract_id,
        schedule.currency,
        schedule.due_on.isoformat(),
        _token(schedule.total),
        *(
            _token(value) if value is not None else "unknown"
            for value in (
                schedule.principal,
                schedule.interest,
                schedule.other,
            )
        ),
    )


def schedule_fingerprint(schedule: DebtScheduleDraft) -> str:
    """Return the canonical fingerprint for schedule evidence."""
    return _schedule_fingerprint(schedule)


def _payment_previews(
    report: DebtReport,
    reviews_by_ref: dict[str, list[ContractMappingReview]],
    contracts_by_id: dict[str, RegistryContractRef],
    existing: tuple[ExistingImportRecord, ...],
    existing_aliases: tuple[ExistingRegistryAlias, ...],
    multiply_mapped_sources: set[str],
) -> tuple[PaymentPreviewItem, ...]:
    output: list[PaymentPreviewItem] = []
    source_identity_counts = Counter(
        (row.source_contract_ref, row.source_event_ref) for row in report.payments
    )
    for observation in report.payments:
        issues: list[ImportIssue] = []
        if (
            source_identity_counts[(observation.source_contract_ref, observation.source_event_ref)]
            > 1
        ):
            issues.append(ImportIssue("duplicate_source_payment_identity"))
        reviews = reviews_by_ref.get(observation.source_contract_ref, [])
        review: ContractMappingReview | None = reviews[0] if len(reviews) == 1 else None
        if len(reviews) > 1:
            issues.append(ImportIssue("multiple_mapping_decisions"))
        elif review is not None and review.state is MappingState.REJECTED:
            issues.append(ImportIssue("mapping_rejected"))
        elif review is None or review.state is not MappingState.CONFIRMED:
            issues.append(ImportIssue("mapping_not_confirmed"))
        target = (
            contracts_by_id.get(review.canonical_contract_id or "")
            if review is not None and review.state is MappingState.CONFIRMED
            else None
        )
        if review is not None and review.state is MappingState.CONFIRMED and target is None:
            issues.append(ImportIssue("mapping_target_not_in_registry"))
        if target is not None and target.currency != observation.currency:
            issues.append(ImportIssue("registry_currency_mismatch", "currency"))
        if target is not None:
            if observation.source_contract_ref in multiply_mapped_sources:
                issues.append(ImportIssue("multiple_sources_mapped_to_contract"))
            if _has_alias_conflict(
                (review.source_external_id if review is not None else None)
                or observation.source_contract_ref,
                target.contract_id,
                existing_aliases,
            ):
                issues.append(ImportIssue("registry_alias_conflict"))
        if observation.paid_on > report.observed_date:
            issues.append(ImportIssue("payment_after_report_date", "paid_on"))

        payment: DebtPaymentDraft | None = None
        key: str | None = None
        fingerprint: str | None = None
        disposition = ImportDisposition.BLOCKED
        if target is not None and not issues:
            event_id = _digest(
                "credistory-payment-v1",
                report.document_sha256,
                observation.source_event_ref,
            )
            payment = DebtPaymentDraft(
                event_id,
                target.contract_id,
                observation.currency,
                observation.paid_on,
                DebtAllocationDraft(
                    observation.total,
                    observation.principal,
                    observation.interest,
                    observation.other,
                ),
            )
            key = _digest(
                "credistory-import-v1",
                report.document_sha256,
                "payment",
                observation.source_event_ref,
                target.contract_id,
            )
            fingerprint = _payment_fingerprint(payment)
            prior_disposition, existing_issues = _record_result(
                key,
                fingerprint,
                payment.contract_id,
                "payment",
                payment.paid_on,
                existing,
            )
            issues.extend(existing_issues)
            payment_conflicts = {
                "multiple_mapping_decisions",
                "multiple_sources_mapped_to_contract",
                "registry_currency_mismatch",
                "registry_alias_conflict",
                "payment_after_report_date",
                "duplicate_source_payment_identity",
                "idempotency_payload_mismatch",
                "existing_observation_conflict",
                "possible_cross_document_payment_duplicate_review_required",
            }
            if any(issue.code in payment_conflicts for issue in issues):
                disposition = ImportDisposition.CONFLICT
            elif prior_disposition is not None:
                disposition = prior_disposition
            elif issues:
                disposition = ImportDisposition.CONFLICT
            else:
                disposition = ImportDisposition.READY
        elif any(
            issue.code
            in {
                "multiple_mapping_decisions",
                "multiple_sources_mapped_to_contract",
                "registry_currency_mismatch",
                "registry_alias_conflict",
                "payment_after_report_date",
                "duplicate_source_payment_identity",
            }
            for issue in issues
        ):
            disposition = ImportDisposition.CONFLICT
        output.append(
            PaymentPreviewItem(
                observation.source_contract_ref,
                observation.source_event_ref,
                target.contract_id if target is not None else None,
                review,
                disposition,
                observation.provenance,
                payment if disposition is not ImportDisposition.CONFLICT else None,
                key,
                fingerprint,
                tuple(issues),
                DocumentIdentity(report.document_sha256),
                SourceRecordIdentity(
                    DocumentIdentity(report.document_sha256),
                    "payment",
                    observation.provenance.source_record_id,
                    observation.provenance.page_number,
                    observation.provenance.row_number,
                    observation.provenance.duplicate_ordinal,
                ),
                CanonicalEconomicEventIdentity(
                    _digest(
                        "payment-candidate-v1",
                        target.contract_id if target else "",
                        observation.paid_on.isoformat(),
                        fingerprint or "",
                    ),
                    "debt_payment",
                    "review_required",
                    (observation.source_event_ref,),
                ),
            )
        )
    return tuple(output)


def _schedule_previews(
    report: DebtReport,
    reviews_by_ref: dict[str, list[ContractMappingReview]],
    contracts_by_id: dict[str, RegistryContractRef],
    existing: tuple[ExistingImportRecord, ...],
    existing_aliases: tuple[ExistingRegistryAlias, ...],
    multiply_mapped_sources: set[str],
) -> tuple[SchedulePreviewItem, ...]:
    output: list[SchedulePreviewItem] = []
    seen_keys: set[str] = set()
    for observation in report.schedules:
        issues: list[ImportIssue] = []
        reviews = reviews_by_ref.get(observation.source_contract_ref, [])
        review: ContractMappingReview | None = reviews[0] if len(reviews) == 1 else None
        if len(reviews) > 1:
            issues.append(ImportIssue("multiple_mapping_decisions"))
        elif review is not None and review.state is MappingState.REJECTED:
            issues.append(ImportIssue("mapping_rejected"))
        elif review is None or review.state is not MappingState.CONFIRMED:
            issues.append(ImportIssue("mapping_not_confirmed"))
        target = (
            contracts_by_id.get(review.canonical_contract_id or "")
            if review is not None and review.state is MappingState.CONFIRMED
            else None
        )
        if review is not None and review.state is MappingState.CONFIRMED and target is None:
            issues.append(ImportIssue("mapping_target_not_in_registry"))
        if target is not None and target.currency != observation.currency:
            issues.append(ImportIssue("registry_currency_mismatch", "currency"))
        if target is not None:
            if observation.source_contract_ref in multiply_mapped_sources:
                issues.append(ImportIssue("multiple_sources_mapped_to_contract"))
            if _has_alias_conflict(
                (review.source_external_id if review is not None else None)
                or observation.source_contract_ref,
                target.contract_id,
                existing_aliases,
            ):
                issues.append(ImportIssue("registry_alias_conflict"))

        schedule: DebtScheduleDraft | None = None
        key: str | None = None
        fingerprint: str | None = None
        disposition = ImportDisposition.BLOCKED
        if target is not None and not issues:
            schedule_id = _digest(
                "credistory-schedule-v1",
                report.document_sha256,
                observation.source_schedule_ref,
            )
            schedule = DebtScheduleDraft(
                schedule_id,
                target.contract_id,
                observation.currency,
                observation.due_on,
                observation.total,
                observation.principal,
                observation.interest,
                observation.other,
            )
            key = _digest(
                "credistory-import-v1",
                report.document_sha256,
                "schedule",
                observation.source_schedule_ref,
                target.contract_id,
            )
            fingerprint = _schedule_fingerprint(schedule)
            if key in seen_keys:
                issues.append(ImportIssue("duplicate_source_schedule_identity"))
            seen_keys.add(key)
            prior_disposition, existing_issues = _record_result(
                key,
                fingerprint,
                schedule.contract_id,
                "schedule",
                schedule.due_on,
                existing,
            )
            issues.extend(existing_issues)
            schedule_conflicts = {
                "multiple_mapping_decisions",
                "multiple_sources_mapped_to_contract",
                "registry_currency_mismatch",
                "registry_alias_conflict",
                "duplicate_source_schedule_identity",
                "idempotency_payload_mismatch",
                "existing_observation_conflict",
            }
            if any(issue.code in schedule_conflicts for issue in issues):
                disposition = ImportDisposition.CONFLICT
            elif prior_disposition is not None:
                disposition = prior_disposition
            else:
                disposition = ImportDisposition.READY
        elif any(
            issue.code
            in {
                "multiple_mapping_decisions",
                "multiple_sources_mapped_to_contract",
                "registry_currency_mismatch",
                "registry_alias_conflict",
            }
            for issue in issues
        ):
            disposition = ImportDisposition.CONFLICT
        output.append(
            SchedulePreviewItem(
                observation.source_contract_ref,
                observation.source_schedule_ref,
                target.contract_id if target is not None else None,
                review,
                disposition,
                observation.provenance,
                schedule if disposition is not ImportDisposition.CONFLICT else None,
                key,
                fingerprint,
                tuple(issues),
            )
        )
    return tuple(output)

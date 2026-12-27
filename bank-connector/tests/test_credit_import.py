from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from easy_finance.services.credit_history import DebtSnapshotDraft as PublicDebtSnapshotDraft
from easy_finance.services.credit_history.credistory import (
    AdapterIssue,
    DebtContractObservation,
    DebtHistoryObservation,
    DebtPaymentObservation,
    DebtReport,
    DebtScheduleObservation,
    SourceReference,
)
from easy_finance.services.credit_history.credit_import import (
    ContractMappingReview,
    EvidenceOrigin,
    ExistingImportRecord,
    ExistingRegistryAlias,
    ImportDisposition,
    ManualFieldAssertion,
    MappingState,
    RegistryContractRef,
    build_import_preview,
)
from easy_finance.services.credit_history.native_pdf import NativeSection
from easy_finance.services.credit_history.section_parsers import SectionAssessment

REPORT_DATE = date(2026, 12, 6)
EFFECTIVE_DATE = date(2026, 11, 30)


def _provenance(record_id: str = "source-row-1") -> SourceReference:
    return SourceReference("a" * 64, record_id, 2, 1)


def _contract(
    *,
    source_ref: str = "card-a",
    closed: bool | None = False,
    balance: Decimal = Decimal("12500.00"),
    currency: str = "RUB",
    effective_date: date = EFFECTIVE_DATE,
    credit_limit: Decimal | None = None,
) -> DebtContractObservation:
    return DebtContractObservation(
        source_ref,
        "Synthetic creditor",
        effective_date,
        REPORT_DATE,
        currency,
        currency,
        balance,
        Decimal("11000.00"),
        Decimal("1500.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        credit_limit,
        None,
        None,
        closed,
        date(2024, 1, 1),
        "Synthetic active status" if closed is False else None,
        _provenance(),
    )


def _history(source_ref: str = "card-a") -> DebtHistoryObservation:
    return DebtHistoryObservation(
        source_ref,
        EFFECTIVE_DATE,
        "RUB",
        "RUB",
        Decimal("12500.00"),
        Decimal("11000.00"),
        Decimal("1500.00"),
        None,
        None,
        _provenance(),
    )


def _payment(source_ref: str = "card-a") -> DebtPaymentObservation:
    return DebtPaymentObservation(
        source_ref,
        "payment-row-1",
        date(2026, 11, 20),
        "RUB",
        "RUB",
        Decimal("500.00"),
        None,
        None,
        None,
        _provenance("payment-row-1"),
    )


def _schedule(source_ref: str = "card-a") -> DebtScheduleObservation:
    return DebtScheduleObservation(
        source_ref,
        "schedule-row-1",
        date(2027, 1, 15),
        "RUB",
        "RUB",
        Decimal("750.00"),
        None,
        None,
        None,
        _provenance("schedule-row-1"),
    )


def _report(
    *,
    contracts: tuple[DebtContractObservation, ...] = (),
    history: tuple[DebtHistoryObservation, ...] = (),
    payments: tuple[DebtPaymentObservation, ...] = (),
    schedules: tuple[DebtScheduleObservation, ...] = (),
) -> DebtReport:
    return DebtReport("a" * 64, REPORT_DATE, contracts, history, payments, schedules)


def _registry(*, revolving: bool = False, currency: str = "RUB") -> tuple[RegistryContractRef, ...]:
    return (RegistryContractRef("canonical-debt-1", currency, revolving),)


def _mapping(
    *, state: MappingState = MappingState.CONFIRMED, contract_id: str | None = "canonical-debt-1"
) -> ContractMappingReview:
    confirmed = state is MappingState.CONFIRMED
    return ContractMappingReview(
        "card-a",
        contract_id,
        state,
        "review-evidence-1" if confirmed else None,
        "reviewer-1" if confirmed else None,
        datetime(2026, 12, 6, 12, tzinfo=UTC) if confirmed else None,
    )


def test_confirmed_mapping_previews_snapshot_and_registry_alias_without_applying() -> None:
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.READY
    assert item.snapshot is not None
    assert item.snapshot.contract_id == "canonical-debt-1"
    assert item.snapshot.currency == "RUB"
    assert item.snapshot.closed is False
    assert item.alias is not None
    assert item.alias.external_id == "card-a"
    assert item.alias.evidence_ref == "review-evidence-1"
    assert item.idempotency_key
    assert item.completeness == 1.0
    assert item.fields_by_name["balance_total"].automatic[0].provenance == _provenance()
    assert preview.applied is False
    assert isinstance(item.snapshot, PublicDebtSnapshotDraft)


def test_confirmed_external_contract_id_is_the_registry_alias() -> None:
    review = ContractMappingReview(
        "card-a", "canonical-debt-1", MappingState.CONFIRMED,
        "review-evidence-1", "reviewer-1", datetime(2026, 12, 6, 12, tzinfo=UTC),
        "EXTERNAL-CONTRACT-42",
    )

    preview = build_import_preview(
        _report(contracts=(_contract(),)), (review,), _registry()
    )

    assert preview.snapshots[0].disposition is ImportDisposition.READY
    assert preview.snapshots[0].alias is not None
    assert preview.snapshots[0].alias.external_id == "EXTERNAL-CONTRACT-42"


def test_unreviewed_mapping_and_unconfirmed_fields_cannot_make_snapshot_ready() -> None:
    manual = ManualFieldAssertion(
        "card-a", "closed", False, "manual-note-1", EFFECTIVE_DATE, confirmed=False
    )
    preview = build_import_preview(
        _report(history=(_history(),)),
        (_mapping(state=MappingState.UNREVIEWED),),
        _registry(),
        manual_assertions=(manual,),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.BLOCKED
    assert item.snapshot is None
    assert "mapping_not_confirmed" in {issue.code for issue in item.issues}
    assert item.mapping_review is not None
    assert item.mapping_review.canonical_contract_id == "canonical-debt-1"
    closed = next(field for field in item.fields if field.name == "closed")
    assert closed.unconfirmed[0].origin is EvidenceOrigin.UNCONFIRMED
    assert closed.selected is None
    assert item.mapping_review is not None
    assert item.mapping_review.state is MappingState.UNREVIEWED


def test_manual_confirmed_fields_can_complete_latest_history_snapshot() -> None:
    manual = ManualFieldAssertion(
        "card-a",
        "closed",
        False,
        "manual-source:contract-review",
        EFFECTIVE_DATE,
        confirmed=True,
        reviewed_by="reviewer-1",
    )
    preview = build_import_preview(
        _report(history=(_history(),)),
        (_mapping(),),
        _registry(),
        manual_assertions=(manual,),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.READY
    assert item.snapshot is not None
    assert item.snapshot.balance.total == Decimal("12500.00")
    assert item.snapshot.closed is False
    assert item.snapshot.balance.principal == Decimal("11000.00")
    assert item.snapshot.overdue is None
    assert item.fields_by_name["closed"].manual_confirmed[0].source_ref == manual.source_ref


def test_snapshot_does_not_mix_stale_status_or_credit_limit_with_newer_balance() -> None:
    latest = date(2026, 12, 2)
    contract = _contract(credit_limit=Decimal("50000"))
    history = replace(_history(), effective_date=latest)
    report = _report(contracts=(contract,), history=(history,))

    without_status = build_import_preview(report, (_mapping(),), _registry(revolving=True))
    stale_status_item = without_status.snapshots[0]
    assert stale_status_item.disposition is ImportDisposition.BLOCKED
    assert "snapshot_field_not_current" in {issue.code for issue in stale_status_item.issues}

    status = ManualFieldAssertion(
        "card-a",
        "closed",
        False,
        "manual-source:current-status",
        latest,
        confirmed=True,
        reviewed_by="reviewer-1",
    )
    with_status = build_import_preview(
        report,
        (_mapping(),),
        _registry(revolving=True),
        manual_assertions=(status,),
    )
    current_item = with_status.snapshots[0]
    assert current_item.disposition is ImportDisposition.READY
    assert current_item.snapshot is not None
    assert current_item.snapshot.credit_limit is None
    assert any(
        issue.code == "field_not_current_for_snapshot"
        and issue.field == "credit_limit"
        and issue.severity == "warning"
        for issue in current_item.issues
    )


def test_conflicting_manual_assertion_blocks_snapshot_and_preserves_both_layers() -> None:
    manual = ManualFieldAssertion(
        "card-a",
        "balance_total",
        Decimal("13000.00"),
        "manual-source:other-document",
        EFFECTIVE_DATE,
        confirmed=True,
        unit="RUB",
        reviewed_by="reviewer-1",
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(),
        manual_assertions=(manual,),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.CONFLICT
    assert item.snapshot is None
    assert "field_evidence_conflict" in {issue.code for issue in item.issues}
    balance = item.fields_by_name["balance_total"]
    assert balance.automatic[0].origin is EvidenceOrigin.AUTOMATIC
    assert balance.manual_confirmed[0].origin is EvidenceOrigin.MANUAL_CONFIRMED


def test_mapping_must_target_registry_contract_with_matching_currency() -> None:
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(currency="USD"),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.CONFLICT
    assert "registry_currency_mismatch" in {issue.code for issue in item.issues}


def test_mapping_target_must_be_present_in_registry_candidates() -> None:
    proposed = ContractMappingReview(
        "card-a",
        "unknown-canonical-contract",
        MappingState.CONFIRMED,
        "review-evidence-1",
        "reviewer-1",
        datetime(2026, 12, 6, 12, tzinfo=UTC),
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (proposed,),
        _registry(),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.BLOCKED
    assert item.snapshot is None
    assert "mapping_target_not_in_registry" in {issue.code for issue in item.issues}


def test_two_source_cards_cannot_claim_one_canonical_contract_in_same_preview() -> None:
    second_mapping = ContractMappingReview(
        "card-b",
        "canonical-debt-1",
        MappingState.CONFIRMED,
        "review-evidence-2",
        "reviewer-1",
        datetime(2026, 12, 6, 12, tzinfo=UTC),
    )
    preview = build_import_preview(
        _report(contracts=(_contract(), _contract(source_ref="card-b"))),
        (_mapping(), second_mapping),
        _registry(),
    )

    assert all(item.disposition is ImportDisposition.CONFLICT for item in preview.snapshots)
    assert all(
        "multiple_sources_mapped_to_contract" in {issue.code for issue in item.issues}
        for item in preview.snapshots
    )


def test_zero_balance_does_not_infer_closed() -> None:
    preview = build_import_preview(
        _report(contracts=(_contract(balance=Decimal("0"), closed=None),)),
        (_mapping(),),
        _registry(),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.BLOCKED
    assert item.snapshot is None
    assert any(
        issue.code == "required_field_missing" and issue.field == "closed" for issue in item.issues
    )


def test_credit_limit_requires_revolving_contract() -> None:
    closed_manual = ManualFieldAssertion(
        "card-a",
        "closed",
        True,
        "manual-source:status",
        EFFECTIVE_DATE,
        confirmed=True,
        reviewed_by="reviewer-1",
    )
    limit_manual = ManualFieldAssertion(
        "card-a",
        "credit_limit",
        Decimal("50000"),
        "manual-source:limit",
        EFFECTIVE_DATE,
        confirmed=True,
        unit="RUB",
        reviewed_by="reviewer-1",
    )
    zero_balance = _contract(balance=Decimal("0"), closed=None)
    preview = build_import_preview(
        _report(contracts=(zero_balance,)),
        (_mapping(),),
        _registry(revolving=False),
        manual_assertions=(closed_manual, limit_manual),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.CONFLICT
    assert item.snapshot is None
    assert "credit_limit_for_non_revolving_contract" in {issue.code for issue in item.issues}


def test_revolving_limit_is_preserved_in_snapshot_draft() -> None:
    limit_manual = ManualFieldAssertion(
        "card-a",
        "credit_limit",
        Decimal("50000"),
        "manual-source:limit",
        EFFECTIVE_DATE,
        confirmed=True,
        unit="RUB",
        reviewed_by="reviewer-1",
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(revolving=True),
        manual_assertions=(limit_manual,),
    )

    assert preview.snapshots[0].disposition is ImportDisposition.READY
    assert preview.snapshots[0].snapshot is not None
    assert preview.snapshots[0].snapshot.credit_limit == Decimal("50000")


def test_manual_psk_is_preserved_with_explicit_percent_basis_as_contract_evidence() -> None:
    assertion = ManualFieldAssertion(
        "card-a",
        "effective_cost",
        Decimal("19.5"),
        "manual-source:terms-page",
        EFFECTIVE_DATE,
        confirmed=True,
        unit="percent",
        reviewed_by="reviewer-1",
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(),
        manual_assertions=(assertion,),
    )

    item = preview.snapshots[0]
    evidence = item.fields_by_name["effective_cost"].selected
    assert item.disposition is ImportDisposition.READY
    assert evidence is not None
    assert evidence.value == Decimal("19.5")
    assert evidence.unit == "percent"
    assert evidence.source_ref == "manual-source:terms-page"
    assert item.snapshot is not None
    assert not hasattr(item.snapshot, "effective_cost")


def test_snapshot_replay_is_idempotent_and_changed_data_is_conflict() -> None:
    report = _report(contracts=(_contract(),))
    first = build_import_preview(report, (_mapping(),), _registry())
    item = first.snapshots[0]
    assert item.snapshot is not None
    existing = ExistingImportRecord(
        item.idempotency_key,
        item.snapshot.contract_id,
        "snapshot",
        item.snapshot.effective_date,
        item.fingerprint,
    )

    replay = build_import_preview(report, (_mapping(),), _registry(), existing=(existing,))
    assert replay.snapshots[0].disposition is ImportDisposition.ALREADY_IMPORTED

    changed = ExistingImportRecord(
        item.idempotency_key,
        item.snapshot.contract_id,
        "snapshot",
        item.snapshot.effective_date,
        "different-fingerprint",
    )
    conflict = build_import_preview(report, (_mapping(),), _registry(), existing=(changed,))
    assert conflict.snapshots[0].disposition is ImportDisposition.CONFLICT
    assert "idempotency_payload_mismatch" in {issue.code for issue in conflict.snapshots[0].issues}

    duplicated = build_import_preview(
        report,
        (_mapping(),),
        _registry(),
        existing=(existing, existing),
    )
    assert duplicated.snapshots[0].disposition is ImportDisposition.CONFLICT
    assert "duplicate_existing_idempotency_key" in {
        issue.code for issue in duplicated.snapshots[0].issues
    }


def test_payment_preview_keeps_unknown_allocation_and_is_separate_from_snapshots() -> None:
    preview = build_import_preview(
        _report(payments=(_payment(),)),
        (_mapping(),),
        _registry(),
    )

    assert preview.snapshots == ()
    payment = preview.payments[0]
    assert payment.disposition is ImportDisposition.READY
    assert payment.payment is not None
    assert payment.payment.event_id
    assert payment.payment.event_id != "payment-row-1"
    assert payment.payment.allocation.principal is None
    assert payment.payment.allocation.interest is None
    assert payment.payment.allocation.other is None
    assert payment.payment.allocation.total == Decimal("500.00")
    assert payment.bank_operation is False
    assert payment.provenance.source_record_id == "payment-row-1"


def test_duplicate_payment_identity_is_conflict_but_distinct_same_day_payments_are_not() -> None:
    first = _payment()
    second = DebtPaymentObservation(
        "card-a",
        "payment-row-2",
        first.paid_on,
        first.source_currency,
        first.currency,
        Decimal("250.00"),
        None,
        None,
        None,
        _provenance("payment-row-2"),
    )
    report = _report(payments=(first, second, first))

    preview = build_import_preview(report, (_mapping(),), _registry())

    assert preview.payments[0].disposition is ImportDisposition.CONFLICT
    assert preview.payments[1].disposition is ImportDisposition.READY
    assert preview.payments[2].disposition is ImportDisposition.CONFLICT
    assert all(
        "duplicate_source_payment_identity" in {issue.code for issue in item.issues}
        for item in (preview.payments[0], preview.payments[2])
    )


def test_same_payment_candidate_in_overlapping_report_requires_manual_review() -> None:
    report = _report(payments=(_payment(),))
    first = build_import_preview(report, (_mapping(),), _registry()).payments[0]
    assert first.payment is not None
    prior = ExistingImportRecord(
        first.idempotency_key or "prior-key",
        "canonical-debt-1",
        "payment",
        first.payment.paid_on,
        first.fingerprint or "",
    )

    overlapping = build_import_preview(
        replace(report, document_sha256="b" * 64),
        (_mapping(),),
        _registry(),
        existing=(prior,),
    ).payments[0]

    assert overlapping.disposition is ImportDisposition.CONFLICT
    assert "possible_cross_document_payment_duplicate_review_required" in {
        issue.code for issue in overlapping.issues
    }
    assert overlapping.economic_event_identity is not None
    assert overlapping.economic_event_identity.merge_policy == "review_required"


def test_identical_snapshot_in_overlapping_report_is_cross_document_duplicate() -> None:
    first_report = _report(contracts=(_contract(),))
    first = build_import_preview(first_report, (_mapping(),), _registry()).snapshots[0]
    assert first.snapshot is not None
    prior = ExistingImportRecord(
        "prior-document-key",
        "canonical-debt-1",
        "snapshot",
        EFFECTIVE_DATE,
        first.fingerprint or "",
    )
    second_report = replace(first_report, document_sha256="b" * 64)

    preview = build_import_preview(second_report, (_mapping(),), _registry(), existing=(prior,))

    assert preview.snapshots[0].disposition is ImportDisposition.ALREADY_IMPORTED
    assert preview.snapshots[0].snapshot is not None
    assert "same_canonical_snapshot_in_prior_document" in {
        issue.code for issue in preview.snapshots[0].issues
    }
    assert (
        preview.snapshots[0].source_record_identities[0].identity
        != preview.snapshots[0].document_identity.sha256
    )
    assert preview.snapshots[0].economic_event_identity is not None
    assert preview.snapshots[0].economic_event_identity.merge_policy == "exact_state_only"


def test_confirmed_historical_snapshot_is_previewed_separately() -> None:
    report = _report(contracts=(_contract(),), history=(_history(),))

    preview = build_import_preview(report, (_mapping(),), _registry())

    assert len(preview.history_snapshots) == 1
    historical = preview.history_snapshots[0]
    assert historical.snapshot is not None
    assert historical.snapshot.effective_date == EFFECTIVE_DATE
    assert historical.snapshot.closed is False
    assert historical.disposition is ImportDisposition.READY


def test_conflicting_historical_group_blocks_every_member_before_ready() -> None:
    first = _history()
    second = replace(first, balance_total=Decimal("12400.00"))
    preview = build_import_preview(
        _report(contracts=(_contract(),), history=(first, second)),
        (_mapping(),),
        _registry(),
    )

    assert all(
        item.disposition is ImportDisposition.CONFLICT and item.snapshot is None
        for item in preview.history_snapshots
    )
    assert all(
        "canonical_snapshot_group_conflict" in {issue.code for issue in item.issues}
        for item in preview.history_snapshots
    )


def test_conflicting_snapshot_duplicate_group_is_not_ready() -> None:
    first = _contract(balance=Decimal("12500.00"))
    second = replace(first, balance_total=Decimal("12400.00"))
    report = _report(contracts=(first, second))

    preview = build_import_preview(report, (_mapping(),), _registry())

    assert preview.snapshots[0].disposition is ImportDisposition.CONFLICT
    assert preview.snapshots[0].snapshot is None
    assert "field_evidence_conflict" in {issue.code for issue in preview.snapshots[0].issues}


def test_future_schedule_is_not_a_bank_operation_or_confirmed_recurring_obligation() -> None:
    preview = build_import_preview(
        _report(schedules=(_schedule(),)),
        (_mapping(),),
        _registry(),
    )

    assert preview.schedules[0].disposition is ImportDisposition.READY
    assert preview.schedules[0].schedule is not None
    assert preview.schedules[0].schedule.due_on == date(2027, 1, 15)
    assert preview.schedules[0].schedule.principal is None
    assert preview.schedules[0].recurring_obligation_confirmed is False


def test_duplicate_mapping_decisions_are_a_conflict() -> None:
    first = _mapping()
    second = ContractMappingReview(
        "card-a",
        "canonical-debt-2",
        MappingState.CONFIRMED,
        "review-evidence-2",
        "reviewer-1",
        datetime(2026, 12, 6, 12, tzinfo=UTC),
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (first, second),
        (*_registry(), RegistryContractRef("canonical-debt-2", "RUB", False)),
    )

    assert preview.snapshots[0].disposition is ImportDisposition.CONFLICT
    assert "multiple_mapping_decisions" in {issue.code for issue in preview.snapshots[0].issues}


def test_existing_registry_alias_to_another_contract_is_a_conflict() -> None:
    report = _report(
        contracts=(_contract(),),
        payments=(_payment(),),
        schedules=(_schedule(),),
    )
    replay = build_import_preview(report, (_mapping(),), _registry())
    existing = ExistingImportRecord(
        replay.snapshots[0].idempotency_key,
        "canonical-debt-1",
        "snapshot",
        EFFECTIVE_DATE,
        replay.snapshots[0].fingerprint,
    )
    preview = build_import_preview(
        report,
        (_mapping(),),
        _registry(),
        existing=(existing,),
        existing_aliases=(ExistingRegistryAlias("credistory", "card-a", "canonical-debt-2"),),
    )

    assert preview.snapshots[0].disposition is ImportDisposition.CONFLICT
    assert "registry_alias_conflict" in {issue.code for issue in preview.snapshots[0].issues}
    assert preview.payments[0].disposition is ImportDisposition.CONFLICT
    assert preview.schedules[0].disposition is ImportDisposition.CONFLICT


def test_source_parser_diagnostics_survive_import_preview() -> None:
    report = _report(history=(_history(),))
    assessment = SectionAssessment(NativeSection.DEBT_HISTORY, True, 1, 1, 1.0, 0.85, ())
    report = DebtReport(
        report.document_sha256,
        report.observed_date,
        report.contracts,
        report.history,
        report.payments,
        report.schedules,
        report.controls,
        (AdapterIssue("repeated_native_history_row", "warning", _provenance()),),
        report.native_extraction,
        (assessment,),
    )

    preview = build_import_preview(report, (_mapping(),), _registry())

    assert preview.source_diagnostics == report.issues
    assert preview.section_assessments == (assessment,)
    assert preview.retained_history_count == 1


def test_future_manual_effective_date_is_rejected() -> None:
    manual = ManualFieldAssertion(
        "card-a",
        "closed",
        False,
        "manual-source:status",
        date(2026, 12, 7),
        confirmed=True,
        reviewed_by="reviewer-1",
    )
    preview = build_import_preview(
        _report(history=(_history(),)),
        (_mapping(),),
        _registry(),
        manual_assertions=(manual,),
    )

    assert preview.snapshots[0].disposition is ImportDisposition.BLOCKED
    assert "manual_field_after_report_date" in {issue.code for issue in preview.snapshots[0].issues}


def test_future_unconfirmed_field_is_retained_without_blocking_confirmed_source_data() -> None:
    manual = ManualFieldAssertion(
        "card-a",
        "closed",
        True,
        "manual-source:unreviewed-note",
        date(2026, 12, 7),
        confirmed=False,
    )
    preview = build_import_preview(
        _report(contracts=(_contract(),)),
        (_mapping(),),
        _registry(),
        manual_assertions=(manual,),
    )

    item = preview.snapshots[0]
    assert item.disposition is ImportDisposition.READY
    assert item.fields_by_name["closed"].selected is not None
    assert item.fields_by_name["closed"].selected.origin is EvidenceOrigin.AUTOMATIC
    assert item.fields_by_name["closed"].unconfirmed[0].effective_date == date(2026, 12, 7)


def test_manual_money_requires_currency_unit_and_manual_rate_requires_percent_basis() -> None:
    with pytest.raises(ValueError, match="explicit ISO-style currency unit"):
        ManualFieldAssertion(
            "card-a",
            "balance_total",
            Decimal("100"),
            "manual-source:amount",
            EFFECTIVE_DATE,
            confirmed=True,
            reviewed_by="reviewer-1",
        )
    with pytest.raises(ValueError, match="explicit fraction or percent unit"):
        ManualFieldAssertion(
            "card-a",
            "nominal_rate",
            Decimal("0.15"),
            "manual-source:rate",
            EFFECTIVE_DATE,
            confirmed=True,
            reviewed_by="reviewer-1",
        )

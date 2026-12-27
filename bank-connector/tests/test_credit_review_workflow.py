from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from easy_finance.services.credit_history.credistory import (
    DebtContractObservation,
    DebtReport,
    SourceReference,
)
from easy_finance.services.credit_history.credit_import import (
    ContractMappingReview,
    ManualFieldAssertion,
    MappingState,
    RegistryContractRef,
)
from easy_finance.services.credit_history.credit_review_workflow import (
    _preview_summary,
    build_preview_package,
    read_review_manifest,
    run_review_wizard,
    write_review_manifest,
    write_review_template,
)


def _report() -> DebtReport:
    source = SourceReference("a" * 64, "row-1", 1, 1)
    contract = DebtContractObservation(
        "card-a",
        "Synthetic lender",
        date(2026, 11, 30),
        date(2026, 12, 6),
        "RUB",
        "RUB",
        Decimal("100"),
        Decimal("90"),
        Decimal("10"),
        Decimal("0"),
        Decimal("0"),
        None,
        None,
        None,
        False,
        None,
        "active",
        source,
    )
    return DebtReport("a" * 64, date(2026, 12, 6), (contract,))


def test_review_manifest_is_editable_json_and_round_trips_confirmations(tmp_path) -> None:
    path = tmp_path / "review.json"
    write_review_template(path, _report(), (RegistryContractRef("debt-1", "RUB", False),))
    manifest = json.loads(path.read_text(encoding="utf-8"))
    card = manifest["cards"][0]
    card["mapping"] = {
        "state": "confirmed",
        "canonical_contract_id": "debt-1",
        "evidence_ref": "local-review:card-1",
        "reviewed_by": "reviewer",
        "reviewed_at": "2026-12-06T12:00:00+03:00",
    }
    card["manual_fields"] = [
        {
            "field": "nominal_rate",
            "value": "18.5",
            "unit": "percent",
            "source_ref": "local-review:terms",
            "effective_date": "2026-11-30",
            "confirmed": True,
            "reviewed_by": "reviewer",
        }
    ]
    path.write_text(json.dumps(manifest), encoding="utf-8")

    reviews, assertions, candidates = read_review_manifest(path, "a" * 64)

    assert reviews == (
        ContractMappingReview(
            "card-a",
            "debt-1",
            MappingState.CONFIRMED,
            "local-review:card-1",
            "reviewer",
            datetime.fromisoformat("2026-12-06T12:00:00+03:00"),
        ),
    )
    assert assertions == (
        ManualFieldAssertion(
            "card-a",
            "nominal_rate",
            Decimal("18.5"),
            "local-review:terms",
            date(2026, 11, 30),
            True,
            "percent",
            "reviewer",
        ),
    )
    assert candidates == (RegistryContractRef("debt-1", "RUB", False),)


def test_guided_wizard_creates_local_contract_and_due_drafts_without_json_editing() -> None:
    answers = iter(
        (
            "reviewer",
            "",
            "Synthetic lender",
            "installment",
            "RUB",
            "",
            "2026-11-30",
            "1000",
            "800",
            "150",
            "50",
            "0",
            "нет",
            "",
            "",
            "2026-12-20",
            "300",
            "да",
        )
    )
    manifest = run_review_wizard(
        _report(),
        (),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
        id_factory=lambda: "draft-contract-1",
    )

    card = manifest["cards"][0]
    registration = manifest["contract_registrations"][0]
    assert registration["contract_id"] == "draft-contract-1"
    assert registration["creditor_id"] == "Synthetic lender"
    assert registration["debt_type"] == "installment"
    assert registration["currency"] == "RUB"
    assert registration["source_contract_ref"] == "card-a"
    assert registration["confirmed"] is True
    assert registration["evidence_ref"] == "credistory-report:page-1"
    assert card["mapping"]["state"] == "confirmed"
    assert [row["field"] for row in card["manual_fields"]] == [
        "currency",
        "effective_date",
        "balance_total",
        "principal",
        "interest",
        "other",
        "overdue",
        "closed",
    ]
    assert card["manual_schedules"] == [
        {
            "due_on": "2026-12-20",
            "total": "300",
            "currency": "RUB",
            "source_ref": "credistory-report:page-1",
            "confirmed": True,
        }
    ]


def test_wizard_preview_includes_confirmed_nearest_due_without_applying(tmp_path) -> None:
    answers = iter(
        (
            "reviewer",
            "",
            "Synthetic lender",
            "installment",
            "RUB",
            "",
            "2026-11-30",
            "1000",
            "800",
            "150",
            "50",
            "0",
            "нет",
            "",
            "",
            "2026-12-20",
            "300",
            "да",
        )
    )
    manifest = run_review_wizard(
        _report(),
        (),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
        id_factory=lambda: "draft-contract-1",
    )
    path = tmp_path / "wizard.json"
    write_review_manifest(path, manifest)

    summary = _preview_summary(_report(), path)

    assert summary["upcoming_payment_candidate_count"] == 1
    assert summary["applied"] is False
    assert summary["dispositions"]["ready"] == 1
    assert summary["dispositions"]["blocked"] + summary["dispositions"]["conflict"] == 1


def test_wizard_selects_registry_contract_and_captures_revolving_limit(tmp_path) -> None:
    answers = iter(
        (
            "reviewer",
            "1",
            "",
            "2026-11-30",
            "100",
            "90",
            "10",
            "0",
            "0",
            "нет",
            "15000",
            "2026-11-30",
            "",
            "",
            "",
            "да",
        )
    )
    manifest = run_review_wizard(
        _report(),
        (
            RegistryContractRef(
                "debt-1", "RUB", True, creditor_id="Synthetic lender", debt_type="revolving"
            ),
        ),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
    )
    path = tmp_path / "existing.json"
    write_review_manifest(path, manifest)

    summary = _preview_summary(_report(), path)

    assert manifest["contract_registrations"] == []
    assert any(field["field"] == "credit_limit" for field in manifest["cards"][0]["manual_fields"])
    assert summary["dispositions"]["ready"] == 1


def test_wizard_rejects_registry_candidate_without_confirmed_kind_or_creditor() -> None:
    answers = iter(("reviewer", "1"))

    with pytest.raises(ValueError, match="confirmed creditor_id and debt_type"):
        run_review_wizard(
            _report(),
            (RegistryContractRef("debt-1", "RUB", False),),
            input_fn=lambda _prompt: next(answers),
            output_fn=lambda _text: None,
        )


def test_wizard_preserves_external_identity_and_separate_term_dates() -> None:
    answers = iter(
        (
            "reviewer",
            "",
            "Synthetic lender",
            "installment",
            "RUB",
            "EXT-42",
            "2026-11-30",
            "1000",
            "",
            "",
            "",
            "",
            "нет",
            "18.5",
            "2026-10-01",
            "23.2",
            "2026-10-02",
            "",
            "да",
        )
    )
    manifest = run_review_wizard(
        _report(), (), input_fn=lambda _prompt: next(answers), output_fn=lambda _text: None,
        id_factory=lambda: "draft-contract-1",
    )

    card = manifest["cards"][0]
    assert card["mapping"]["source_external_id"] == "EXT-42"
    terms = {item["field"]: item for item in card["manual_fields"]}
    assert terms["nominal_rate"]["value"] == "18.5"
    assert terms["nominal_rate"]["effective_date"] == "2026-10-01"
    assert terms["effective_cost"]["value"] == "23.2"
    assert terms["effective_cost"]["effective_date"] == "2026-10-02"
    assert manifest["registry_candidates"][-1]["creditor_id"] == "Synthetic lender"


def test_preview_package_contains_validated_drafts_without_applying(tmp_path) -> None:
    answers = iter(
        (
            "reviewer", "", "Synthetic lender", "installment", "RUB", "EXT-42",
            "2026-11-30", "100", "90", "10", "0", "0", "нет",
            "", "", "2026-12-20", "300", "да",
        )
    )
    manifest = run_review_wizard(
        _report(), (), input_fn=lambda _prompt: next(answers), output_fn=lambda _text: None,
        id_factory=lambda: "draft-contract-1",
    )
    manifest["cards"][0]["manual_fields"].append({
        "field": "nominal_rate",
        "value": "18.5",
        "unit": "percent",
        "source_ref": "synthetic:rate",
        "effective_date": "2026-10-01",
        "confirmed": True,
        "reviewed_by": "synthetic-reviewer",
    })
    manifest_path = tmp_path / "wizard.json"
    write_review_manifest(manifest_path, manifest)

    package = build_preview_package(_report(), manifest_path)

    assert package["applied"] is False
    assert package["contract_registration_drafts"][0]["creditor_id"] == "Synthetic lender"
    assert package["contract_alias_drafts"][0]["external_id"] == "EXT-42"
    assert package["current_snapshots"][0]["snapshot"]["balance"]["total"] == "100"
    assert package["upcoming_payment_candidates"][0]["due_on"] == "2026-12-20"
    assert package["debt_terms_evidence"][0]["observed_date"] == "2026-12-06"

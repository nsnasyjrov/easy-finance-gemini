from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from easy_finance.financial_domain.debt_registry import ContractAlias
from easy_finance.models import InstitutionId
from easy_finance.services.credit_history.credistory import (
    DebtContractObservation,
    DebtPaymentObservation,
    DebtReport,
    SourceReference,
)
from easy_finance.services.credit_history.credit_import import (
    DebtAllocationDraft,
    DebtSnapshotDraft,
    RegistryContractRef,
    snapshot_fingerprint,
)
from easy_finance.services.credit_history.credit_review_workflow import (
    build_preview_package,
    export_registry_candidates,
    review_template,
    run_local_confirmed_import,
    run_review_wizard,
    write_review_manifest,
)
from easy_finance.services.credit_history.persistence import CreditImportService
from easy_finance.services.mcp_server import create_mcp_server
from easy_finance.storage.repository import SQLiteRepository

OBSERVED = date(2026, 12, 1)


def _package(
    tmp_path,
    *,
    contract_id="syn-contract-001",
    creditor="Synthetic lender",
    debt_type="installment",
    currency="RUB",
    external_id="SYN-LOAN-001",
    total=D("1000.00"),
    principal=D("800.00"),
    interest=D("150.00"),
    other=D("50.00"),
    overdue=D("0.00"),
    credit_limit=None,
    closed=False,
    rates=(),
    due=None,
    payment=None,
    doc_sha="a" * 64,
):
    source = SourceReference(doc_sha, "synthetic-row-1", 1, 1)
    contract = DebtContractObservation(
        "synthetic-card-a",
        creditor,
        date(2026, 11, 30),
        OBSERVED,
        currency,
        currency,
        total,
        principal,
        interest,
        other,
        overdue,
        credit_limit,
        None,
        None,
        closed,
        None,
        "active",
        source,
    )
    payments = ()
    if payment is not None:
        payments = (
            DebtPaymentObservation(
                "synthetic-card-a",
                "synthetic-payment-1",
                date(2026, 11, 15),
                currency,
                currency,
                D("25.00"),
                D("20.00"),
                D("5.00"),
                D("0.00"),
                SourceReference(doc_sha, "synthetic-payment-row", 2, 1),
            ),
        )
    report = DebtReport(doc_sha, OBSERVED, (contract,), payments=payments)
    candidate = RegistryContractRef(
        contract_id, currency, debt_type == "revolving", creditor, debt_type
    )
    manifest = review_template(report, (candidate,))
    reviewed_at = "2026-12-01T10:00:00+00:00"
    evidence_ref = "synthetic-page:1"
    manifest["contract_registrations"] = [
        {
            "contract_id": contract_id,
            "creditor_id": creditor,
            "debt_type": debt_type,
            "currency": currency,
            "source_contract_ref": "synthetic-card-a",
            "confirmed": True,
            "evidence_ref": evidence_ref,
            "reviewed_by": "synthetic-reviewer",
            "reviewed_at": reviewed_at,
        }
    ]
    card = manifest["cards"][0]
    card["mapping"] = {
        "state": "confirmed",
        "canonical_contract_id": contract_id,
        "source_external_id": external_id,
        "evidence_ref": evidence_ref,
        "reviewed_by": "synthetic-reviewer",
        "reviewed_at": reviewed_at,
    }
    card["manual_fields"] = [
        {
            "field": field,
            "value": value,
            "unit": unit,
            "source_ref": ref,
            "effective_date": effective,
            "confirmed": True,
            "reviewed_by": "synthetic-reviewer",
        }
        for field, value, unit, ref, effective in rates
    ]
    card["manual_schedules"] = (
        []
        if due is None
        else [
            {
                "due_on": due[0],
                "total": due[1],
                "currency": currency,
                "source_ref": due[2],
                "confirmed": True,
            }
        ]
    )
    manifest_path = tmp_path / f"{doc_sha[:8]}-{contract_id}.json"
    write_review_manifest(manifest_path, manifest)
    return build_preview_package(report, manifest_path)


def test_preview_is_read_only_and_apply_requires_explicit_server_confirmation(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package = _package(tmp_path)
    service = CreditImportService(database)

    preview = service.preview(json.dumps(package))
    assert preview.digest
    assert service.store.import_history() == ()
    assert service.store.registry().contracts == ()
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(preview.id, "synthetic-apply-1")

    service.confirm(preview.id, preview.digest)
    applied = service.apply(preview.id, "synthetic-apply-1")
    assert applied.disposition == "applied"
    assert (
        service.store.registry().resolve(ContractAlias("credistory", "SYN-LOAN-001")).id
        == "syn-contract-001"
    )
    assert len(service.store.snapshots()) == 1
    restarted = CreditImportService(database)
    assert restarted.apply(preview.id, "synthetic-apply-1").disposition == "applied"


def test_unknown_allocations_and_terms_survive_restart_as_separate_values(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package = _package(
        tmp_path,
        principal=None,
        interest=None,
        other=None,
        rates=(
            ("nominal_rate", "18.5", "percent", "synthetic:nominal", "2026-10-01"),
            ("effective_cost", "24.7", "percent", "synthetic:psk", "2026-10-02"),
        ),
    )
    service = CreditImportService(database)
    preview = service.preview(json.dumps(package))
    service.confirm(preview.id, preview.digest)
    service.apply(preview.id, "synthetic-rate-apply")

    restarted = CreditImportService(database)
    obligation = restarted.store.obligations(datetime(2026, 12, 1, tzinfo=UTC))[0]
    assert obligation["snapshot"]["principal"] is None
    assert obligation["incomplete"]
    terms = restarted.store.terms()
    from easy_finance.financial_domain.debt_terms import DebtTerm

    assert terms.select("syn-contract-001", DebtTerm.NOMINAL_ANNUAL_RATE, OBSERVED).value == D(
        "0.185"
    )
    assert terms.select("syn-contract-001", DebtTerm.EFFECTIVE_COST, OBSERVED).value == D("0.247")


def test_confirmed_due_is_separate_from_historical_payment_and_bank_data(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package = _package(tmp_path, due=("2027-01-15", "300.00", "synthetic:due"), payment=True)
    service = CreditImportService(database)
    preview = service.preview(json.dumps(package))
    service.confirm(preview.id, preview.digest)
    service.apply(preview.id, "synthetic-due-apply")

    with service.store._connect() as db:
        assert db.execute("SELECT count(*) FROM ef_credit_payment_evidence_v1").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ef_credit_due_v1").fetchone()[0] == 1
        assert (
            db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='transactions'"
            ).fetchone()[0]
            == 0
        )
    duplicate_evidence = _package(
        tmp_path,
        due=("2027-01-15", "300.00", "synthetic:due"),
        payment=True,
        doc_sha="8" * 64,
    )
    duplicate_evidence["historical_debt_payment_evidence"][0]["payment"]["event_id"] = package[
        "historical_debt_payment_evidence"
    ][0]["payment"]["event_id"]
    _apply(service, duplicate_evidence, "synthetic-due-replay")
    with service.store._connect() as db:
        assert db.execute("SELECT count(*) FROM ef_credit_payment_evidence_v1").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM ef_credit_due_v1").fetchone()[0] == 1
    dues = service.store.upcoming_dues(
        datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)
    )
    assert len(dues) == 1
    assert dues[0]["amount"] == "300.00"


def _apply(service, package, request_key):
    preview = service.preview(json.dumps(package))
    service.confirm(preview.id, preview.digest)
    return service.apply(preview.id, request_key)


def test_registry_identity_and_alias_conflicts_are_rejected_without_writes(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    service = CreditImportService(database)
    _apply(service, _package(tmp_path), "synthetic-seed")

    canonical_conflict = _package(
        tmp_path,
        creditor="Different synthetic lender",
        external_id="SYN-LOAN-002",
        doc_sha="b" * 64,
    )
    preview = service.preview(json.dumps(canonical_conflict))
    service.confirm(preview.id, preview.digest)
    with pytest.raises(ValueError, match="canonical contract identity"):
        service.apply(preview.id, "synthetic-conflict-1")
    assert len(service.store.registry().contracts) == 1
    assert len(service.store.import_history()) == 1

    alias_conflict = _package(
        tmp_path,
        contract_id="syn-contract-002",
        external_id="SYN-LOAN-001",
        doc_sha="c" * 64,
    )
    preview = service.preview(json.dumps(alias_conflict))
    service.confirm(preview.id, preview.digest)
    with pytest.raises(ValueError, match="alias identity"):
        service.apply(preview.id, "synthetic-conflict-2")
    assert {row.id for row in service.store.registry().contracts} == {"syn-contract-001"}
    assert len(service.store.import_history()) == 1


def test_application_rolls_back_all_writes_and_retry_succeeds(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    service = CreditImportService(database)
    package = _package(
        tmp_path,
        contract_id="syn-contract-atomic",
        external_id="SYN-ATOMIC-001",
        due=("2027-01-10", "25.00", "synthetic:atomic-due"),
        doc_sha="d" * 64,
    )
    preview = service.preview(json.dumps(package))
    service.confirm(preview.id, preview.digest)
    with service.store._connect() as db:
        db.execute("""CREATE TRIGGER reject_test_due BEFORE INSERT ON ef_credit_due_v1
            BEGIN SELECT RAISE(ABORT, 'synthetic injected failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="synthetic injected failure"):
        service.apply(preview.id, "synthetic-atomic-request")
    assert service.store.registry().contracts == ()
    assert service.store.snapshots() == ()
    assert service.store.import_history() == ()
    with service.store._connect() as db:
        db.execute("DROP TRIGGER reject_test_due")
    assert service.apply(preview.id, "synthetic-atomic-request").disposition == "applied"


def test_mcp_returns_credit_history_separately_with_provenance(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    sidecar = database.with_name("financial-memory.sqlite3")
    package = _package(
        tmp_path,
        debt_type="revolving",
        credit_limit=D("2000.00"),
        rates=(
            ("nominal_rate", "18.5", "percent", "synthetic:nominal", "2026-10-01"),
            ("effective_cost", "24.7", "percent", "synthetic:psk", "2026-10-02"),
        ),
        due=("2027-01-15", "300.00", "synthetic:due"),
    )
    _apply(CreditImportService(sidecar), package, "synthetic-mcp-read")
    tools = create_mcp_server(database)._tool_manager._tools
    assert len(tools) == 19
    assert {
        "preview_credit_history_import",
        "confirm_credit_history_import",
        "apply_credit_history_import",
        "get_debts",
        "get_upcoming_payments",
    } <= set(tools)

    debts = tools["get_debts"].fn()
    payments = tools["get_upcoming_payments"].fn()
    assert debts.items == []
    assert len(debts.credit_history_obligations) == 1
    obligation = debts.credit_history_obligations[0]
    assert obligation.credit_limit == D("2000.00")
    assert obligation.nominal_annual_rate == D("0.185")
    assert obligation.effective_cost == D("0.247")
    assert obligation.nominal_rate_evidence_refs == ["synthetic:nominal"]
    assert obligation.effective_cost_evidence_refs == ["synthetic:psk"]
    assert not obligation.nominal_rate_conflict
    assert not obligation.effective_cost_conflict
    assert obligation.source == "credit_history"
    assert len(payments.confirmed_credit_history) == 1
    assert payments.confirmed_credit_history[0].evidence_ref == "synthetic:due"
    assert payments.items == []


def test_mcp_exposes_conflicting_rate_evidence_without_selecting_a_value(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    service = CreditImportService(database.with_name("financial-memory.sqlite3"))
    _apply(
        service,
        _package(
            tmp_path,
            rates=(("nominal_rate", "18.5", "percent", "synthetic:rate-a", "2026-10-01"),),
        ),
        "synthetic-rate-a",
    )
    _apply(
        service,
        _package(
            tmp_path,
            rates=(("nominal_rate", "19.5", "percent", "synthetic:rate-b", "2026-10-01"),),
            doc_sha="9" * 64,
        ),
        "synthetic-rate-b",
    )
    result = create_mcp_server(database)._tool_manager._tools["get_debts"].fn()
    obligation = result.credit_history_obligations[0]
    assert obligation.nominal_annual_rate is None
    assert obligation.nominal_rate_conflict
    assert obligation.nominal_rate_evidence_refs == ["synthetic:rate-a", "synthetic:rate-b"]


def test_two_previews_same_request_concurrent_apply_then_restart(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package = _package(tmp_path)
    first = CreditImportService(database)
    second = CreditImportService(database)
    p1 = first.preview(json.dumps(package))
    p2 = second.preview(json.dumps(package))
    assert p1.digest == p2.digest
    first.confirm(p1.id, p1.digest)
    second.confirm(p2.id, p2.digest)
    barrier = Barrier(2)

    def apply(service, preview_id):
        barrier.wait()
        return service.apply(preview_id, "synthetic-shared-request")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda args: apply(*args),
                ((first, p1.id), (second, p2.id)),
            )
        )
    assert {result.disposition for result in results} == {"applied", "already_applied"}
    assert len(first.store.snapshots()) == 1
    assert len(first.store.import_history()) == 1

    restarted = CreditImportService(database)
    repeated = restarted.apply(p2.id, "synthetic-shared-request")
    assert repeated == results[1]
    with pytest.raises(ValueError, match="idempotency"):
        restarted.apply(p2.id, "wrong-request")


def test_stale_registry_preview_and_expired_confirmation_are_rejected(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    now = [datetime(2026, 12, 1, tzinfo=UTC)]
    service = CreditImportService(database, clock=lambda: now[0])
    stale_package = _package(
        tmp_path,
        contract_id="syn-contract-stale",
        external_id="SYN-STALE-001",
        doc_sha="e" * 64,
    )
    stale = service.preview(json.dumps(stale_package))
    _apply(
        service,
        _package(
            tmp_path,
            contract_id="syn-contract-current",
            external_id="SYN-CURRENT-001",
            doc_sha="f" * 64,
        ),
        "synthetic-current-request",
    )
    with pytest.raises(ValueError, match="Registry revision conflict"):
        service.confirm(stale.id, stale.digest)
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(stale.id, "synthetic-stale-request")
    assert {row.id for row in service.store.registry().contracts} == {"syn-contract-current"}

    expired = service.preview(json.dumps(_package(tmp_path, doc_sha="1" * 64)))
    service.confirm(expired.id, expired.digest)
    now[0] += timedelta(minutes=11)
    with pytest.raises(ValueError, match="confirmed preview required"):
        service.apply(expired.id, "synthetic-expired-request")


def test_declined_credit_preview_cannot_be_applied(tmp_path):
    service = CreditImportService(tmp_path / "financial-memory.sqlite3")
    preview = service.preview(json.dumps(_package(tmp_path, doc_sha="9" * 64)))
    service.decline(preview.id, preview.digest)
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(preview.id, "declined-credit")


def test_credit_confirmation_rejects_mismatched_digest(tmp_path):
    service = CreditImportService(tmp_path / "financial-memory.sqlite3")
    preview = service.preview(json.dumps(_package(tmp_path, doc_sha="a" * 64)))
    with pytest.raises(ValueError, match="confirmation does not match"):
        service.confirm(preview.id, "0" * 64)
    with pytest.raises(ValueError, match="confirmation"):
        service.apply(preview.id, "unconfirmed-credit")


def test_snapshot_fingerprint_is_recomputed_and_same_document_content_conflicts(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    service = CreditImportService(database)
    package = _package(tmp_path)
    bad_fingerprint = json.loads(json.dumps(package))
    bad_fingerprint["current_snapshots"][0]["fingerprint"] = "0" * 64
    with pytest.raises(ValueError, match="fingerprint mismatch"):
        service.preview(json.dumps(bad_fingerprint))

    _apply(service, package, "synthetic-content-key")
    changed = json.loads(json.dumps(package))
    snapshot = changed["current_snapshots"][0]["snapshot"]
    snapshot["balance"]["total"] = "1100.00"
    snapshot["balance"]["principal"] = "900.00"
    draft = DebtSnapshotDraft(
        snapshot["contract_id"],
        snapshot["currency"],
        date.fromisoformat(snapshot["effective_date"]),
        date.fromisoformat(snapshot["observed_date"]),
        snapshot["source_ref"],
        DebtAllocationDraft(D("1100.00"), D("900.00"), D("150.00"), D("50.00")),
        D(snapshot["overdue"]),
        None,
        False,
    )
    changed["current_snapshots"][0]["fingerprint"] = snapshot_fingerprint(draft)
    preview = service.preview(json.dumps(changed))
    service.confirm(preview.id, preview.digest)
    with pytest.raises(ValueError, match="different package or request"):
        service.apply(preview.id, "synthetic-content-key")
    assert len(service.store.snapshots()) == 1


def test_due_observations_keep_provenance_without_duplicate_payment_and_surface_conflicts(tmp_path):
    service = CreditImportService(tmp_path / "financial-memory.sqlite3")
    _apply(
        service,
        _package(tmp_path, due=("2027-01-15", "300.00", "doc-a:page-2")),
        "due-source-a",
    )
    _apply(
        service,
        _package(
            tmp_path,
            due=("2027-01-15", "300", "doc-b:page-4"),
            doc_sha="2" * 64,
        ),
        "due-source-b",
    )

    dues = service.store.upcoming_dues(
        datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)
    )
    assert len(dues) == 1
    assert dues[0]["amount"] == "300.00"
    assert not dues[0]["conflict"]
    assert set(dues[0]["evidence_refs"]) == {"doc-a:page-2", "doc-b:page-4"}
    assert {source["source_document"] for source in dues[0]["provenance"]} == {
        "a" * 64,
        "2" * 64,
    }

    _apply(
        service,
        _package(
            tmp_path,
            due=("2027-01-15", "350.00", "doc-c:page-1"),
            doc_sha="3" * 64,
        ),
        "due-source-c",
    )
    conflict_rows = service.store.upcoming_dues(
        datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)
    )
    assert len(conflict_rows) == 2
    assert all(row["conflict"] for row in conflict_rows)
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    mcp_dues = create_mcp_server(database)._tool_manager._tools["get_upcoming_payments"].fn()
    assert len(mcp_dues.confirmed_credit_history) == 2
    assert all(payment.conflict for payment in mcp_dues.confirmed_credit_history)


def test_incomplete_closed_obligation_is_not_hidden_from_mcp(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    _apply(
        CreditImportService(database.with_name("financial-memory.sqlite3")),
        _package(tmp_path, closed=True, principal=None),
        "closed-incomplete",
    )

    result = create_mcp_server(database)._tool_manager._tools["get_debts"].fn()
    assert len(result.credit_history_obligations) == 1
    obligation = result.credit_history_obligations[0]
    assert obligation.closed is True
    assert obligation.balance == D("1000.00")
    assert obligation.incomplete is True


def test_revised_same_document_is_append_only_and_exact_replay_is_idempotent(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    service = CreditImportService(database)
    original = _package(tmp_path)
    _apply(service, original, "original-report")

    revised = json.loads(json.dumps(original))
    snapshot = revised["current_snapshots"][0]["snapshot"]
    snapshot["balance"]["total"] = "1100.00"
    snapshot["balance"]["principal"] = "900.00"
    draft = DebtSnapshotDraft(
        snapshot["contract_id"],
        snapshot["currency"],
        date.fromisoformat(snapshot["effective_date"]),
        date.fromisoformat(snapshot["observed_date"]),
        snapshot["source_ref"],
        DebtAllocationDraft(D("1100.00"), D("900.00"), D("150.00"), D("50.00")),
        D(snapshot["overdue"]),
        None,
        False,
    )
    revised["current_snapshots"][0]["fingerprint"] = snapshot_fingerprint(draft)
    preview = service.preview(json.dumps(revised))
    service.confirm(preview.id, preview.digest)
    assert service.apply(preview.id, "revised-report").disposition == "applied"
    assert len(service.store.import_history()) == 2
    assert len(service.store.snapshots()) == 2
    assert service.store.obligations(datetime(2026, 12, 1, tzinfo=UTC))[0]["conflict"]
    assert (
        CreditImportService(database).apply(preview.id, "revised-report").disposition == "applied"
    )


def test_current_confirmed_scope_keeps_blocked_history_unapplied_and_digest_bound(tmp_path):
    package = _package(tmp_path, payment=True)
    package["historical_debt_payment_evidence"][0]["disposition"] = "blocked"
    package["validation"]["blocked"] = 1
    service = CreditImportService(tmp_path / "financial-memory.sqlite3")
    with pytest.raises(ValueError, match="blocked or conflicting"):
        service.preview(json.dumps(package))

    preview = service.preview(json.dumps(package), "current_confirmed")
    details = service.preview_details(preview.id)
    assert details["import_scope"] == "current_confirmed"
    assert details["excluded_unapplied"]["historical_debt_payment_evidence"] == 1
    assert details["snapshots"][0]["closed"] is False
    assert details["unknown_values"] == [
        {
            "contract_id": "syn-contract-001",
            "field": "credit_limit",
            "source_ref": package["current_snapshots"][0]["snapshot"]["source_ref"],
        }
    ]
    service.confirm(preview.id, preview.digest)
    service.apply(preview.id, "current-only")

    with service.store._connect() as db:
        assert db.execute("SELECT count(*) FROM ef_credit_payment_evidence_v1").fetchone()[0] == 0
        stored = json.loads(
            db.execute("SELECT package_payload FROM ef_credit_import_v1").fetchone()[0]
        )
        scope = db.execute("SELECT import_scope FROM ef_credit_import_v1").fetchone()[0]
    assert stored["historical_debt_payment_evidence"][0]["disposition"] == "blocked"
    assert scope == "current_confirmed"


def test_read_only_registry_export_and_local_confirmation_fallback(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    _apply(CreditImportService(database), _package(tmp_path), "seed-for-export")
    registry_path = tmp_path / "registry.json"
    exported = export_registry_candidates(database, registry_path)
    assert exported[0].contract_id == "syn-contract-001"
    assert json.loads(registry_path.read_text(encoding="utf-8"))[0]["creditor_id"] == (
        "Synthetic lender"
    )

    package_path = tmp_path / "package.json"
    package = _package(
        tmp_path,
        contract_id="syn-contract-local",
        external_id="SYN-LOCAL-001",
        doc_sha="4" * 64,
    )
    package_path.write_text(json.dumps(package), encoding="utf-8")
    captured = []

    def answer(_prompt):
        details = json.loads(captured[-1])
        return "APPLY CREDIT " + details["digest"][:12]

    assert (
        run_local_confirmed_import(
            package_path, database, input_fn=answer, output_fn=captured.append
        )
        == "applied"
    )
    assert len(CreditImportService(database).store.import_history()) == 2


def test_credit_preview_confirm_apply_survive_independent_service_instances(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package_json = json.dumps(_package(tmp_path, doc_sha="8" * 64))
    process_a = CreditImportService(database)
    preview = process_a.preview(package_json)
    process_b = CreditImportService(database)
    assert process_b.preview_details(preview.id)["digest"] == preview.digest
    process_b.confirm(preview.id, preview.digest)
    process_c = CreditImportService(database)
    applied = process_c.apply(preview.id, "cross-process-credit")
    restarted = CreditImportService(database)
    assert restarted.apply(preview.id, "cross-process-credit") == applied
    assert len(restarted.store.import_history()) == 1


def test_credit_preview_confirm_apply_survive_process_restart_boundaries(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package_path = tmp_path / "synthetic-package.json"
    package_path.write_text(
        json.dumps(_package(tmp_path, doc_sha="b" * 64)), encoding="utf-8"
    )
    project = Path(__file__).resolve().parents[1]

    def run(script, *args):
        return subprocess.run(
            [sys.executable, "-c", script, str(database), str(package_path), *args],
            cwd=project,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    preview = json.loads(
        run(
            "import json,sys; from pathlib import Path; "
            "from easy_finance.services.credit_history.persistence import CreditImportService; "
            "p=CreditImportService(Path(sys.argv[1])).preview(Path(sys.argv[2]).read_text()); "
            "print(json.dumps({'id':p.id,'digest':p.digest}))"
        )
    )
    run(
        "import sys; from pathlib import Path; "
        "from easy_finance.services.credit_history.persistence import CreditImportService; "
        "CreditImportService(Path(sys.argv[1])).confirm(sys.argv[3],sys.argv[4])",
        preview["id"], preview["digest"],
    )
    apply_script = (
        "import sys; from pathlib import Path; "
        "from easy_finance.services.credit_history.persistence import CreditImportService; "
        "print(CreditImportService(Path(sys.argv[1])).apply(sys.argv[3], "
        "'process-credit-key').disposition)"
    )
    assert run(apply_script, preview["id"]) == "applied"
    assert run(apply_script, preview["id"]) == "applied"


def test_institution_filter_scope_is_explicit_and_does_not_guess_creditor_mapping(tmp_path):
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    _apply(
        CreditImportService(database.with_name("financial-memory.sqlite3")),
        _package(tmp_path, due=("2027-01-15", "300.00", "synthetic:due")),
        "filter-scope",
    )
    tools = create_mcp_server(database)._tool_manager._tools
    debts = tools["get_debts"].fn(institution_id=InstitutionId("tbank"))
    payments = tools["get_upcoming_payments"].fn(institution_id=InstitutionId("tbank"))
    assert debts.bank_collection_scope == "institution_id=tbank"
    assert debts.credit_history_collection_scope == (
        "all; no confirmed creditor-to-institution mapping"
    )
    assert payments.bank_collection_scope == "institution_id=tbank"
    assert payments.credit_history_collection_scope == (
        "all; no confirmed creditor-to-institution mapping"
    )
    assert len(payments.confirmed_credit_history) == 1
    assert payments.confirmed_credit_history[0].conflict is False


def test_synthetic_wizard_to_mcp_read_end_to_end(tmp_path):
    document_sha = "5" * 64
    report = DebtReport(
        document_sha,
        OBSERVED,
        (
            DebtContractObservation(
                "wizard-card",
                "Synthetic lender",
                date(2026, 11, 30),
                OBSERVED,
                "RUB",
                "RUB",
                D("1000.00"),
                D("800.00"),
                D("150.00"),
                D("50.00"),
                D("0.00"),
                None,
                None,
                None,
                False,
                None,
                "active",
                SourceReference(document_sha, "wizard-row", 1, 1),
            ),
        ),
        payments=(
            DebtPaymentObservation(
                "wizard-card",
                "wizard-payment-ambiguous",
                date(2026, 11, 15),
                "RUB",
                "RUB",
                D("25.00"),
                D("20.00"),
                D("5.00"),
                D("0.00"),
                SourceReference(document_sha, "wizard-history-row", 2, 1),
            ),
        ),
    )
    answers = iter(
        (
            "synthetic-reviewer",
            "",
            "Synthetic lender",
            "installment",
            "RUB",
            "SYN-WIZARD-001",
            "2026-11-30",
            "1000",
            "800",
            "150",
            "50",
            "0",
            "нет",
            "",
            "",
            "2027-01-15",
            "300",
            "да",
        )
    )
    manifest = run_review_wizard(
        report,
        (),
        input_fn=lambda _prompt: next(answers),
        output_fn=lambda _text: None,
        id_factory=lambda: "wizard-contract",
    )
    manifest_path = tmp_path / "wizard-manifest.json"
    write_review_manifest(manifest_path, manifest)
    package = build_preview_package(report, manifest_path)
    package["historical_debt_payment_evidence"][0]["disposition"] = "blocked"
    package["validation"]["blocked"] = 1
    database = tmp_path / "finance.sqlite3"
    SQLiteRepository(database)
    service = CreditImportService(database.with_name("financial-memory.sqlite3"))
    tools = create_mcp_server(database)._tool_manager._tools
    details = json.loads(
        tools["preview_credit_history_import"].fn(json.dumps(package), "current_confirmed")
    )
    preview_id = details["preview_id"]
    assert details["snapshots"][0]["closed"] is False
    assert details["confirmed_dues"][0]["total"] == "300"
    assert details["excluded_unapplied"]["historical_debt_payment_evidence"] == 1

    phrase = "APPLY CREDIT " + details["digest"][:12]

    class AcceptExactElicitation:
        async def elicit(self, prompt, _response_model):
            assert phrase in prompt
            return SimpleNamespace(action="accept", data=SimpleNamespace(decision=phrase))

    asyncio.run(tools["confirm_credit_history_import"].fn(preview_id, AcceptExactElicitation()))
    assert (
        json.loads(tools["apply_credit_history_import"].fn(preview_id, "wizard-end-to-end"))[
            "disposition"
        ]
        == "applied"
    )
    with service.store._connect() as db:
        assert db.execute("SELECT count(*) FROM ef_credit_payment_evidence_v1").fetchone()[0] == 0
        stored_package = json.loads(
            db.execute("SELECT package_payload FROM ef_credit_import_v1").fetchone()[0]
        )
    assert stored_package["historical_debt_payment_evidence"][0]["disposition"] == "blocked"

    debts = tools["get_debts"].fn()
    payments = tools["get_upcoming_payments"].fn()
    assert debts.credit_history_obligations[0].balance == D("1000.00")
    assert len(payments.confirmed_credit_history) == 1
    assert payments.confirmed_credit_history[0].amount == D("300")


def test_legacy_import_table_migrates_without_losing_history(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as db:
        db.execute(
            """CREATE TABLE ef_credit_import_v1(
            document_sha256 TEXT PRIMARY KEY, package_digest TEXT NOT NULL,
            applied_at TEXT NOT NULL, request_key TEXT NOT NULL UNIQUE,
            package_payload TEXT NOT NULL)"""
        )
        db.execute(
            "INSERT INTO ef_credit_import_v1 VALUES(?,?,?,?,?)",
            ("a" * 64, "b" * 64, "2026-12-01T00:00:00+00:00", "legacy-key", "{}"),
        )
    store = CreditImportService(database).store
    history = store.import_history()
    assert len(history) == 1
    assert history[0]["document_sha256"] == "a" * 64
    assert history[0]["import_scope"] == "all"


def test_legacy_source_keyed_due_migrates_to_economic_identity(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    service = CreditImportService(database)
    _apply(
        service,
        _package(tmp_path, due=("2027-01-15", "300.00", "legacy-source")),
        "legacy-due",
    )
    legacy_id = hashlib.sha256(b"syn-contract-001:2027-01-15:legacy-source").hexdigest()
    with service.store._connect() as db:
        row = db.execute("SELECT * FROM ef_credit_due_v1").fetchone()
        db.execute("DELETE FROM ef_credit_due_source_v1 WHERE due_id=?", (row["id"],))
        db.execute("UPDATE ef_credit_due_v1 SET id=? WHERE id=?", (legacy_id, row["id"]))
        db.execute(
            "INSERT INTO ef_credit_due_source_v1 VALUES(?,?,?)",
            (legacy_id, row["evidence_ref"], row["source_document"]),
        )

    migrated = CreditImportService(database).store.upcoming_dues(
        datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 2, 1, tzinfo=UTC)
    )
    assert len(migrated) == 1
    assert migrated[0]["id"] != legacy_id
    assert migrated[0]["evidence_refs"] == ["legacy-source"]


def test_preview_shows_all_snapshots_conflicts_scope_unknowns_and_rates(tmp_path):
    package = _package(
        tmp_path,
        rates=(("nominal_rate", "18.5", "percent", "synthetic:rate", "2026-10-01"),),
    )
    service = CreditImportService(tmp_path / "financial-memory.sqlite3")
    preview = service.preview(json.dumps(package))
    details = service.preview_details(preview.id)
    assert details["import_scope"] == "all"
    assert details["snapshot_changes"][0]["included"] is True
    assert details["snapshot_changes"][0]["snapshot"]["balance"]["principal"] == "800.00"
    assert details["rate_evidence"][0]["evidence_ref"] == "synthetic:rate"
    assert details["digest"] == preview.digest


def test_local_fallback_rejects_nonmatching_confirmation(tmp_path):
    database = tmp_path / "financial-memory.sqlite3"
    package_path = tmp_path / "package.json"
    package_path.write_text(json.dumps(_package(tmp_path)), encoding="utf-8")
    with pytest.raises(ValueError, match="confirmation did not match"):
        run_local_confirmed_import(
            package_path,
            database,
            input_fn=lambda _prompt: "yes",
            output_fn=lambda _text: None,
        )
    assert CreditImportService(database).store.import_history() == ()

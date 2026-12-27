"""Local JSON review workflow for Credistory contract mapping; never writes to SQLite."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import fields, is_dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from .credistory import (
    CredistoryAdapter,
    DebtReport,
    DebtScheduleObservation,
    SourceReference,
)
from .credit_import import (
    ContractMappingReview,
    EvidenceScalar,
    ImportDisposition,
    ManualFieldAssertion,
    MappingState,
    RegistryContractRef,
    build_import_preview,
)

SCHEMA = "easy-finance.credit-history-review.v1"
PREVIEW_SCHEMA = "easy-finance.credit-history-preview.v1"
_DEBT_TYPES = ("installment", "revolving", "personal", "other")


def _read_registry(path: Path | None) -> tuple[RegistryContractRef, ...]:
    if path is None:
        return ()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("Registry candidate file must contain a JSON array")
    return tuple(RegistryContractRef(**item) for item in data)


def export_registry_candidates(database: Path, output: Path) -> tuple[RegistryContractRef, ...]:
    """Export canonical contracts from an existing sidecar using a read-only connection."""
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "ef_credit_contract_v1" not in tables:
            raise ValueError("credit Registry is not present in the selected sidecar")
        rows = db.execute(
            "SELECT id, currency, creditor_id, kind FROM ef_credit_contract_v1 ORDER BY id"
        ).fetchall()
    candidates = tuple(
        RegistryContractRef(
            row["id"], row["currency"], row["kind"] == "revolving", row["creditor_id"], row["kind"]
        )
        for row in rows
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            [
                {
                    "contract_id": item.contract_id,
                    "currency": item.currency,
                    "revolving": item.revolving,
                    "creditor_id": item.creditor_id,
                    "debt_type": item.debt_type,
                }
                for item in candidates
            ],
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return candidates


def run_local_confirmed_import(
    package_path: Path,
    database: Path,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    import_scope: Literal["all", "current_confirmed"] = "all",
) -> str:
    """Explicit local fallback for clients without MCP elicitation support."""
    from .persistence import CreditImportService

    service = CreditImportService(database)
    preview = service.preview(package_path.read_text(encoding="utf-8"), import_scope)
    details = service.preview_details(preview.id)
    phrase = "APPLY CREDIT " + preview.digest[:12]
    output_fn(json.dumps(details, ensure_ascii=False, sort_keys=True, indent=2))
    if input_fn(f"Type exactly {phrase} to authorize this package: ") != phrase:
        raise ValueError("local credit-history confirmation did not match")
    service.confirm(preview.id, preview.digest)
    result = service.apply(preview.id, "local:" + uuid4().hex)
    return result.disposition


def review_template(
    report: DebtReport, registry: tuple[RegistryContractRef, ...]
) -> dict[str, Any]:
    refs = sorted(
        {item.source_contract_ref for item in report.contracts}
        | {item.source_contract_ref for item in report.history}
        | (
            {anchor.source_contract_ref for anchor in report.native_extraction.anchors}
            if report.native_extraction is not None
            else set()
        )
    )
    page_by_ref = _card_pages(report)
    return {
        "schema": SCHEMA,
        "document_sha256": report.document_sha256,
        "registry_candidates": [
            {
                "contract_id": item.contract_id,
                "currency": item.currency,
                "revolving": item.revolving,
                "creditor_id": item.creditor_id,
                "debt_type": item.debt_type,
            }
            for item in registry
        ],
        "cards": [
            {
                "source_contract_ref": ref,
                "page_number": page_by_ref.get(ref),
                "mapping": {
                    "state": "unreviewed",
                    "canonical_contract_id": None,
                    "evidence_ref": None,
                    "reviewed_by": None,
                    "reviewed_at": None,
                },
                "manual_fields": [],
            }
            for ref in refs
        ],
    }


def _card_pages(report: DebtReport) -> dict[str, int]:
    pages: dict[str, int] = {}
    if report.native_extraction is not None:
        pages.update(
            (anchor.source_contract_ref, anchor.page_number)
            for anchor in report.native_extraction.anchors
        )
    for row in report.contracts:
        pages.setdefault(row.source_contract_ref, row.provenance.page_number)
    for history_row in report.history:
        pages.setdefault(history_row.source_contract_ref, history_row.provenance.page_number)
    return pages


def run_review_wizard(
    report: DebtReport,
    registry: tuple[RegistryContractRef, ...],
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    id_factory: Callable[[], str] = lambda: str(uuid4()),
) -> dict[str, Any]:
    """Collect confirmations in a local terminal session; never touches persistence."""
    manifest = review_template(report, registry)
    reviewer = input_fn("Ваше имя для журнала подтверждения: ").strip()
    if not reviewer:
        raise ValueError("reviewer name is required")
    reviewed_at = datetime.now().astimezone().isoformat()
    created_contracts: list[dict[str, str | bool]] = []
    cards: list[dict[str, Any]] = []
    candidates = list(registry)

    def ask_date(prompt: str, *, optional: bool = False) -> date | None:
        while True:
            raw = input_fn(prompt).strip()
            if not raw and optional:
                return None
            try:
                return date.fromisoformat(raw)
            except ValueError:
                output_fn("Введите дату в формате ГГГГ-ММ-ДД.")

    def ask_amount(prompt: str, *, optional: bool = False) -> Decimal | None:
        while True:
            raw = input_fn(prompt).strip()
            if not raw and optional:
                return None
            try:
                value = Decimal(raw)
            except (ArithmeticError, ValueError):
                output_fn("Введите конечное неотрицательное число.")
                continue
            if value.is_finite() and value >= 0:
                return value
            output_fn("Введите конечное неотрицательное число.")

    def ask_currency() -> str:
        while True:
            value = input_fn("Валюта договора (например RUB): ").strip().upper()
            if len(value) == 3 and value.isascii() and value.isalpha():
                return value
            output_fn("Введите явный трёхбуквенный код валюты.")

    for ordinal, card in enumerate(manifest["cards"], start=1):
        source_ref = card["source_contract_ref"]
        page = card.get("page_number") or 1
        output_fn(f"Карточка {ordinal}: откройте страницу {page} отчёта.")
        contract_id: str | None = None
        currency: str | None = None
        revolving = False
        debt_type = ""
        registration: dict[str, str | bool] | None = None
        if candidates:
            for index, item in enumerate(candidates, start=1):
                creditor = item.creditor_id or "кредитор не указан"
                kind = item.debt_type or (
                    "revolving" if item.revolving else "тип требует проверки"
                )
                output_fn(f"{index}. {creditor} · {item.contract_id} · {kind} · {item.currency}")
            choice = input_fn("Номер договора, 0 — новый, Enter — пропустить: ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(candidates):
                selected = candidates[int(choice) - 1]
                if selected.creditor_id is None or selected.debt_type is None:
                    raise ValueError(
                        "Registry export must include confirmed creditor_id and debt_type"
                    )
                contract_id, currency, revolving = (
                    selected.contract_id,
                    selected.currency,
                    selected.revolving,
                )
                debt_type = selected.debt_type or ""
            elif choice != "0":
                cards.append(card)
                continue
        else:
            choice = (
                input_fn("Создать проект регистрации договора? Enter — да, n — пропустить: ")
                .strip()
                .casefold()
            )
            if choice == "n":
                cards.append(card)
                continue

        if contract_id is None:
            creditor_id = input_fn("ID или точное имя кредитора: ").strip()
            debt_type = (
                input_fn("Тип договора (installment/revolving/personal/other): ").strip().casefold()
            )
            if not creditor_id or debt_type not in _DEBT_TYPES:
                raise ValueError("creditor identity and a supported debt type are required")
            currency = ask_currency()
            draft_id = id_factory()
            contract_id = draft_id
            revolving = debt_type == "revolving"
            registration = {
                "contract_id": draft_id,
                "creditor_id": creditor_id,
                "debt_type": debt_type,
                "currency": currency,
                "source_contract_ref": source_ref,
                "confirmed": False,
                "evidence_ref": f"credistory-report:page-{page}",
                "reviewed_by": reviewer,
                "reviewed_at": reviewed_at,
            }
            created_contracts.append(registration)
            candidates.append(
                RegistryContractRef(
                    draft_id,
                    currency,
                    revolving,
                    creditor_id=creditor_id,
                    debt_type=debt_type,
                )
            )

        assert currency is not None
        external_id = input_fn(
            "Точный номер договора из отчёта (Enter, если отсутствует/замаскирован): "
        ).strip() or None
        effective = ask_date("Дата актуальности текущего долга (ГГГГ-ММ-ДД): ")
        total = ask_amount("Общая текущая задолженность: ")
        assert effective is not None and total is not None
        principal = ask_amount("Основной долг (Enter, если неизвестен): ", optional=True)
        interest = ask_amount("Проценты (Enter, если неизвестны): ", optional=True)
        other = ask_amount("Прочее (Enter, если неизвестно): ", optional=True)
        overdue = ask_amount("Просрочено (Enter, если неизвестно): ", optional=True)
        closed_text = input_fn("Договор закрыт? (да/нет): ").strip().casefold()
        if closed_text not in {"да", "нет"}:
            raise ValueError("closed state must be explicitly 'да' or 'нет'")
        credit_limit = (
            ask_amount("Кредитный лимит (Enter, если не указан): ", optional=True)
            if revolving
            else None
        )
        limit_effective = (
            ask_date("Дата актуальности лимита (ГГГГ-ММ-ДД): ")
            if credit_limit is not None
            else None
        )
        nominal_rate = ask_amount(
            "Номинальная годовая ставка в процентах (Enter, если неизвестна): ", optional=True
        )
        nominal_rate_effective = (
            ask_date("Дата актуальности номинальной ставки (ГГГГ-ММ-ДД): ")
            if nominal_rate is not None
            else None
        )
        effective_cost = ask_amount("ПСК в процентах (Enter, если неизвестна): ", optional=True)
        effective_cost_effective = (
            ask_date("Дата актуальности ПСК (ГГГГ-ММ-ДД): ")
            if effective_cost is not None
            else None
        )
        due_date = ask_date("Дата ближайшего платежа (Enter, если не указан): ", optional=True)
        due_total = ask_amount("Сумма ближайшего платежа: ") if due_date is not None else None
        confirmed = (
            input_fn("Подтвердить введённые данные этой карточки? (да/нет): ").strip().casefold()
            == "да"
        )

        evidence_ref = f"credistory-report:page-{page}"
        review_time = reviewed_at if confirmed else None
        card["mapping"] = {
            "state": "confirmed" if confirmed else "unreviewed",
            "canonical_contract_id": contract_id if confirmed else None,
            "source_external_id": external_id,
            "evidence_ref": evidence_ref if confirmed else None,
            "reviewed_by": reviewer if confirmed else None,
            "reviewed_at": review_time,
        }
        if registration is not None:
            registration["confirmed"] = confirmed
        manual_values: list[tuple[str, object, str | None, date]] = [
            ("currency", currency, None, effective),
            ("effective_date", effective.isoformat(), None, effective),
            ("balance_total", str(total), currency, effective),
        ]
        for field_name, value in (
            ("principal", principal),
            ("interest", interest),
            ("other", other),
            ("overdue", overdue),
        ):
            if value is not None:
                manual_values.append((field_name, str(value), currency, effective))
        if credit_limit is not None and limit_effective is not None:
            manual_values.append(("credit_limit", str(credit_limit), currency, limit_effective))
        if nominal_rate is not None and nominal_rate_effective is not None:
            manual_values.append(
                ("nominal_rate", str(nominal_rate), "percent", nominal_rate_effective)
            )
        if effective_cost is not None and effective_cost_effective is not None:
            manual_values.append(
                ("effective_cost", str(effective_cost), "percent", effective_cost_effective)
            )
        manual_values.append(("closed", closed_text == "да", None, effective))
        card["manual_fields"] = [
            {
                "field": field_name,
                "value": value,
                "unit": unit,
                "source_ref": evidence_ref,
                "effective_date": field_effective.isoformat(),
                "confirmed": confirmed,
                "reviewed_by": reviewer if confirmed else None,
            }
            for field_name, value, unit, field_effective in manual_values
        ]
        card["manual_schedules"] = (
            [
                {
                    "due_on": due_date.isoformat(),
                    "total": str(due_total),
                    "currency": currency,
                    "source_ref": evidence_ref,
                    "confirmed": confirmed,
                }
            ]
            if due_date is not None and due_total is not None
            else []
        )
        cards.append(card)

    manifest["cards"] = cards
    manifest["contract_registrations"] = created_contracts
    manifest["registry_candidates"] = [
        {
            "contract_id": item.contract_id,
            "currency": item.currency,
            "revolving": item.revolving,
            "creditor_id": item.creditor_id,
            "debt_type": item.debt_type,
        }
        for item in candidates
    ]
    return manifest


def write_review_template(
    path: Path, report: DebtReport, registry: tuple[RegistryContractRef, ...] = ()
) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(review_template(report, registry), ensure_ascii=False, indent=2))
        stream.write("\n")


def write_review_manifest(path: Path, manifest: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(manifest, ensure_ascii=False, indent=2))
        stream.write("\n")


def read_review_manifest(
    path: Path, expected_document_sha256: str
) -> tuple[
    tuple[ContractMappingReview, ...],
    tuple[ManualFieldAssertion, ...],
    tuple[RegistryContractRef, ...],
]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != SCHEMA:
        raise ValueError("unsupported review manifest schema")
    if data.get("document_sha256") != expected_document_sha256:
        raise ValueError("review manifest belongs to a different PDF")
    registry = tuple(RegistryContractRef(**item) for item in data["registry_candidates"])
    reviews: list[ContractMappingReview] = []
    assertions: list[ManualFieldAssertion] = []
    for card in data["cards"]:
        source_ref = card["source_contract_ref"]
        decision = card["mapping"]
        reviewed_at = decision.get("reviewed_at")
        reviews.append(
            ContractMappingReview(
                source_ref,
                decision.get("canonical_contract_id"),
                MappingState(decision["state"]),
                decision.get("evidence_ref"),
                decision.get("reviewed_by"),
                datetime.fromisoformat(reviewed_at) if reviewed_at else None,
                decision.get("source_external_id"),
            )
        )
        for field in card.get("manual_fields", []):
            value: EvidenceScalar = field["value"]
            name = field["field"]
            if name in {
                "balance_total",
                "principal",
                "interest",
                "other",
                "overdue",
                "credit_limit",
                "nominal_rate",
                "effective_cost",
            }:
                value = Decimal(str(value))
            elif name in {"effective_date", "contract_start_date"}:
                value = date.fromisoformat(str(value))
            elif name == "closed":
                if type(value) is not bool:
                    raise ValueError("closed assertion value must be JSON boolean")
            assertions.append(
                ManualFieldAssertion(
                    source_ref,
                    name,
                    value,
                    field["source_ref"],
                    date.fromisoformat(field["effective_date"]),
                    field["confirmed"],
                    field.get("unit"),
                    field.get("reviewed_by"),
                )
            )
    return tuple(reviews), tuple(assertions), registry


def _json_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _json_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def build_preview_package(report: DebtReport, manifest_path: Path) -> dict[str, Any]:
    reviews, assertions, registry = read_review_manifest(manifest_path, report.document_sha256)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schedule_rows: list[DebtScheduleObservation] = []
    for card in manifest.get("cards", []):
        if card.get("mapping", {}).get("state") != "confirmed":
            continue
        source_ref = card["source_contract_ref"]
        page = card.get("page_number") or 1
        for ordinal, row in enumerate(card.get("manual_schedules", []), start=1):
            if not row.get("confirmed"):
                continue
            schedule_ref = f"review:{report.document_sha256}:{source_ref}:{row['due_on']}:{ordinal}"
            provenance = SourceReference(report.document_sha256, schedule_ref, page, ordinal)
            schedule_rows.append(
                DebtScheduleObservation(
                    source_ref,
                    schedule_ref,
                    date.fromisoformat(row["due_on"]),
                    row["currency"],
                    row["currency"],
                    Decimal(row["total"]),
                    None,
                    None,
                    None,
                    provenance,
                    (("manual_confirmation", "confirmed"),),
                )
            )
    preview_report = replace(report, schedules=(*report.schedules, *schedule_rows))
    preview = build_import_preview(preview_report, reviews, registry, manual_assertions=assertions)
    counts = {
        state.value: sum(item.disposition is state for item in preview.snapshots)
        + sum(item.disposition is state for item in preview.history_snapshots)
        + sum(item.disposition is state for item in preview.payments)
        + sum(item.disposition is state for item in preview.schedules)
        for state in ImportDisposition
    }
    confirmed_due = [
        {
            "source_contract_ref": card["source_contract_ref"],
            "contract_id": card["mapping"]["canonical_contract_id"],
            "due_on": row["due_on"],
            "total": row["total"],
            "currency": row["currency"],
            "source_ref": row["source_ref"],
            "user_confirmed": True,
            "record_kind": "recurring_due_candidate",
        }
        for card in manifest.get("cards", [])
        if card.get("mapping", {}).get("state") == "confirmed"
        for row in card.get("manual_schedules", [])
        if row.get("confirmed")
    ]
    package = {
        "schema": PREVIEW_SCHEMA,
        "applied": False,
        "document_identity": {"sha256": report.document_sha256},
        "review_manifest_schema": manifest.get("schema"),
        "contract_registration_drafts": manifest.get("contract_registrations", []),
        "contract_mappings": [
            {
                "source_contract_ref": item.source_contract_ref,
                "canonical_contract_id": item.canonical_contract_id,
                "source_external_id": item.source_external_id,
                "state": item.state.value,
                "evidence_ref": item.evidence_ref,
                "reviewed_by": item.reviewed_by,
                "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
                "registry_contract": _json_value(
                    next(
                        (
                            candidate
                            for candidate in registry
                            if candidate.contract_id == item.canonical_contract_id
                        ),
                        None,
                    )
                ),
            }
            for item in reviews
        ],
        "contract_alias_drafts": [
            _json_value(item.alias) for item in preview.snapshots if item.alias is not None
        ],
        "current_snapshots": _json_value(preview.snapshots),
        "historical_snapshots": _json_value(preview.history_snapshots),
        "historical_debt_payment_evidence": _json_value(preview.payments),
        "schedule_evidence": _json_value(preview.schedules),
        "upcoming_payment_candidates": confirmed_due,
        "debt_terms_evidence": [
            {**_json_value(assertion), "observed_date": report.observed_date.isoformat()}
            for assertion in assertions
            if assertion.field in {"nominal_rate", "effective_cost"}
        ],
        "source_diagnostics": _json_value(preview.source_diagnostics),
        "section_assessments": _json_value(preview.section_assessments),
        "items": len(preview.snapshots)
        + len(preview.history_snapshots)
        + len(preview.payments)
        + len(preview.schedules),
        "dispositions": counts,
        "history_snapshot_items": len(preview.history_snapshots),
        "upcoming_payment_candidate_count": len(confirmed_due),
        "diagnostic_count": len(preview.source_diagnostics),
        "validation": {
            "dispositions": counts,
            "importable_without_review": counts[ImportDisposition.READY.value],
            "blocked": counts[ImportDisposition.BLOCKED.value],
            "conflicts": counts[ImportDisposition.CONFLICT.value],
            "already_imported": counts[ImportDisposition.ALREADY_IMPORTED.value],
            "applied": False,
        },
        "idempotency": {
            "keys_are_included_per_draft": True,
            "external_registry_state_supplied": False,
            "integrator_must_check_existing_aliases_and_import_records": True,
        },
    }
    return package


def write_preview_package(path: Path, package: dict[str, Any]) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(package, ensure_ascii=False, indent=2))
        stream.write("\n")


def _preview_summary(report: DebtReport, manifest_path: Path) -> dict[str, object]:
    package = build_preview_package(report, manifest_path)
    return {
        key: package[key]
        for key in (
            "schema",
            "applied",
            "items",
            "dispositions",
            "history_snapshot_items",
            "contract_registration_drafts",
            "upcoming_payment_candidate_count",
            "diagnostic_count",
        )
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Local Credistory review and read-only import preview"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    template = commands.add_parser(
        "template", help="export a JSON contract-mapping review template"
    )
    template.add_argument("--pdf", type=Path, required=True)
    template.add_argument("--output", type=Path, required=True)
    template.add_argument("--registry", type=Path)
    wizard = commands.add_parser(
        "wizard", help="guided local contract and current-debt confirmation"
    )
    wizard.add_argument("--pdf", type=Path, required=True)
    wizard.add_argument("--output", type=Path, required=True)
    wizard.add_argument("--registry", type=Path)
    preview = commands.add_parser(
        "preview", help="validate a reviewed JSON manifest without applying"
    )
    preview.add_argument("--pdf", type=Path, required=True)
    preview.add_argument("--review", type=Path, required=True)
    preview.add_argument("--output", type=Path, required=True)
    export = commands.add_parser(
        "export-registry", help="read the existing sidecar Registry into a Wizard JSON file"
    )
    export.add_argument("--database", type=Path, required=True)
    export.add_argument("--output", type=Path, required=True)
    local_apply = commands.add_parser(
        "apply-local", help="preview and explicitly confirm a package in this local terminal"
    )
    local_apply.add_argument("--package", type=Path, required=True)
    local_apply.add_argument("--database", type=Path, required=True)
    local_apply.add_argument(
        "--scope", choices=("all", "current_confirmed"), default="all"
    )
    args = parser.parse_args()
    if args.command == "export-registry":
        export_registry_candidates(args.database, args.output)
        return
    if args.command == "apply-local":
        result = run_local_confirmed_import(
            args.package, args.database, import_scope=args.scope
        )
        print(json.dumps({"disposition": result}, ensure_ascii=False))
        return
    report = CredistoryAdapter().parse(args.pdf)
    if args.command == "template":
        write_review_template(args.output, report, _read_registry(args.registry))
    elif args.command == "wizard":
        manifest = run_review_wizard(report, _read_registry(args.registry))
        write_review_manifest(args.output, manifest)
        print(json.dumps(_preview_summary(report, args.output), ensure_ascii=False, indent=2))
    else:
        write_preview_package(args.output, build_preview_package(report, args.review))


if __name__ == "__main__":
    main()

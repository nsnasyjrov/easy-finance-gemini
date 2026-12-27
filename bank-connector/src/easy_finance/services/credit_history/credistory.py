"""Local Credistory/OKB report parser; emits debt evidence, never transactions."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pdfplumber

from .native_pdf import NativePdfExtraction, extract_native_pdf
from .section_parsers import SectionAssessment, assess_sections

MAX_PDF_BYTES = 50 * 1024 * 1024
_DATE = re.compile(r"^(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})$")
_RUSSIAN_DATE = re.compile(r"^(\d{1,2})\s+([а-яё.]+)\s+(\d{4})(?:\s*г\.?)?$", re.IGNORECASE)
_NUMBER = re.compile(r"^-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,6})?$")
_PERCENT = re.compile(r"^(.+?)\s*%$")
_DATE_IN_TEXT = re.compile(r"(?<!\d)(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})(?!\d)")
_REPORT_MARKER = re.compile(r"(?:отч[её]т\s+окб|кредитн\w*\s+(?:отч[её]т|истори))", re.IGNORECASE)
_REPORT_DATE_LABELS = {
    "дата формирования отчета",
    "дата формирования отчёта",
    "отчет сформирован",
    "отчёт сформирован",
}
_CONTRACT_LABELS = {"договор", "номер договора", "идентификатор договора", "номер сделки"}
_FIELD_ALIASES = {
    "кредитор": "creditor",
    "кредитная организация": "creditor",
    "дата начала договора": "contract_start_date",
    "дата открытия договора": "contract_start_date",
    "дата состояния задолженности": "effective_date",
    "дата актуальности задолженности": "effective_date",
    "дата отчета по договору": "effective_date",
    "валюта": "currency",
    "общая задолженность": "balance_total",
    "сумма задолженности": "balance_total",
    "текущая задолженность": "balance_total",
    "основной долг": "principal",
    "основная задолженность": "principal",
    "проценты": "interest",
    "начисленные проценты": "interest",
    "иные требования": "other",
    "прочая задолженность": "other",
    "просроченная задолженность": "overdue",
    "сумма просроченной задолженности": "overdue",
    "кредитный лимит": "credit_limit",
    "лимит кредитования": "credit_limit",
    "ставка годовых": "nominal_rate",
    "процентная ставка": "nominal_rate",
    "пск": "effective_cost",
    "полная стоимость кредита": "effective_cost",
    "статус договора": "status",
    "состояние договора": "status",
}
_HISTORY_LABELS = {
    "история задолженности",
    "состояние задолженности",
    "сведения о задолженности",
    "история долга",
}
_PAYMENT_LABELS = {"платеж", "платёж", "факт платежа", "фактический платеж", "фактический платёж"}
_SCHEDULE_LABELS = {
    "плановый платеж",
    "плановый платёж",
    "график платежей",
    "график платежей по договору",
}
_OPTIONAL_MONEY = {"principal", "interest", "other", "overdue", "credit_limit"}
_NULL_VALUES = {"", "—", "–", "-", "нет данных", "не указано", "неизвестно", "н/д"}
_RUSSIAN_MONTH_NUMBERS = {
    month: number
    for number, forms in enumerate(
        (
            ("января", "январь", "янв"),
            ("февраля", "февраль", "фев"),
            ("марта", "март", "мар"),
            ("апреля", "апрель", "апр"),
            ("мая", "май"),
            ("июня", "июнь", "июн"),
            ("июля", "июль", "июл"),
            ("августа", "август", "авг"),
            ("сентября", "сентябрь", "сен"),
            ("октября", "октябрь", "окт"),
            ("ноября", "ноябрь", "ноя"),
            ("декабря", "декабрь", "дек"),
        ),
        start=1,
    )
    for month in forms
}


@dataclass(frozen=True, slots=True)
class SourceReference:
    document_sha256: str
    source_record_id: str
    page_number: int
    row_number: int
    duplicate_ordinal: int = 0


@dataclass(frozen=True, slots=True)
class AdapterIssue:
    code: str
    severity: str
    provenance: SourceReference | None = None


@dataclass(frozen=True, slots=True)
class DebtContractObservation:
    source_contract_ref: str
    creditor: str
    effective_date: date
    observed_date: date
    source_currency: str
    currency: str
    balance_total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None
    overdue: Decimal | None
    credit_limit: Decimal | None
    nominal_rate: Decimal | None
    effective_cost: Decimal | None
    closed: bool | None
    contract_start_date: date | None
    source_status: str | None
    provenance: SourceReference
    source_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class DebtHistoryObservation:
    source_contract_ref: str
    effective_date: date
    source_currency: str
    currency: str
    balance_total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None
    overdue: Decimal | None
    provenance: SourceReference
    source_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class DebtPaymentObservation:
    source_contract_ref: str
    source_event_ref: str
    paid_on: date
    source_currency: str
    currency: str
    total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None
    provenance: SourceReference
    source_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class DebtScheduleObservation:
    source_contract_ref: str
    source_schedule_ref: str
    due_on: date
    source_currency: str
    currency: str
    total: Decimal
    principal: Decimal | None
    interest: Decimal | None
    other: Decimal | None
    provenance: SourceReference
    source_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class StatementControl:
    kind: str
    currency: str
    amount: Decimal
    provenance: SourceReference


@dataclass(frozen=True, slots=True)
class DebtReport:
    document_sha256: str
    observed_date: date
    contracts: tuple[DebtContractObservation, ...]
    history: tuple[DebtHistoryObservation, ...] = ()
    payments: tuple[DebtPaymentObservation, ...] = ()
    schedules: tuple[DebtScheduleObservation, ...] = ()
    controls: tuple[StatementControl, ...] = ()
    issues: tuple[AdapterIssue, ...] = ()
    native_extraction: NativePdfExtraction | None = None
    section_assessments: tuple[SectionAssessment, ...] = ()


@dataclass(slots=True)
class _Contract:
    source_ref: str
    provenance: SourceReference
    values: dict[str, str] = field(default_factory=dict)
    source_fields: list[tuple[str, str]] = field(default_factory=list)
    history: list[DebtHistoryObservation] = field(default_factory=list)
    payments: list[DebtPaymentObservation] = field(default_factory=list)
    schedules: list[DebtScheduleObservation] = field(default_factory=list)


def _label(value: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", value).casefold().replace("ё", "е").split()
    ).rstrip(":")


def _date(value: str) -> date:
    text = value.strip()
    localized = _RUSSIAN_DATE.fullmatch(text)
    if localized:
        day, month, year = localized.groups()
        month_number = _RUSSIAN_MONTH_NUMBERS.get(month.rstrip("."))
        if month_number is None:
            raise ValueError("unsupported date")
        return date(int(year), month_number, int(day))
    if not _DATE.fullmatch(text):
        raise ValueError("unsupported date")
    if "-" in text:
        return date.fromisoformat(text)
    day, month, year = (int(part) for part in text.split("."))
    return date(year, month, day)


def _number(value: str) -> Decimal:
    text = value.strip().replace("\u00a0", " ").replace("\u202f", " ")
    if not _NUMBER.fullmatch(text):
        raise ValueError("unsupported numeric value")
    try:
        return Decimal(text.replace(" ", "").replace(",", "."))
    except InvalidOperation as error:
        raise ValueError("unsupported numeric value") from error


def _money(value: str) -> Decimal:
    amount = _number(value)
    exponent = amount.as_tuple().exponent
    if not isinstance(exponent, int) or exponent < -2 or amount < 0:
        raise ValueError("invalid monetary value")
    return amount


def _rate(value: str) -> Decimal:
    match = _PERCENT.fullmatch(value.strip())
    if not match:
        raise ValueError("explicit percent sign is required")
    rate = _number(match.group(1)) / Decimal("100")
    if rate < 0:
        raise ValueError("negative rate")
    return rate


def _currency(value: str) -> str:
    source = value.strip().upper()
    normalized = "RUB" if source == "RUR" else source
    if not re.fullmatch(r"[A-Z]{3}", normalized):
        raise ValueError("explicit currency required")
    return normalized


def _ref(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def _provenance(
    document_sha256: str, kind: str, page: int, row: int, duplicate: int = 0
) -> SourceReference:
    return SourceReference(
        document_sha256, f"{kind}-{_ref(str(page), str(row), str(duplicate))}", page, row, duplicate
    )


def _split_line(line: str) -> tuple[str, list[str]]:
    if "|" in line:
        parts = [part.strip() for part in line.split("|")]
        return _label(parts[0]), parts[1:]
    if ":" in line:
        head, value = line.split(":", 1)
        return _label(head), [value.strip()]
    normalized = _label(line)
    candidates = sorted(
        {
            _label(candidate)
            for candidate in (
                set(_FIELD_ALIASES)
                | _REPORT_DATE_LABELS
                | _CONTRACT_LABELS
                | _HISTORY_LABELS
                | _PAYMENT_LABELS
                | _SCHEDULE_LABELS
                | {"дата"}
            )
        },
        key=len,
        reverse=True,
    )
    for candidate in candidates:
        if normalized.startswith(candidate + " "):
            return candidate, [line[len(candidate) :].strip()]
    return normalized, []


def _components(columns: Sequence[str]) -> tuple[dict[str, str], list[tuple[str, str]]]:
    values: dict[str, str] = {}
    source_fields: list[tuple[str, str]] = []
    for component in columns:
        key, separator, value = component.partition("=")
        if not separator or key.strip() not in {"principal", "interest", "other", "overdue"}:
            raise ValueError("unsupported allocation component")
        name = key.strip()
        if name in values:
            raise ValueError("duplicate allocation component")
        values[name] = value.strip()
        source_fields.append((f"source_{name}", value.strip()))
    return values, source_fields


def parse_credistory_pages(
    pages: Sequence[str],
    *,
    document_sha256: str | None = None,
    allow_empty_contracts: bool = False,
) -> DebtReport:
    """Parse labeled report text. Unknown fields fail closed; missing facts stay unknown."""
    if document_sha256 is None:
        document_sha256 = hashlib.sha256("\n\f\n".join(pages).encode()).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", document_sha256):
        raise ValueError("document SHA-256 is required")
    if not _REPORT_MARKER.search("\n".join(pages)):
        raise ValueError("unsupported Credistory report layout")

    observed_dates: set[date] = set()
    for page_number, page in enumerate(pages, start=1):
        for line in page.splitlines():
            key, values = _split_line(line.strip())
            if key in _REPORT_DATE_LABELS and values:
                try:
                    observed_dates.add(_date(values[0]))
                except ValueError:
                    raise ValueError("invalid Credistory report date") from None
            elif page_number == 1 and key == "дата" and values:
                # The actual cover page labels the single report date simply as "Дата".
                date_match = _DATE_IN_TEXT.search(values[0])
                if date_match:
                    observed_dates.add(_date(date_match.group(0)))
    if not observed_dates and pages:
        # Some text extractors place the cover-page date on a line after its label.
        cover = pages[0]
        if _REPORT_MARKER.search(cover):
            cover_dates = _DATE_IN_TEXT.findall(cover)
            if len(cover_dates) == 1 and re.search(r"\bдата\b", cover, re.IGNORECASE):
                observed_dates.add(_date(cover_dates[0]))
    if len(observed_dates) != 1:
        raise ValueError("one unambiguous Credistory report date is required")
    observed_date = next(iter(observed_dates))

    contracts: list[DebtContractObservation] = []
    histories: list[DebtHistoryObservation] = []
    payments: list[DebtPaymentObservation] = []
    schedules: list[DebtScheduleObservation] = []
    controls: list[StatementControl] = []
    issues: list[AdapterIssue] = []
    seen_refs: set[str] = set()
    current: _Contract | None = None

    def finish() -> None:
        nonlocal current
        if current is None:
            return
        values = current.values
        required = ("creditor", "effective_date", "currency", "balance_total")
        if any(not values.get(key) for key in required):
            issues.append(AdapterIssue("incomplete_contract", "error", current.provenance))
            current = None
            return
        try:
            source_currency = values["currency"]
            currency = _currency(source_currency)
            effective_date = _date(values["effective_date"])
            if effective_date > observed_date:
                raise ValueError("contract effective date follows report date")
            parsed: dict[str, Decimal | None] = {}
            for name in ("principal", "interest", "other", "overdue", "credit_limit"):
                raw = values.get(name)
                if raw is None or _label(raw) in {
                    "",
                    "—",
                    "–",
                    "-",
                    "нет данных",
                    "не указано",
                    "н/д",
                }:
                    parsed[name] = None
                    continue
                try:
                    parsed[name] = _money(raw)
                except ValueError:
                    issues.append(
                        AdapterIssue("invalid_contract_component", "error", current.provenance)
                    )
                    parsed[name] = None
            rates: dict[str, Decimal | None] = {}
            for name in ("nominal_rate", "effective_cost"):
                raw = values.get(name)
                if raw is None or _label(raw) in {
                    "",
                    "—",
                    "–",
                    "-",
                    "нет данных",
                    "не указано",
                    "н/д",
                }:
                    rates[name] = None
                    continue
                try:
                    rates[name] = _rate(raw)
                except ValueError:
                    issues.append(
                        AdapterIssue("invalid_contract_rate", "error", current.provenance)
                    )
                    rates[name] = None
            raw_status = values.get("status")
            status = _label(raw_status or "")
            if status in {"закрыт", "погашен", "исполнен", "прекращен", "прекращенный"}:
                closed: bool | None = True
            elif status in {"действует", "активен", "активный", "обслуживается", "открыт"}:
                closed = False
            else:
                closed = None
                if raw_status:
                    issues.append(
                        AdapterIssue("unrecognized_contract_status", "warning", current.provenance)
                    )
            contracts.append(
                DebtContractObservation(
                    current.source_ref,
                    values["creditor"],
                    effective_date,
                    observed_date,
                    source_currency,
                    currency,
                    _money(values["balance_total"]),
                    parsed["principal"],
                    parsed["interest"],
                    parsed["other"],
                    parsed["overdue"],
                    parsed["credit_limit"],
                    rates["nominal_rate"],
                    rates["effective_cost"],
                    closed,
                    _date(values["contract_start_date"])
                    if values.get("contract_start_date")
                    else None,
                    raw_status,
                    current.provenance,
                    tuple(current.source_fields),
                )
            )
            histories.extend(current.history)
            payments.extend(current.payments)
            schedules.extend(current.schedules)
        except (ValueError, ArithmeticError):
            issues.append(AdapterIssue("invalid_contract", "error", current.provenance))
        current = None

    for page_number, page in enumerate(pages, start=1):
        for row_number, raw_line in enumerate(page.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            key, columns = _split_line(line)
            if key in _REPORT_DATE_LABELS or key in {
                "кредитная история окб",
                "отчет окб",
                "отчет",
                "кредитный отчет",
                "кредитный отчет окб",
                "сведения о договоре",
                "информация о договоре",
            }:
                continue
            if key in _CONTRACT_LABELS and len(columns) == 1 and ("|" in line or ":" in line):
                finish()
                source_ref = columns[0].strip()
                if not source_ref or _label(source_ref) in _NULL_VALUES:
                    issues.append(AdapterIssue("missing_contract_reference", "error"))
                    current = None
                    continue
                if source_ref in seen_refs:
                    raise ValueError("duplicate source contract reference")
                seen_refs.add(source_ref)
                current = _Contract(
                    source_ref, _provenance(document_sha256, "contract", page_number, row_number)
                )
                continue
            if key in _HISTORY_LABELS:
                if current is None:
                    issues.append(AdapterIssue("history_without_contract", "error"))
                    continue
                try:
                    if len(columns) < 2:
                        raise ValueError("incomplete history row")
                    effective_date, total_text = columns[:2]
                    if len(columns) >= 3 and re.fullmatch(r"[A-Za-z]{3}", columns[2].strip()):
                        source_currency, components_columns = columns[2], columns[3:]
                    else:
                        source_currency, components_columns = (
                            current.values.get("currency", ""),
                            columns[2:],
                        )
                    components, source_fields = _components(components_columns)
                    currency = _currency(source_currency)
                    ordinal = sum(
                        h.effective_date == _date(effective_date) for h in current.history
                    )
                    provenance = _provenance(
                        document_sha256, "history", page_number, row_number, ordinal
                    )
                    component_amounts = {
                        name: _money(components[name]) if name in components else None
                        for name in ("principal", "interest", "other", "overdue")
                    }
                    current.history.append(
                        DebtHistoryObservation(
                            current.source_ref,
                            _date(effective_date),
                            source_currency,
                            currency,
                            _money(total_text),
                            component_amounts["principal"],
                            component_amounts["interest"],
                            component_amounts["other"],
                            component_amounts["overdue"],
                            provenance,
                            tuple(
                                [
                                    ("source_effective_date", effective_date),
                                    ("source_total", total_text),
                                    *source_fields,
                                ]
                            ),
                        )
                    )
                except (ValueError, ArithmeticError):
                    issues.append(
                        AdapterIssue(
                            "invalid_history_row",
                            "error",
                            _provenance(document_sha256, "row", page_number, row_number),
                        )
                    )
                continue
            if key in _PAYMENT_LABELS | _SCHEDULE_LABELS:
                if current is None:
                    issues.append(AdapterIssue("payment_without_contract", "error"))
                    continue
                try:
                    if len(columns) < 4:
                        raise ValueError("incomplete payment row")
                    source_ref, date_text, total_text, source_currency = columns[:4]
                    components, source_fields = _components(columns[4:])
                    currency = _currency(source_currency)
                    is_schedule = key in _SCHEDULE_LABELS
                    event_date = _date(date_text)
                    if not is_schedule and event_date > observed_date:
                        raise ValueError("payment date follows report date")
                    if is_schedule:
                        duplicate = sum(
                            row.source_schedule_ref == source_ref for row in current.schedules
                        )
                    else:
                        duplicate = sum(
                            row.source_event_ref == source_ref for row in current.payments
                        )
                    provenance = _provenance(
                        document_sha256, "payment", page_number, row_number, duplicate
                    )
                    allocation = {
                        name: _money(components[name]) if name in components else None
                        for name in ("principal", "interest", "other")
                    }
                    source_fields = [
                        ("source_total", total_text),
                        ("source_currency", source_currency),
                        *source_fields,
                    ]
                    if is_schedule:
                        current.schedules.append(
                            DebtScheduleObservation(
                                current.source_ref,
                                source_ref or provenance.source_record_id,
                                event_date,
                                source_currency,
                                currency,
                                _money(total_text),
                                allocation["principal"],
                                allocation["interest"],
                                allocation["other"],
                                provenance,
                                tuple(source_fields),
                            )
                        )
                    else:
                        current.payments.append(
                            DebtPaymentObservation(
                                current.source_ref,
                                source_ref or provenance.source_record_id,
                                event_date,
                                source_currency,
                                currency,
                                _money(total_text),
                                allocation["principal"],
                                allocation["interest"],
                                allocation["other"],
                                provenance,
                                tuple(source_fields),
                            )
                        )
                    if duplicate:
                        issues.append(
                            AdapterIssue("repeated_payment_reference", "warning", provenance)
                        )
                except (ValueError, ArithmeticError):
                    issues.append(
                        AdapterIssue(
                            "invalid_payment_row",
                            "error",
                            _provenance(document_sha256, "row", page_number, row_number),
                        )
                    )
                continue
            if key == "итого задолженность по отчету" and len(columns) == 2:
                try:
                    controls.append(
                        StatementControl(
                            "report_total",
                            _currency(columns[0]),
                            _money(columns[1]),
                            _provenance(document_sha256, "control", page_number, row_number),
                        )
                    )
                except ValueError:
                    issues.append(AdapterIssue("invalid_report_total", "error"))
                continue
            mapped = _FIELD_ALIASES.get(key)
            if mapped and current is not None and len(columns) == 1:
                value = columns[0].strip()
                if mapped in current.values:
                    raise ValueError(f"duplicate Credistory contract field: {mapped}")
                current.values[mapped] = value
                current.source_fields.append((f"source_{mapped}", value))
            elif "|" in line and key not in {"сведения о договоре", "информация о договоре"}:
                raise ValueError("unsupported Credistory report field")

    finish()
    if not contracts and not allow_empty_contracts:
        raise ValueError("Credistory report contains no complete contracts")
    for control in controls:
        total = sum(
            (
                contract.balance_total
                for contract in contracts
                if contract.currency == control.currency
            ),
            Decimal("0"),
        )
        if total != control.amount:
            issues.append(AdapterIssue("report_total_mismatch", "warning", control.provenance))
    if not contracts:
        issues.append(AdapterIssue("no_complete_contracts", "error"))
    return DebtReport(
        document_sha256,
        observed_date,
        tuple(contracts),
        tuple(histories),
        tuple(payments),
        tuple(schedules),
        tuple(controls),
        tuple(issues),
    )


def read_pdf_pages(path: Path) -> tuple[str, ...]:
    with pdfplumber.open(path) as pdf:
        return tuple(page.extract_text() or "" for page in pdf.pages)


def _native_history_observations(
    extraction: NativePdfExtraction, document_sha256: str
) -> tuple[tuple[DebtHistoryObservation, ...], tuple[AdapterIssue, ...]]:
    observations: list[DebtHistoryObservation] = []
    issues: list[AdapterIssue] = []
    for row in extraction.rows:
        if row.section.value != "debt_history" or row.source_contract_ref is None:
            continue
        values = dict(row.cells)
        provenance = _provenance(
            document_sha256, "native-history", row.page_number, row.row_number
        )
        try:
            source_currency = values["currency"]
            currency = _currency(source_currency)
            effective_date = _date(values["effective_date"])
            balance_total = _money(values["balance_total"])
            components: dict[str, Decimal | None] = {}
            for name in ("principal", "interest", "other", "overdue"):
                raw = values.get(name)
                components[name] = _money(raw) if raw is not None else None
            observations.append(
                DebtHistoryObservation(
                    row.source_contract_ref,
                    effective_date,
                    source_currency,
                    currency,
                    balance_total,
                    components["principal"],
                    components["interest"],
                    components["other"],
                    components["overdue"],
                    provenance,
                    tuple((f"source_{name}", value) for name, value in row.cells),
                )
            )
        except (KeyError, ValueError, ArithmeticError):
            issues.append(AdapterIssue("invalid_native_history_row", "error", provenance))
    return tuple(observations), tuple(issues)


def _native_diagnostics(
    extraction: NativePdfExtraction, document_sha256: str
) -> tuple[AdapterIssue, ...]:
    codes: list[str] = []
    summary_rows = [
        row for row in extraction.rows if row.section.value == "summary"
    ]
    history_rows = [
        row for row in extraction.rows if row.section.value == "debt_history"
    ]
    if summary_rows and history_rows:
        codes.append("summary_history_unreconciled")
    if summary_rows and not any(
        name == "contract_ref" and value.strip()
        for row in summary_rows
        for name, value in row.cells
    ):
        codes.append("summary_contract_identifier_unavailable")
    if not any(row.section.value == "contracts" for row in extraction.rows):
        codes.append("contract_observations_unavailable")
    if not any(row.section.value == "payments" for row in extraction.rows):
        codes.append("payment_observations_unavailable")
    elif any(
        row.section.value == "payments"
        and not {"paid_on", "total"} <= {name for name, value in row.cells if value.strip()}
        for row in extraction.rows
    ):
        codes.append("payment_rows_incomplete")
    if not any(row.section.value == "schedules" for row in extraction.rows):
        codes.append("schedule_observations_unavailable")
    if not any(control for control in extraction.field_values if control.field == "report_total"):
        codes.append("report_control_unavailable")
    issues = [AdapterIssue(code, "warning") for code in codes]
    history_signatures: Counter[tuple[str, tuple[tuple[str, str], ...]]] = Counter()
    for row in extraction.rows:
        if row.section.value != "debt_history" or row.source_contract_ref is None:
            continue
        signature = (row.source_contract_ref, row.cells)
        history_signatures[signature] += 1
        if history_signatures[signature] > 1:
            issues.append(
                AdapterIssue(
                    "repeated_native_history_row",
                    "warning",
                    _provenance(
                        document_sha256,
                        "native-history",
                        row.page_number,
                        row.row_number,
                        history_signatures[signature] - 1,
                    ),
                )
            )
    return tuple(issues)


class CredistoryAdapter:
    """Read a local PDF and return debt observations without persistence side effects."""

    def parse(self, path: Path) -> DebtReport:
        if path.stat().st_size > MAX_PDF_BYTES:
            raise ValueError("PDF exceeds the supported size")
        with path.open("rb") as source:
            document_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
        pages = read_pdf_pages(path)
        native_fallback_error: ValueError | None = None
        try:
            return parse_credistory_pages(pages, document_sha256=document_sha256)
        except ValueError as text_error:
            if str(text_error) != "Credistory report contains no complete contracts":
                raise
            native_fallback_error = text_error
        if native_fallback_error is None:
            raise ValueError("unsupported Credistory report layout")
        try:
            with pdfplumber.open(path) as pdf:
                extraction = extract_native_pdf(pdf, document_sha256)
        except (
            ValueError,
            KeyError,
            TypeError,
            pdfplumber.utils.exceptions.PdfminerException,
        ):
            raise native_fallback_error from None
        if not extraction.anchors and not extraction.rows:
            raise native_fallback_error
        report = parse_credistory_pages(
            pages,
            document_sha256=document_sha256,
            allow_empty_contracts=True,
        )
        native_history, history_issues = _native_history_observations(
            extraction, document_sha256
        )
        native_issues = _native_diagnostics(extraction, document_sha256)
        return DebtReport(
            report.document_sha256,
            report.observed_date,
            report.contracts,
            (*report.history, *native_history),
            report.payments,
            report.schedules,
            report.controls,
            (
                *report.issues,
                *history_issues,
                *native_issues,
                AdapterIssue("native_contract_mapping_incomplete", "error"),
                *(
                    AdapterIssue(
                        "unmapped_native_table",
                        "warning",
                        _provenance(
                            document_sha256,
                            "native-table",
                            page_number,
                            table_number,
                        ),
                    )
                    for page_number, table_number in extraction.unsupported_tables
                ),
            ),
            extraction,
            tuple(assess_sections(extraction).values()),
        )

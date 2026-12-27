"""Independent structural checks for Credistory report sections."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .native_pdf import NativePdfExtraction, NativeSection, NativeSectionRow


@dataclass(frozen=True, slots=True)
class SectionAssessment:
    section: NativeSection
    detected: bool
    source_rows: int
    accepted_rows: int
    completeness: float
    confidence: float
    diagnostics: tuple[str, ...]


def _summary(row: NativeSectionRow) -> bool:
    has_balance = _is_money(_value(row, "balance_total"))
    has_status_identity = {"contract_ref", "contract_status"} <= _fields(row)
    return has_balance or has_status_identity


def _contracts(row: NativeSectionRow) -> bool:
    return {"contract_ref", "creditor", "status"} <= _fields(row)


def _debt_history(row: NativeSectionRow) -> bool:
    return _is_date(_value(row, "effective_date")) and _is_money(
        _value(row, "balance_total")
    )


def _payments(row: NativeSectionRow) -> bool:
    fields = _fields(row)
    components = fields & {"principal", "interest", "other"}
    return (
        _is_date(_value(row, "paid_on"))
        and _is_money(_value(row, "total"))
        and bool(components)
        and all(_is_money(_value(row, name)) for name in components)
    )


def _rates(row: NativeSectionRow) -> bool:
    fields = _fields(row) & {"nominal_rate", "effective_cost"}
    return bool(fields) and all(_is_rate(_value(row, name)) for name in fields)


def _credit_limits(row: NativeSectionRow) -> bool:
    return _is_money(_value(row, "credit_limit"))


def _schedules(row: NativeSectionRow) -> bool:
    return _is_date(_value(row, "due_on")) and _is_money(_value(row, "total"))


def _credit_rating(row: NativeSectionRow) -> bool:
    return "rating" in _fields(row)


_PARSERS: dict[NativeSection, Callable[[NativeSectionRow], bool]] = {
    NativeSection.SUMMARY: _summary,
    NativeSection.CONTRACTS: _contracts,
    NativeSection.DEBT_HISTORY: _debt_history,
    NativeSection.PAYMENTS: _payments,
    NativeSection.RATES: _rates,
    NativeSection.CREDIT_LIMITS: _credit_limits,
    NativeSection.SCHEDULES: _schedules,
    NativeSection.CREDIT_RATING: _credit_rating,
}


def _fields(row: NativeSectionRow) -> set[str]:
    return {name for name, value in row.cells if value.strip()}


def _value(row: NativeSectionRow, field: str) -> str:
    return next((value.strip() for name, value in row.cells if name == field), "")


_MONEY = re.compile(r"^-?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[,.]\d{1,2})?$")
_DATE = re.compile(r"^(?:\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})$")
_RATE = re.compile(r"^\d+(?:[,.]\d{1,6})?\s*%$")


def _is_money(value: str) -> bool:
    text = value.replace("−", "-").strip()
    if not _MONEY.fullmatch(text):
        return False
    try:
        normalized = (
            text.replace("\u00a0", " ")
            .replace("\u202f", " ")
            .replace(" ", "")
            .replace(",", ".")
        )
        amount = Decimal(normalized)
    except InvalidOperation:
        return False
    return amount >= 0


def _is_date(value: str) -> bool:
    if not _DATE.fullmatch(value.strip()):
        return False
    try:
        if "-" in value:
            from datetime import date

            date.fromisoformat(value)
        else:
            from datetime import date

            day, month, year = (int(part) for part in value.split("."))
            date(year, month, day)
    except ValueError:
        return False
    return True


def _is_rate(value: str) -> bool:
    if not _RATE.fullmatch(value.strip()):
        return False
    try:
        return Decimal(value.strip().removesuffix("%").replace(",", ".")) >= 0
    except InvalidOperation:
        return False


def assess_sections(extraction: NativePdfExtraction) -> dict[NativeSection, SectionAssessment]:
    """Score table-shape coverage independently; never infer missing facts.

    Completeness is the share of extracted rows matching that section's own
    required schema. Confidence is a structural score, not a financial
    reconciliation claim; callers must retain diagnostics and source rows.
    """
    rows_by_section: dict[NativeSection, list[NativeSectionRow]] = {
        section: [] for section in NativeSection
    }
    for row in extraction.rows:
        rows_by_section[row.section].append(row)

    detected_sections = set(extraction.detected_sections)
    result: dict[NativeSection, SectionAssessment] = {}
    for section, parser in _PARSERS.items():
        rows = rows_by_section[section]
        detected = section in detected_sections or bool(rows)
        accepted = sum(parser(row) for row in rows)
        diagnostics: list[str] = []
        if not detected:
            diagnostics.append("section_not_detected")
        elif not rows:
            diagnostics.append("section_rows_not_parsed")
        elif accepted != len(rows):
            diagnostics.append("incomplete_section_rows")

        unlinked = sum(row.source_contract_ref is None for row in rows)
        if unlinked:
            diagnostics.append("unlinked_contract_rows")

        completeness = accepted / len(rows) if rows else 0.0
        confidence = completeness * (0.85 if rows and unlinked == 0 else 0.65)
        result[section] = SectionAssessment(
            section,
            detected,
            len(rows),
            accepted,
            completeness,
            confidence,
            tuple(diagnostics),
        )
    return result

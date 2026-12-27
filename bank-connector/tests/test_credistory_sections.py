from __future__ import annotations

import pytest

from easy_finance.services.credit_history.native_pdf import (
    NativePdfExtraction,
    NativeSection,
    NativeSectionRow,
)
from easy_finance.services.credit_history.section_parsers import assess_sections


@pytest.mark.parametrize(
    ("section", "cells"),
    [
        (NativeSection.SUMMARY, {"balance_total": "1200.00"}),
        (
            NativeSection.CONTRACTS,
            {"contract_ref": "synthetic-contract", "creditor": "Synthetic", "status": "active"},
        ),
        (
            NativeSection.DEBT_HISTORY,
            {"effective_date": "2026-11-30", "balance_total": "1200.00"},
        ),
        (
            NativeSection.PAYMENTS,
            {"paid_on": "2026-11-15", "total": "500.00", "principal": "400.00"},
        ),
        (NativeSection.RATES, {"nominal_rate": "21%"}),
        (NativeSection.CREDIT_LIMITS, {"credit_limit": "5000.00"}),
        (
            NativeSection.SCHEDULES,
            {"due_on": "2026-12-15", "total": "500.00"},
        ),
        (NativeSection.CREDIT_RATING, {"rating": "700"}),
    ],
    ids=lambda value: value.value if isinstance(value, NativeSection) else None,
)
def test_each_supported_section_has_independent_quality_assessment(
    section: NativeSection, cells: dict[str, str]
) -> None:
    extraction = _extraction(section, cells)

    assessment = assess_sections(extraction)[section]

    assert assessment.detected is True
    assert assessment.source_rows == 1
    assert assessment.accepted_rows == 1
    assert assessment.completeness == 1.0
    assert assessment.confidence > 0.0
    assert assessment.diagnostics == ()


def test_missing_section_rows_are_diagnostic_and_do_not_reduce_other_sections() -> None:
    summary = _extraction(NativeSection.SUMMARY, {"balance_total": "1200.00"})
    extraction = NativePdfExtraction(
        summary.page_count,
        summary.table_count,
        summary.anchors,
        summary.rows,
        summary.unsupported_tables,
        (NativeSection.SUMMARY, NativeSection.PAYMENTS),
        summary.field_values,
    )

    assessments = assess_sections(extraction)

    assert assessments[NativeSection.SUMMARY].completeness == 1.0
    assert assessments[NativeSection.PAYMENTS].detected is True
    assert assessments[NativeSection.PAYMENTS].completeness == 0.0
    assert assessments[NativeSection.PAYMENTS].diagnostics == ("section_rows_not_parsed",)


def test_incomplete_rows_reduce_only_their_own_section_quality() -> None:
    extraction = _extraction(
        NativeSection.PAYMENTS,
        {"paid_on": "2026-11-15"},
        second={"paid_on": "2026-11-16", "total": "100.00", "interest": "2.00"},
    )

    assessment = assess_sections(extraction)[NativeSection.PAYMENTS]

    assert assessment.source_rows == 2
    assert assessment.accepted_rows == 1
    assert assessment.completeness == 0.5
    assert assessment.diagnostics == ("incomplete_section_rows",)


def test_native_stacked_cells_prefer_recovered_records_to_visual_baselines() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        PositionedRow,
        choose_section_rows,
    )

    line_rows = (PositionedRow(1, 30, {"paid_on": "header text"}),)
    multiline_rows = (
        PositionedRow(1, 31, {"paid_on": "15 июня 2026", "total": "500,00"}),
        PositionedRow(1, 32, {"paid_on": "15 июля 2026", "total": "510,00"}),
    )

    selected = choose_section_rows(
        line_rows,
        multiline_rows,
        (("Дата платежа\n15 июня 2026\n15 июля 2026", "Сумма\n500,00\n510,00"),),
    )

    assert selected == multiline_rows


def test_debt_history_parser_uses_explicit_date_and_currency_columns() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        HeaderSchema,
        NativeSection,
        PositionedWord,
        extract_debt_history_rows,
    )

    schema = HeaderSchema(
        NativeSection.SUMMARY,
        10,
        (("balance_total", 75), ("principal", 187), ("interest", 244), ("other", 290)),
    )
    words = tuple(
        PositionedWord(text, x, 30, x + len(text), 38)
        for text, x in (
            ("1200.00", 50),
            ("1000.00", 150),
            ("200.00", 225),
            ("0.00", 275),
            ("RUB", 300),
            ("30.11.2026", 350),
        )
    )

    rows = extract_debt_history_rows(words, schema, page_number=3, source_contract_ref="card-ref")

    assert len(rows) == 1
    assert rows[0].section is NativeSection.DEBT_HISTORY
    assert rows[0].source_contract_ref == "card-ref"
    assert dict(rows[0].cells) == {
        "balance_total": "1200.00",
        "currency": "RUB",
        "effective_date": "30.11.2026",
        "interest": "200.00",
        "other": "0.00",
        "principal": "1000.00",
    }


def test_stacked_payment_parser_allows_empty_split_column_cells() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        HeaderSchema,
        NativeSection,
        extract_multiline_cells,
    )

    schema = HeaderSchema(
        NativeSection.PAYMENTS,
        10,
        (("paid_on", 10), ("total", 30), ("principal", 50), ("interest", 70)),
    )
    rows = extract_multiline_cells(
        (("", "15 июня 2026\n15 июля 2026", "500,00\n510,00", "400,00\n410,00", "100,00\n100,00"),),
        (5, 10, 30, 50, 70),
        schema,
        page_number=2,
    )

    assert len(rows) == 2
    assert rows[0].cells["paid_on"] == "15 июня 2026"
    assert rows[1].cells["total"] == "510,00"


def test_summary_section_uses_distinct_balance_and_contract_status_columns() -> None:
    from easy_finance.services.credit_history.native_pdf import parse_contract_summary_table

    rows = parse_contract_summary_table(
        (
            ("", "", "Общая задолженность", "Статус договора", "Статус платежа"),
            ("", "", "1 200,00 ₽", "", "без просрочки"),
            ("", "", "", "", ""),
            ("", "", "", "закрыт", "погашен"),
        ),
        page_number=8,
    )

    assert len(rows) == 2
    assert dict(rows[0].cells) == {
        "balance_total": "1200,00",
        "currency": "RUB",
    }
    assert dict(rows[1].cells) == {
        "contract_status": "закрыт",
    }
    assert rows[0].source_contract_ref is None


def _extraction(
    section: NativeSection,
    cells: dict[str, str],
    *,
    second: dict[str, str] | None = None,
):
    rows = [NativeSectionRow(section, "local-contract", 1, 1, tuple(cells.items()))]
    if second is not None:
        rows.append(NativeSectionRow(section, "local-contract", 1, 2, tuple(second.items())))
    return NativePdfExtraction(1, 1, (), tuple(rows), (), (section,), ())

from datetime import date
from decimal import Decimal

import pytest

from easy_finance.services.credit_history.credistory import (
    CredistoryAdapter,
    DebtReport,
    parse_credistory_pages,
)


def test_multpage_report_keeps_effective_and_observed_dates_and_closed_contracts() -> None:
    pages = (
        "Кредитная история ОКБ\nДата формирования отчета | 06.12.2026",
        """Сведения о договоре
Номер договора | source-loan-a
Кредитор | Synthetic Bank
Дата начала договора | 01.02.2024
Дата состояния задолженности | 30.11.2026
Валюта | RUB
Общая задолженность | 1200,00
Основной долг | 1000,00
Проценты | 200,00
Кредитный лимит | 5000,00
Ставка годовых | 21,00%
ПСК | 24,50%
Статус договора | действует
Платеж | payment-a | 15.11.2026 | 500,00 | RUB | principal=400,00 | interest=100,00""",
        """Сведения о договоре
Номер договора | source-loan-b
Кредитор | Synthetic Bank
Дата начала договора | 01.03.2020
Дата состояния задолженности | 30.11.2026
Валюта | RUB
Общая задолженность | 0,00
Статус договора | закрыт
""",
    )

    result = parse_credistory_pages(pages)

    assert isinstance(result, DebtReport)
    assert result.observed_date == date(2026, 12, 6)
    assert len(result.contracts) == 2
    open_contract, closed_contract = result.contracts
    assert open_contract.effective_date == date(2026, 11, 30)
    assert open_contract.observed_date == date(2026, 12, 6)
    assert open_contract.credit_limit == Decimal("5000.00")
    assert open_contract.nominal_rate == Decimal("0.2100")
    assert open_contract.effective_cost == Decimal("0.2450")
    assert closed_contract.closed is True
    assert closed_contract.balance_total == Decimal("0.00")
    assert len(result.payments) == 1
    assert result.payments[0].source_contract_ref == open_contract.source_contract_ref
    assert result.payments[0].principal == Decimal("400.00")
    assert result.payments[0].interest == Decimal("100.00")
    assert not hasattr(result, "operations")


def test_historical_balance_rows_preserve_components_and_duplicate_identity() -> None:
    pages = (
        "Кредитная история ОКБ\nДата формирования отчета | 06.12.2026",
        """Сведения о договоре
Номер договора | source-loan-a
Кредитор | Synthetic Bank
Дата состояния задолженности | 30.11.2026
Валюта | RUB
Общая задолженность | 1200,00
История задолженности | 01.10.2026 | 1300,00 | principal=1100,00 | interest=200,00
История задолженности | 01.10.2026 | 1300,00 | principal=1100,00 | interest=200,00
История задолженности | 01.11.2026 | 1250,00 | principal=1050,00 | interest=200,00
""",
    )

    result = parse_credistory_pages(pages)

    assert len(result.contracts) == 1
    assert [item.effective_date for item in result.history] == [
        date(2026, 10, 1),
        date(2026, 10, 1),
        date(2026, 11, 1),
    ]
    assert [item.balance_total for item in result.history] == [
        Decimal("1300.00"),
        Decimal("1300.00"),
        Decimal("1250.00"),
    ]
    assert result.history[0].principal == Decimal("1100.00")
    assert result.history[0].interest == Decimal("200.00")
    assert len({item.provenance.source_record_id for item in result.history}) == 3
    assert result.history[1].provenance.duplicate_ordinal == 1


def test_unknown_values_are_not_defaulted_and_duplicate_contracts_fail_closed() -> None:
    pages = (
        "Кредитная история ОКБ\nДата формирования отчета | 06.12.2026",
        """Сведения о договоре
Номер договора | source-loan-a
Кредитор | Synthetic Bank
Дата состояния задолженности | 30.11.2026
Валюта | RUB
Общая задолженность | 12,34
Основной долг | неизвестно
""",
    )

    result = parse_credistory_pages(pages)

    assert len(result.contracts) == 1
    assert result.contracts[0].principal is None
    assert any(issue.code == "invalid_contract_component" for issue in result.issues)
    with pytest.raises(ValueError, match="duplicate source contract reference"):
        parse_credistory_pages(pages + (pages[1],))


def test_native_cover_title_and_separate_date_line_are_supported() -> None:
    pages = (
        "Кредитный отчет\nДата\n06.12.2026",
        """Номер договора | source-loan-a
Кредитор | Synthetic Bank
Дата состояния задолженности | 30.11.2026
Валюта | RUR
Общая задолженность | 1200,00""",
    )

    result = parse_credistory_pages(pages)

    assert result.observed_date == date(2026, 12, 6)
    assert result.contracts[0].currency == "RUB"
    assert result.contracts[0].source_currency == "RUR"


def test_future_effective_date_is_rejected_against_report_observed_date() -> None:
    with pytest.raises(ValueError, match="no complete contracts"):
        parse_credistory_pages(
            (
                "Кредитная история ОКБ\nДата формирования отчета | 02.07.2026",
                """Номер договора | source-loan-a
Кредитор | Synthetic Bank
Дата состояния задолженности | 03.07.2026
Валюта | RUB
Общая задолженность | 1200,00""",
            )
        )


def test_future_actual_payment_is_rejected_but_future_schedule_is_retained() -> None:
    result = parse_credistory_pages(
        (
            "Кредитная история ОКБ\nДата формирования отчета | 02.07.2026",
            "\n".join(
                [
                    "Номер договора | source-loan-a",
                    "Кредитор | Synthetic Bank",
                    "Дата состояния задолженности | 01.07.2026",
                    "Валюта | RUB",
                    "Общая задолженность | 1200,00",
                    "Платеж | payment-future | 15.07.2026 | 500,00 | RUB | "
                    "principal=400,00 | interest=100,00",
                    "Плановый платёж | schedule-future | 15.07.2026 | 500,00 | RUB | "
                    "principal=400,00 | interest=100,00",
                ]
            ),
        )
    )

    assert result.payments == ()
    assert len(result.schedules) == 1
    assert any(issue.code == "invalid_payment_row" for issue in result.issues)


def test_native_table_header_uses_coordinates_and_extracts_multiline_rows() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        NativeSection,
        PositionedWord,
        detect_header_schema,
        extract_positioned_rows,
    )

    words = (
        PositionedWord("Дата", 0, 10, 20, 20),
        PositionedWord("платежа", 22, 10, 55, 20),
        PositionedWord("Сумма", 100, 10, 130, 20),
        PositionedWord("платежа", 132, 10, 165, 20),
        PositionedWord("Основной", 210, 10, 270, 20),
        PositionedWord("долг", 272, 10, 295, 20),
        PositionedWord("Проценты", 340, 10, 390, 20),
        PositionedWord("15", 5, 30, 15, 40),
        PositionedWord("июня", 17, 30, 45, 40),
        PositionedWord("2026", 47, 30, 72, 40),
        PositionedWord("500,00", 105, 30, 145, 40),
        PositionedWord("400,00", 215, 30, 255, 40),
        PositionedWord("100,00", 345, 30, 385, 40),
        PositionedWord("15", 5, 50, 15, 60),
        PositionedWord("июля", 17, 50, 45, 60),
        PositionedWord("2026", 47, 50, 72, 60),
        PositionedWord("510,00", 105, 50, 145, 60),
        PositionedWord("410,00", 215, 50, 255, 60),
        PositionedWord("100,00", 345, 50, 385, 60),
    )

    schema = detect_header_schema(words)
    rows = extract_positioned_rows(words, schema)

    assert schema.section == NativeSection.PAYMENTS
    assert len(rows) == 2
    assert rows[0].cells["paid_on"] == "15 июня 2026"
    assert rows[0].cells["total"] == "500,00"
    assert rows[0].cells["principal"] == "400,00"
    assert rows[0].cells["interest"] == "100,00"
    assert rows[1].cells["paid_on"] == "15 июля 2026"


def test_native_schema_continues_across_pages_and_wraps_date_cells() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        NativeSection,
        PositionedWord,
        extract_paginated_section_rows,
    )

    first_page = (
        PositionedWord("Дата", 0, 10, 20, 20),
        PositionedWord("платежа", 22, 10, 55, 20),
        PositionedWord("Сумма", 100, 10, 130, 20),
        PositionedWord("платежа", 132, 10, 165, 20),
        PositionedWord("Основной", 210, 10, 270, 20),
        PositionedWord("долг", 272, 10, 295, 20),
        PositionedWord("Проценты", 340, 10, 390, 20),
        PositionedWord("15", 5, 30, 15, 40),
        PositionedWord("декабря", 17, 30, 60, 40),
        PositionedWord("900,00", 105, 30, 145, 40),
    )
    second_page = (
        PositionedWord("16", 5, 10, 15, 20),
        PositionedWord("декабря", 17, 10, 60, 20),
        PositionedWord("2026", 5, 30, 30, 40),
        PositionedWord("950,00", 105, 30, 145, 40),
    )

    rows = extract_paginated_section_rows(
        (first_page, second_page), expected_section=NativeSection.PAYMENTS
    )

    assert len(rows) == 2
    assert rows[0].cells["paid_on"] == "15 декабря"
    assert rows[1].page_number == 2
    assert rows[1].cells["paid_on"] == "16 декабря 2026"


def test_native_multiline_table_cells_align_records_by_visual_column() -> None:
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
        (("15 июня 2026\n15 июля 2026", "500,00\n510,00", "400,00\n410,00", "100,00\n100,00"),),
        (10, 30, 50, 70),
        schema,
        page_number=3,
    )

    assert len(rows) == 2
    assert rows[0].page_number == 3
    assert rows[0].cells["paid_on"] == "15 июня 2026"
    assert rows[1].cells["total"] == "510,00"


def test_native_report_section_headings_are_classified_independently() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        NativeSection,
        PositionedWord,
        _section_markers,
    )

    labels = (
        "Сводные сведения",
        "Договоры",
        "История задолженности",
        "Фактические платежи",
        "Процентная ставка",
        "Кредитный лимит",
        "График платежей",
        "Рейтинг кредитной истории",
    )
    words = tuple(
        PositionedWord(label, 0, index * 12, 100, index * 12 + 8)
        for index, label in enumerate(labels)
    )

    assert _section_markers(words) == set(NativeSection)


def test_native_field_label_keeps_only_the_coordinate_following_value() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        PositionedWord,
        _field_and_tail,
    )

    words = (
        PositionedWord("Сумма", 10, 10, 35, 18),
        PositionedWord("задолженности", 38, 10, 95, 18),
        PositionedWord("1200,00", 110, 10, 150, 18),
    )

    assert _field_and_tail(words) == ("balance_total", "1200,00")


def test_native_contract_identifier_field_keeps_its_value_tail() -> None:
    from easy_finance.services.credit_history.native_pdf import (
        PositionedWord,
        _field_and_tail,
    )

    words = (
        PositionedWord("Номер", 10, 10, 45, 18),
        PositionedWord("договора", 48, 10, 95, 18),
        PositionedWord("contract", 110, 10, 160, 18),
        PositionedWord("ref", 164, 10, 185, 18),
    )

    assert _field_and_tail(words) == ("contract_ref", "contract ref")


@pytest.mark.parametrize(
    "line",
    (
        "Номер договора | SYNTHETIC-123",
        "Номер договора: SYNTHETIC-123",
        "Номер договора SYNTHETIC-123",
    ),
)
def test_native_text_contract_reference_requires_an_explicit_label(line: str) -> None:
    from easy_finance.services.credit_history.native_pdf import _text_line_field_value

    assert _text_line_field_value(line) == ("contract_ref", "SYNTHETIC-123")


def test_native_diagnostics_keep_unlinked_balances_and_missing_controls_visible() -> None:
    from easy_finance.services.credit_history.credistory import _native_diagnostics
    from easy_finance.services.credit_history.native_pdf import (
        NativePdfExtraction,
        NativeSection,
        NativeSectionRow,
    )

    extraction = NativePdfExtraction(
        1,
        1,
        (),
        (
            NativeSectionRow(
                NativeSection.SUMMARY,
                None,
                1,
                1,
                (("balance_total", "1200.00"), ("currency", "RUB")),
            ),
            NativeSectionRow(
                NativeSection.DEBT_HISTORY,
                "local-card-ref",
                1,
                2,
                (("effective_date", "2026-11-30"), ("balance_total", "1200.00")),
            ),
        ),
        (),
        (NativeSection.SUMMARY, NativeSection.DEBT_HISTORY),
        (),
    )

    codes = {issue.code for issue in _native_diagnostics(extraction, "a" * 64)}

    assert "summary_history_unreconciled" in codes
    assert "summary_contract_identifier_unavailable" in codes
    assert "contract_observations_unavailable" in codes
    assert "payment_observations_unavailable" in codes
    assert "schedule_observations_unavailable" in codes
    assert "report_control_unavailable" in codes


def test_native_diagnostics_preserve_and_locate_repeated_history_rows() -> None:
    from easy_finance.services.credit_history.credistory import _native_diagnostics
    from easy_finance.services.credit_history.native_pdf import (
        NativePdfExtraction,
        NativeSection,
        NativeSectionRow,
    )

    row = NativeSectionRow(
        NativeSection.DEBT_HISTORY,
        "local-card-ref",
        3,
        8,
        (("effective_date", "2026-11-30"), ("balance_total", "1200.00")),
    )
    extraction = NativePdfExtraction(
        3,
        0,
        (),
        (
            row,
            row,
            NativeSectionRow(
                NativeSection.DEBT_HISTORY,
                "another-local-card-ref",
                4,
                2,
                row.cells,
            ),
        ),
        (),
        (NativeSection.DEBT_HISTORY,),
        (),
    )

    issues = _native_diagnostics(extraction, "a" * 64)
    repeated = [issue for issue in issues if issue.code == "repeated_native_history_row"]

    assert len(repeated) == 1
    assert repeated[0].severity == "warning"
    assert repeated[0].provenance is not None
    assert repeated[0].provenance.page_number == 3
    assert repeated[0].provenance.row_number == 8


def test_russian_month_date_forms_are_parsed_without_locale_defaults() -> None:
    from easy_finance.services.credit_history.credistory import _date

    assert _date("15 декабря 2026") == date(2026, 12, 15)
    assert _date("15 дек. 2026 г.") == date(2026, 12, 15)


def test_adapter_reads_local_pdf_and_does_not_apply_report(tmp_path, monkeypatch) -> None:
    from easy_finance.services.credit_history import credistory

    page = "Кредитная история ОКБ\nДата формирования отчета | 06.12.2026"
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(credistory, "read_pdf_pages", lambda _path: (page,))

    with pytest.raises(ValueError, match="no complete contracts"):
        CredistoryAdapter().parse(path)

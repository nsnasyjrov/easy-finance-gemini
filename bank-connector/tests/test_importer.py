from datetime import datetime
from decimal import Decimal

import pytest
from openpyxl import Workbook

from easy_finance.models import Direction
from easy_finance.services.importer import (
    StatementImportError,
    parse_statement_csv,
    read_statement_file,
)


def test_import_normalizes_russian_statement_and_marks_own_transfer() -> None:
    csv_text = (
        "Дата операции;Сумма операции;Валюта;Описание;Категория;ID операции\n"
        "01.11.2026 10:30:00;-1 250,25;RUB;Перевод между своими счетами;Переводы;op-7\n"
    )

    result = parse_statement_csv(csv_text, account_id="acct-1")

    assert len(result) == 1
    assert result[0].amount == Decimal("-1250.25")
    assert result[0].direction is Direction.OUT
    assert result[0].is_internal_transfer is True
    assert result[0].bank_operation_id == "op-7"


def test_import_infers_income_category_from_credit() -> None:
    csv_text = "date,amount,currency,description,type\n2026-11-02,45000.00,RUB,Salary,income\n"

    transaction = parse_statement_csv(csv_text, account_id="acct-1")[0]

    assert transaction.amount == Decimal("45000.00")
    assert transaction.direction is Direction.IN
    assert transaction.category is not None
    assert transaction.category.name == "Income"


def test_import_rejects_malformed_money_without_returning_partial_rows() -> None:
    csv_text = (
        "date,amount,currency,description\n"
        "2026-11-02,20.00,RUB,Coffee\n"
        "2026-11-03,not-money,RUB,Invalid\n"
    )

    with pytest.raises(StatementImportError):
        parse_statement_csv(csv_text, account_id="acct-1")


def test_tbank_csv_preserves_allowlisted_attributes_and_converts_moscow_time(tmp_path) -> None:
    path = tmp_path / "statement.csv"
    path.write_text(
        "Имя счёта;Номер карты;Дата операции;Сумма операции;Валюта операции;"
        "Сумма в валюте счёта;Валюта счёта;Статус;Категория по-умолчанию;"
        "Ваша категория;MCC;Описание;Сообщение;Округление;"
        "Сумма операции с округлением;Бонусы (включая кэшбэк);Учёт в аналитике\n"
        "Daily;1234567890123456;01.12.2025 12:20:51;-1 234,56;RUB;"
        "-1 234,56;RUB;OK;Groceries;Food;5411;Market;Note;0,00;"
        "-1 234,56;12,34;Да\n",
        encoding="utf-8-sig",
    )

    rows = read_statement_file(path)

    assert len(rows) == 1
    row = rows[0]
    assert row.account_name == "Daily"
    assert row.card_number_masked == "••••3456"
    assert row.transaction.occurred_at.isoformat() == "2025-12-01T09:20:51+00:00"
    assert row.transaction.amount == Decimal("-1234.56")
    assert row.transaction.direction is Direction.OUT
    assert row.transaction.status == "ok"
    assert row.account_amount == Decimal("-1234.56")
    assert row.user_category == "Food"
    assert row.mcc == "5411"
    assert row.message == "Note"
    assert row.rounding_amount == Decimal("0.00")
    assert row.amount_with_rounding == Decimal("-1234.56")
    assert row.bonus_amount == Decimal("12.34")
    assert row.analytics_included is True
    assert row.source_provider.value == "tbank"
    assert row.safe_attributes()["default_category"] == "Groceries"
    assert row.safe_attributes()["user_category"] == "Food"
    assert row.safe_attributes()["source_row"] == "2"
    assert row.safe_attributes()["source_origin"] == "row:2"


def test_tbank_xlsx_is_read_as_typed_data(tmp_path) -> None:
    path = tmp_path / "statement.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Дата операции", "Сумма операции", "Валюта операции", "Статус"])
    sheet.append([datetime(2025, 12, 1, 12, 20, 51), -20.25, "USD", "FAILED"])
    workbook.save(path)

    rows = read_statement_file(path)

    assert rows[0].transaction.occurred_at.isoformat() == "2025-12-01T09:20:51+00:00"
    assert rows[0].transaction.amount == Decimal("-20.25")
    assert rows[0].transaction.currency == "USD"
    assert rows[0].transaction.status == "failed"
    assert rows[0].analytics_included is False


def test_zero_amount_is_not_treated_as_missing() -> None:
    result = parse_statement_csv("date,amount,currency\n2026-11-02,0.00,RUB\n", "acct-1")

    assert result[0].amount == Decimal("0.00")
    assert result[0].direction is Direction.UNKNOWN


def test_csv_reader_uses_standard_escaped_quotes_even_if_sniffer_misdetects() -> None:
    result = parse_statement_csv(
        "date;amount;currency;description\n"
        '01.11.2026 10:30:00;-1,00;RUB;"Merchant ""quoted"" purchase"\n',
        account_id="acct-1",
    )

    assert result[0].description == 'Merchant "quoted" purchase'


def test_import_masks_long_number_sequences_in_free_text() -> None:
    result = parse_statement_csv(
        "date,amount,currency,description\n2026-11-02,-1.00,RUB,Card 1234 5678 9012 3456\n",
        account_id="acct-1",
    )

    assert result[0].description == "Card ••••3456"


def test_import_rejects_duplicate_recognized_headers() -> None:
    with pytest.raises(StatementImportError):
        parse_statement_csv(
            "date,operation date,amount,currency\n2026-11-02,2026-11-02,1.00,RUB\n",
            account_id="acct-1",
        )


def test_import_rejects_missing_operation_currency() -> None:
    with pytest.raises(StatementImportError, match="currency"):
        parse_statement_csv("date,amount\n2026-11-02,-1.00\n", account_id="acct-1")


def test_import_does_not_assume_missing_status_is_booked() -> None:
    result = parse_statement_csv(
        "date,amount,currency\n2026-11-02,-1.00,USD\n", account_id="acct-1"
    )[0]

    assert result.status == "unknown"


def test_alfa_xlsx_uses_alfa_adapter_and_keeps_bank_and_user_category_fields(tmp_path) -> None:
    path = tmp_path / "alfa-synthetic.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "Дата операции",
            "Дата проводки",
            "Название счета",
            "Номер счета",
            "Название карты",
            "Номер карты",
            "Описание операции",
            "Сумма",
            "Валюта",
            "Статус",
            "Категория",
            "MCC код",
            "Тип",
            None,
            "Комментарий",
            "Кэшбэк",
            "Тип кэшбэка",
        ]
    )
    sheet.append(
        [
            datetime(2026, 12, 1, 12, 0),
            datetime(2026, 12, 1, 12, 1),
            "Резервный",
            "00000000000000000001",
            "Основная",
            "0000000000000002",
            "Синтетический платеж",
            -125.50,
            "RUB",
            "Выполнен",
            "Покупки",
            5411,
            "Расход",
            None,
            "Заметка",
            1.25,
            "Обычный",
        ]
    )
    workbook.save(path)

    rows = read_statement_file(path)

    assert len(rows) == 1
    row = rows[0]
    assert row.source_provider.value == "alfa"
    assert row.account_name == "Резервный"
    assert row.card_number_masked == '••••0002'
    assert row.account_number_masked == "••••0001"
    assert row.transaction.amount == Decimal("-125.50")
    assert row.transaction.currency == "RUB"
    assert row.transaction.status == "booked"
    assert row.default_category == "Покупки"
    assert row.user_category is None
    assert row.safe_attributes()["institution_id"] == "alfa"
    from easy_finance.services.historical_import import _resolve_accounts

    alfa_account = {
        "id": "alfa-local-account",
        "connection_id": "local-link-1",
        "institution_id": "alfa",
        "name": "Резервный",
        "currency": "RUB",
        "account_number_masked": "••••0001",
    }
    assert _resolve_accounts(
        rows, [alfa_account], explicit_mapping=None, fallback_account_id=None
    ) == {"alfa:резервный": "alfa-local-account"}
    assert (
        _resolve_accounts(
            rows,
            [{**alfa_account, "institution_id": "tbank"}],
            explicit_mapping=None,
            fallback_account_id=None,
        )
        == {}
    )


def test_sber_table_adapter_requires_explicit_currency_and_marks_statement_rows_booked() -> None:
    from easy_finance.services.importer import _parse_sber_table

    table = [
        ["Дата операции", "Операция", "Сумма", "Валюта", "Остаток"],
        ["01.12.2026 10:30:00", "Пополнение synthetic", "1500,00", "RUB", "1500,00"],
        ["02.12.2026 11:15:00", "Списание synthetic", "-200,00", "RUB", "1300,00"],
        ["03.12.2026 11:15:00", "Неоднозначная операция", "300,00", "RUB", "1600,00"],
    ]

    rows = _parse_sber_table(table, account_id="sber-account", timezone_name="UTC")

    assert len(rows) == 3
    assert rows[0].source_provider.value == "sber"
    assert rows[0].transaction.status == "booked"
    assert rows[0].transaction.amount == Decimal("1500.00")
    assert rows[0].transaction.direction is Direction.IN
    assert rows[1].transaction.amount == Decimal("-200.00")
    assert rows[1].transaction.direction is Direction.OUT
    assert rows[2].transaction.amount == Decimal("300.00")
    assert rows[2].transaction.direction is Direction.UNKNOWN


def test_sber_table_adapter_does_not_infer_missing_currency() -> None:
    from easy_finance.services.importer import _parse_sber_table

    with pytest.raises(StatementImportError, match="currency"):
        _parse_sber_table(
            [["Дата операции", "Операция", "Сумма"], ["01.12.2026", "Поступление", "1,00"]],
            account_id="sber-account",
            timezone_name="UTC",
        )


def test_sber_pdf_coordinate_adapter_keeps_ambiguous_direction_unknown(
    tmp_path, monkeypatch
) -> None:
    import easy_finance.services.importer as importer

    class SyntheticPage:
        def extract_text(self) -> str:
            return "Account currency RUB"

        def extract_words(self) -> list[dict[str, object]]:
            return [
                {"top": 100.0, "x0": 40.0, "text": "01.12.2026"},
                {"top": 100.0, "x0": 100.0, "text": "10:30:00"},
                {"top": 100.0, "x0": 150.0, "text": "Покупка"},
                {"top": 100.0, "x0": 430.0, "text": "-200,00"},
                {"top": 100.0, "x0": 530.0, "text": "1300,00"},
                {"top": 140.0, "x0": 40.0, "text": "02.12.2026"},
                {"top": 140.0, "x0": 100.0, "text": "11:15:00"},
                {"top": 140.0, "x0": 150.0, "text": "Неоднозначная операция"},
                {"top": 140.0, "x0": 430.0, "text": "300,00"},
                {"top": 140.0, "x0": 530.0, "text": "1600,00"},
            ]

    class SyntheticPdf:
        pages = [SyntheticPage()]

        def __enter__(self) -> "SyntheticPdf":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    path = tmp_path / "sber-synthetic.pdf"
    path.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(importer, "open_pdf", lambda _path: SyntheticPdf())

    rows = read_statement_file(path, timezone_name="UTC")

    assert len(rows) == 2
    assert rows[0].transaction.direction is Direction.OUT
    assert rows[0].transaction.amount == Decimal("-200.00")
    assert rows[1].transaction.direction is Direction.UNKNOWN
    assert rows[1].transaction.amount == Decimal("300.00")
    assert rows[0].source_origin == "page:1:y:100.0"


def test_sber_pdf_balance_only_layout_is_not_imported_as_transactions(
    tmp_path, monkeypatch
) -> None:
    import easy_finance.services.importer as importer

    class BalanceOnlyPage:
        def extract_text(self) -> str:
            return "Account statement currency RUB"

        def extract_words(self) -> list[dict[str, object]]:
            return [
                {"top": 100.0, "x0": 40.0, "text": "01.12.2026"},
                {"top": 100.0, "x0": 520.0, "text": "Balance"},
                {"top": 100.0, "x0": 590.0, "text": "1000.00"},
                {"top": 140.0, "x0": 40.0, "text": "02.12.2026"},
                {"top": 140.0, "x0": 520.0, "text": "Balance"},
                {"top": 140.0, "x0": 590.0, "text": "1200.00"},
            ]

    class BalanceOnlyPdf:
        pages = [BalanceOnlyPage()]

        def __enter__(self) -> "BalanceOnlyPdf":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    path = tmp_path / "sber-balance-only-synthetic.pdf"
    path.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(importer, "open_pdf", lambda _path: BalanceOnlyPdf())

    with pytest.raises(StatementImportError, match="no supported transaction rows"):
        read_statement_file(path, timezone_name="UTC")


def test_sber_pdf_balance_adapter_requires_explicit_fields_and_returns_snapshots(
    tmp_path, monkeypatch
) -> None:
    import easy_finance.services.importer as importer

    class SnapshotPage:
        def extract_text(self) -> str:
            return "Account number 00000000000000000001; account currency RUB"

        def extract_words(self) -> list[dict[str, object]]:
            return [
                {"top": 100.0, "x0": 40.0, "text": "Date"},
                {"top": 100.0, "x0": 140.0, "text": "Operation"},
                {"top": 100.0, "x0": 370.0, "text": "Amount"},
                {"top": 100.0, "x0": 490.0, "text": "Balance"},
                {"top": 140.0, "x0": 40.0, "text": "01.12.2026"},
                {"top": 140.0, "x0": 100.0, "text": "10:30:00"},
                {"top": 140.0, "x0": 150.0, "text": "Synthetic payment"},
                {"top": 140.0, "x0": 430.0, "text": "-200,00"},
                {"top": 140.0, "x0": 530.0, "text": "1300,00"},
            ]

    class SnapshotPdf:
        pages = [SnapshotPage()]

        def __enter__(self) -> "SnapshotPdf":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    path = tmp_path / "sber-snapshot-synthetic.pdf"
    path.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(importer, "open_pdf", lambda _path: SnapshotPdf())

    rows = importer.read_statement_balance_snapshots(
        path, account_id="local-sber-account", timezone_name="UTC"
    )

    assert len(rows) == 1
    assert rows[0].snapshot.account_id == "local-sber-account"
    assert rows[0].snapshot.amount == Decimal("1300.00")
    assert rows[0].snapshot.currency == "RUB"
    assert rows[0].snapshot.as_of.isoformat() == "2026-12-01T10:30:00+00:00"
    assert rows[0].source_account_number_masked == "••••0001"
    assert rows[0].source_origin == "page:1:y:140.0"


@pytest.mark.parametrize(
    ("text", "expected_error", "balance_header", "include_time"),
    [
        (
            "Account number 12345678901234567890; account number "
            "98765432109876543210; currency RUB",
            "account identity is ambiguous",
            True,
            True,
        ),
        (
            "Account number 12345678901234567890; currency RUB CNY",
            "currency is missing or ambiguous",
            True,
            True,
        ),
        (
            "Account number 12345678901234567890; currency RUB",
            "balance column is not explicit",
            False,
            True,
        ),
        (
            "Account number 12345678901234567890; currency RUB",
            "ambiguous balance row",
            True,
            False,
        ),
    ],
)
def test_sber_pdf_balance_adapter_fails_closed_on_ambiguous_layouts(
    tmp_path,
    monkeypatch,
    text: str,
    expected_error: str,
    balance_header: bool,
    include_time: bool,
) -> None:
    import easy_finance.services.importer as importer

    class AmbiguousPage:
        def extract_text(self) -> str:
            return text

        def extract_words(self) -> list[dict[str, object]]:
            words = [
                {"top": 100.0, "x0": 40.0, "text": "Date"},
                {"top": 100.0, "x0": 140.0, "text": "Operation"},
                {"top": 100.0, "x0": 370.0, "text": "Amount"},
                {"top": 140.0, "x0": 40.0, "text": "01.12.2026"},
                {"top": 140.0, "x0": 430.0, "text": "-200,00"},
                {"top": 140.0, "x0": 530.0, "text": "1300,00"},
            ]
            if include_time:
                words.append({"top": 140.0, "x0": 100.0, "text": "10:30:00"})
            if balance_header:
                words.insert(3, {"top": 100.0, "x0": 490.0, "text": "Balance"})
            return words

    class AmbiguousPdf:
        pages = [AmbiguousPage()]

        def __enter__(self) -> "AmbiguousPdf":
            return self

        def __exit__(self, *_: object) -> None:
            return None

    path = tmp_path / "sber-ambiguous-synthetic.pdf"
    path.write_bytes(b"synthetic pdf payload")
    monkeypatch.setattr(importer, "open_pdf", lambda _path: AmbiguousPdf())

    with pytest.raises(StatementImportError, match=expected_error):
        importer.read_statement_balance_snapshots(
            path, account_id="local-sber-account", timezone_name="UTC"
        )

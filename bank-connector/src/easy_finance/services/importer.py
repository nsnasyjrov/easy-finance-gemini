"""Read bank statements into safe, typed, bank-neutral operation records."""

import csv
import io
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from warnings import catch_warnings, filterwarnings
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import load_workbook  # type: ignore[import-untyped]
from pdfplumber import open as open_pdf

from easy_finance.models import BalanceSnapshot, Direction, Transaction, TransactionCategory


class StatementImportError(ValueError):
    """Raised when a statement cannot be safely normalized."""


class StatementProvider(StrEnum):
    GENERIC = "generic"
    TBANK = "tbank"
    ALFA = "alfa"
    SBER = "sber"


ALIASES: dict[str, set[str]] = {
    "account_name": {
        "account",
        "account name",
        "имя счёта",
        "имя счета",
        "счёт",
        "счет",
        "название счета",
    },
    "account_number": {"account number", "номер счета"},
    "card_number": {"card number", "card", "номер карты"},
    "date": {"date", "operation date", "дата операции", "дата", "дата платежа"},
    "posting_date": {"posting date", "дата проводки"},
    "amount": {
        "amount",
        "operation amount",
        "сумма операции",
        "сумма",
        "сумма платежа",
    },
    "currency": {"currency", "валюта", "валюта операции"},
    "account_amount": {"account amount", "сумма в валюте счёта", "сумма в валюте счета"},
    "balance": {"balance", "остаток"},
    "account_currency": {"account currency", "валюта счёта", "валюта счета"},
    "status": {"status", "статус"},
    "default_category": {
        "default category",
        "категория по-умолчанию",
        "категория по умолчанию",
        "категория",
    },
    "user_category": {"user category", "ваша категория"},
    "mcc": {"mcc", "код mcc", "mcc код"},
    "description": {
        "description",
        "описание",
        "описание операции",
        "назначение",
        "operation",
        "операция",
    },
    "message": {"message", "сообщение"},
    "rounding_amount": {"rounding", "округление"},
    "amount_with_rounding": {
        "amount with rounding",
        "сумма операции с округлением",
    },
    "bonus_amount": {"bonus", "бонусы (включая кэшбэк)", "кэшбэк"},
    "analytics_included": {"included in analytics", "учёт в аналитике", "учет в аналитике"},
    "operation_id": {"operation id", "id операции", "идентификатор операции", "номер операции"},
    "type": {"type", "тип", "тип операции", "направление"},
}


@dataclass(frozen=True, slots=True)
class StatementOperation:
    """Normalized row plus allowlisted attributes from an official export."""

    transaction: Transaction
    account_name: str | None = None
    card_number_masked: str | None = None
    account_number_masked: str | None = None
    posting_date: datetime | None = None
    account_amount: Decimal | None = None
    account_currency: str | None = None
    source_status: str | None = None
    default_category: str | None = None
    user_category: str | None = None
    mcc: str | None = None
    message: str | None = None
    rounding_amount: Decimal | None = None
    amount_with_rounding: Decimal | None = None
    bonus_amount: Decimal | None = None
    analytics_included: bool | None = None
    source_row: int = 0
    source_origin: str = ""
    source_provider: StatementProvider = StatementProvider.GENERIC

    def safe_attributes(self) -> dict[str, str | bool | None]:
        """Return only explicitly allowlisted supplemental data."""
        return {
            "source_provider": self.source_provider.value,
            "institution_id": self.source_provider.value,
            "source_row": str(self.source_row),
            "source_origin": self.source_origin,
            "account_name": self.account_name,
            "card_number_masked": self.card_number_masked,
            "account_number_masked": self.account_number_masked,
            "posting_date": self.posting_date.isoformat() if self.posting_date else None,
            "account_amount": str(self.account_amount) if self.account_amount is not None else None,
            "account_currency": self.account_currency,
            "source_status": self.source_status,
            "default_category": self.default_category,
            "user_category": self.user_category,
            "mcc": self.mcc,
            "message": self.message,
            "rounding_amount": str(self.rounding_amount)
            if self.rounding_amount is not None
            else None,
            "amount_with_rounding": str(self.amount_with_rounding)
            if self.amount_with_rounding is not None
            else None,
            "bonus_amount": str(self.bonus_amount) if self.bonus_amount is not None else None,
            "analytics_included": self.analytics_included,
        }


@dataclass(frozen=True, slots=True)
class StatementBalanceSnapshot:
    """A provider snapshot with masked source identity and a stable source locator."""

    snapshot: BalanceSnapshot
    source_provider: StatementProvider
    source_account_number_masked: str
    source_origin: str


_TRANSFER_MARKERS = (
    "перевод между своими",
    "между своими счетами",
    "own account transfer",
    "transfer between own accounts",
)


def _header_map(headers: Sequence[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for header in headers:
        normalized = _normalize_header(header)
        for field, names in ALIASES.items():
            if normalized in names:
                if field in result:
                    raise StatementImportError("Statement contains duplicate recognized columns")
                result[field] = header
                break
    return result


def _parse_money(raw_value: str) -> Decimal:
    value = raw_value.strip().replace("−", "-").replace("\u00a0", " ")
    value = re.sub(r"\s+", "", value)
    value = re.sub(r"(?i)(RUB|RUR|р\.?|₽|USD|EUR)$", "", value)
    value = value.replace("'", "")
    if not value:
        raise StatementImportError("Missing amount")

    comma = value.rfind(",")
    dot = value.rfind(".")
    if comma >= 0 and dot >= 0:
        decimal_mark = "," if comma > dot else "."
        grouping_mark = "." if decimal_mark == "," else ","
        value = value.replace(grouping_mark, "").replace(decimal_mark, ".")
    elif comma >= 0:
        tail = len(value) - comma - 1
        if tail in (1, 2):
            value = value.replace(".", "").replace(",", ".")
        elif tail == 3:
            value = value.replace(",", "")
        else:
            raise StatementImportError("Ambiguous amount format")
    elif dot >= 0:
        tail = len(value) - dot - 1
        if tail == 3 and value[:dot].lstrip("+-").isdigit():
            value = value.replace(".", "")
    try:
        amount = Decimal(value)
    except InvalidOperation as error:
        raise StatementImportError("Invalid amount format") from error
    if not amount.is_finite():
        raise StatementImportError("Amount must be finite")
    return amount


_DATE_RE = re.compile(r"\b\d{2}[./]\d{2}[./]\d{4}\b")
_DATE_VALUE_RE = re.compile(r"\b\d{2}[./]\d{2}[./]\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\b")


def _has_money(value: str) -> bool:
    try:
        _parse_money(value)
    except StatementImportError:
        return False
    return True


def _extract_statement_date(value: object) -> str:
    text = str(value)
    match = _DATE_VALUE_RE.search(text)
    return match.group() if match else text


def _parse_date(raw_value: str, timezone_name: str = "UTC") -> datetime:
    value = str(raw_value).strip()
    try:
        source_timezone = (
            UTC if timezone_name in {"UTC", "Etc/UTC", "Z"} else ZoneInfo(timezone_name)
        )
    except ZoneInfoNotFoundError as error:
        raise StatementImportError("Unsupported statement timezone") from error
    for pattern in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value, pattern)
            return parsed.replace(tzinfo=source_timezone).astimezone(UTC)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise StatementImportError("Invalid date format") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=source_timezone)
    return parsed.astimezone(UTC)


def _normalize_header(value: object) -> str:
    return " ".join(str(value).strip().casefold().replace("ё", "е").split())


def _optional_text(value: object) -> str | None:
    normalized = " ".join(str("" if value is None else value).replace("\u00a0", " ").split())
    normalized = re.sub(
        r"(?<!\d)(?:\d[ -]?){5,}\d(?!\d)",
        lambda match: "••••" + "".join(c for c in match.group() if c.isdigit())[-4:],
        normalized[:120],
    )
    return normalized or None


def _mcc_text(value: object) -> str | None:
    normalized = _optional_text(value)
    if normalized is None:
        return None
    try:
        numeric = Decimal(normalized)
    except InvalidOperation:
        return normalized
    return str(int(numeric)) if numeric == numeric.to_integral_value() else normalized


def _mask_card_number(value: object) -> str | None:
    if value is None:
        return None
    digits = "".join(character for character in str(value) if character.isdigit())
    return f"••••{digits[-4:]}" if digits else None


def _parse_optional_money(value: object, *, row_number: int, field: str) -> Decimal | None:
    if value is None or not str(value).strip():
        return None
    try:
        return _parse_money(str(value))
    except StatementImportError:
        raise StatementImportError(f"Invalid statement row {row_number}: invalid {field}") from None


def _parse_analytics_flag(value: object, *, row_number: int) -> bool | None:
    if value is None or not str(value).strip():
        return None
    normalized = str(value).strip().casefold()
    if normalized in {"да", "yes", "true", "1", "included"}:
        return True
    if normalized in {"нет", "no", "false", "0", "excluded"}:
        return False
    raise StatementImportError(
        f"Invalid statement row {row_number}: invalid analytics inclusion flag"
    )


def _normalized_status(value: str) -> str:
    normalized = " ".join(value.casefold().split())
    if normalized in {"ok", "success", "successful", "completed", "ок", "успешно"}:
        return "ok"
    if normalized in {"failed", "declined", "cancelled", "canceled", "rejected", "error", "ошибка"}:
        return "failed"
    if normalized in {"pending", "processing", "в обработке"}:
        return "pending"
    if normalized == "booked":
        return "booked"
    if normalized in {
        "выполнен",
        "выполнена",
        "выполнено",
        "проведен",
        "проведена",
        "проведено",
    }:
        return "booked"
    return "unknown"


def _parse_rows(
    rows: Sequence[Sequence[object]],
    *,
    account_id: str,
    timezone_name: str,
    provider_override: StatementProvider | None = None,
    source_origins: dict[int, str] | None = None,
) -> list[StatementOperation]:
    if not rows:
        raise StatementImportError("Statement has no header row")
    headers = [str(value or "") for value in rows[0]]
    fields = _header_map(headers)
    if "date" not in fields or "amount" not in fields:
        raise StatementImportError("Statement must include date and amount columns")
    indexes = {field: headers.index(header) for field, header in fields.items()}
    if provider_override is not None:
        provider = provider_override
    elif {"bonus_amount", "analytics_included"}.issubset(fields):
        provider = StatementProvider.TBANK
    elif {"account_name", "account_number", "posting_date", "description"}.issubset(fields):
        provider = StatementProvider.ALFA
    else:
        provider = StatementProvider.GENERIC

    result: list[StatementOperation] = []
    for row_number, raw_row in enumerate(rows[1:], start=2):
        if not any(value is not None and str(value).strip() for value in raw_row):
            continue
        values = [raw_row[index] if index < len(raw_row) else None for index in range(len(headers))]

        def get(
            field: str,
            row_values: list[object | None] = values,
            row_indexes: dict[str, int] = indexes,
        ) -> object | None:
            index = row_indexes.get(field)
            return row_values[index] if index is not None and index < len(row_values) else None

        try:
            raw_amount = get("amount")
            amount = _parse_money("" if raw_amount is None else str(raw_amount))
            operation_type = str(get("type") or "")
            if provider_override is StatementProvider.SBER:
                sber_direction = _sber_direction(operation_type, str(raw_amount or ""))
                direction = (
                    Direction(sber_direction)
                    if sber_direction in {Direction.IN.value, Direction.OUT.value}
                    else Direction.UNKNOWN
                )
            else:
                direction = _direction(amount, operation_type)
            if direction is Direction.OUT and amount > 0:
                amount = -amount
            elif direction is Direction.IN and amount < 0:
                amount = abs(amount)
            description = _optional_text(get("description"))
            raw_status = get("status")
            source_status = (
                str(raw_status).strip()
                if raw_status is not None and str(raw_status).strip()
                else None
            )
            if source_status is not None and (
                len(source_status) > 64 or any(ord(char) < 32 for char in source_status)
            ):
                raise StatementImportError("Invalid statement status")
            status = _normalized_status(source_status or "")
            raw_currency = get("currency")
            currency = str(raw_currency or "").strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", currency):
                raise StatementImportError(
                    f"Invalid statement row {row_number}: operation currency is required"
                )
            account_currency_value = get("account_currency")
            account_currency = (
                str(account_currency_value).strip().upper()
                if account_currency_value is not None and str(account_currency_value).strip()
                else None
            )
            transaction = Transaction(
                account_id=account_id,
                bank_operation_id=str(get("operation_id") or "").strip() or None,
                occurred_at=_parse_date(str(get("date") or ""), timezone_name),
                amount=amount,
                currency=currency,
                direction=direction,
                category=_category(
                    str(get("user_category") or get("default_category") or get("category") or ""),
                    description or "",
                    direction,
                ),
                description=description,
                status=status,
                is_internal_transfer=_is_internal_transfer(description or ""),
            )
            account_amount = _parse_optional_money(
                get("account_amount"), row_number=row_number, field="account amount"
            )
            rounding_amount = _parse_optional_money(
                get("rounding_amount"), row_number=row_number, field="rounding amount"
            )
            amount_with_rounding = _parse_optional_money(
                get("amount_with_rounding"),
                row_number=row_number,
                field="amount with rounding",
            )
            bonus_amount = _parse_optional_money(
                get("bonus_amount"), row_number=row_number, field="bonus amount"
            )
            analytics_included = _parse_analytics_flag(
                get("analytics_included"), row_number=row_number
            )
            if analytics_included is None and status == "failed":
                analytics_included = False
        except (StatementImportError, ValueError) as error:
            if isinstance(error, StatementImportError) and str(error).startswith(
                f"Invalid statement row {row_number}:"
            ):
                raise
            raise StatementImportError(
                f"Invalid statement row {row_number}: invalid field"
            ) from None
        result.append(
            StatementOperation(
                transaction=transaction,
                account_name=_optional_text(get("account_name")),
                card_number_masked=_mask_card_number(get("card_number")),
                account_number_masked=_mask_card_number(get("account_number")),
                posting_date=(
                    _parse_date(str(get("posting_date")), timezone_name)
                    if get("posting_date") is not None and str(get("posting_date")).strip()
                    else None
                ),
                account_amount=account_amount,
                account_currency=account_currency,
                source_status=source_status,
                default_category=_optional_text(get("default_category")),
                user_category=_optional_text(get("user_category")),
                mcc=_mcc_text(get("mcc")),
                message=_optional_text(get("message")),
                rounding_amount=rounding_amount,
                amount_with_rounding=amount_with_rounding,
                bonus_amount=bonus_amount,
                analytics_included=analytics_included,
                source_row=row_number,
                source_origin=(source_origins or {}).get(row_number, f"row:{row_number}"),
                source_provider=provider,
            )
        )
    return result


def _parse_sber_table(
    rows: Sequence[Sequence[object]],
    *,
    account_id: str,
    timezone_name: str,
) -> list[StatementOperation]:
    """Normalize a text table from a Sber statement PDF; missing currency is an error."""
    if not rows:
        raise StatementImportError("Sber statement contains no transaction table")
    headers = [str(value or "") for value in rows[0]]
    fields = _header_map(headers)
    if not {"date", "amount", "currency"}.issubset(fields):
        raise StatementImportError("Sber statement table requires date, amount and currency")
    indexes = {field: headers.index(header) for field, header in fields.items()}
    canonical_header: list[object] = [
        "account name",
        "date",
        "amount",
        "currency",
        "status",
        "description",
        "type",
        "account number",
        "card number",
        "default category",
        "user category",
        "mcc",
    ]
    canonical_rows: list[list[object]] = [canonical_header]
    for raw_row in rows[1:]:
        values = [raw_row[index] if index < len(raw_row) else None for index in range(len(headers))]

        def get(field: str, *, row_values: list[object | None] = values) -> object | None:
            index = indexes.get(field)
            return row_values[index] if index is not None and index < len(row_values) else None

        date_value = get("date")
        amount_value = get("amount")
        currency_value = get("currency")
        if not any(value is not None and str(value).strip() for value in values):
            continue
        if date_value is None or amount_value is None:
            continue
        description = get("description") or get("type") or ""
        status_value = get("status")
        canonical_rows.append(
            [
                get("account_name") or "Сбербанк statement",
                date_value,
                amount_value,
                currency_value,
                status_value if status_value not in (None, "") else "booked",
                description,
                get("type") or description,
                get("account_number"),
                get("card_number"),
                get("default_category"),
                get("user_category"),
                get("mcc"),
            ]
        )
    if len(canonical_rows) == 1:
        return []
    operations = _parse_rows(
        canonical_rows,
        account_id=account_id,
        timezone_name=timezone_name,
        provider_override=StatementProvider.SBER,
    )
    return operations


def _sber_currency(text: str) -> str:
    """Return a currency only when it is explicitly present in the statement."""
    upper = text.upper()
    currencies = set()
    if "RUB" in upper or "RUR" in upper or "₽" in text or "РУБ" in upper:
        currencies.add("RUB")
    if "CNY" in upper or "ЮАН" in upper:
        currencies.add("CNY")
    if "USD" in upper or "ДОЛЛАР" in upper:
        currencies.add("USD")
    if "EUR" in upper or "ЕВРО" in upper:
        currencies.add("EUR")
    if len(currencies) != 1:
        raise StatementImportError("Sber statement currency is missing or ambiguous")
    return next(iter(currencies))


def _read_sber_pdf(path: Path, *, timezone_name: str) -> list[StatementOperation]:
    try:
        with open_pdf(path) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
            currency = _sber_currency(text)
            canonical_rows: list[list[object]] = [
                [
                    "account name",
                    "date",
                    "amount",
                    "currency",
                    "status",
                    "description",
                    "type",
                ]
            ]
            source_origins: dict[int, str] = {}
            for page_index, page in enumerate(pdf.pages, start=1):
                grouped_words: list[tuple[float, list[tuple[float, str]]]] = []
                for word in sorted(page.extract_words(), key=lambda item: float(item["top"])):
                    top = float(word["top"])
                    if not grouped_words or top - grouped_words[-1][0] > 1.5:
                        grouped_words.append((top, []))
                    grouped_words[-1][1].append((float(word["x0"]), str(word["text"])))
                anchors: list[int] = []
                for index, (_, words) in enumerate(grouped_words):
                    has_date = any(x < 100 and _DATE_RE.search(token) for x, token in words)
                    has_time = any(
                        re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", token) for _, token in words
                    )
                    has_amount = any(
                        350 <= x < 500 and re.search(r"\d", token) for x, token in words
                    )
                    has_balance = any(x >= 500 and re.search(r"\d", token) for x, token in words)
                    if has_date and has_amount and (has_time or has_balance):
                        anchors.append(index)
                for anchor_position, anchor in enumerate(anchors):
                    words = grouped_words[anchor][1]
                    date_tokens = [
                        token for x, token in words if x < 100 and _DATE_RE.search(token)
                    ]
                    if not date_tokens:
                        continue
                    date_value = _extract_statement_date(" ".join(date_tokens))
                    amount_tokens = [
                        token for x, token in words if 350 <= x < 500 and re.search(r"\d", token)
                    ]
                    amount_value = " ".join(amount_tokens)
                    if not _has_money(amount_value):
                        continue
                    if _parse_money(amount_value) == 0:
                        continue
                    end = (
                        anchors[anchor_position + 1]
                        if anchor_position + 1 < len(anchors)
                        else len(grouped_words)
                    )
                    description_parts = [
                        token
                        for _, line_words in grouped_words[anchor:end]
                        for x, token in line_words
                        if 100 <= x < 450 and re.search(r"[A-Za-zА-Яа-яЁё]", token)
                    ]
                    description = " ".join(description_parts)
                    direction = _sber_direction(description, amount_value)
                    canonical_rows.append(
                        [
                            "Сбербанк statement",
                            date_value,
                            amount_value,
                            currency,
                            "booked",
                            description,
                            direction,
                        ]
                    )
                    source_origins[len(canonical_rows)] = (
                        f"page:{page_index}:y:{grouped_words[anchor][0]:.1f}"
                    )
            if len(canonical_rows) == 1:
                raise StatementImportError("Sber statement has no supported transaction rows")
            return _parse_rows(
                canonical_rows,
                account_id="statement-unmapped",
                timezone_name=timezone_name,
                provider_override=StatementProvider.SBER,
                source_origins=source_origins,
            )
    except StatementImportError:
        raise
    except Exception as error:
        raise StatementImportError("Sber PDF could not be read safely") from error


def _sber_account_number_masked(text: str) -> str:
    pattern = re.compile(
        r"(?:номер\s+сч[её]та|account\s*(?:number|no\.?))\s*[:№]?\s*([0-9][0-9\s-]{7,})",
        re.IGNORECASE,
    )
    candidates = {
        "".join(re.findall(r"\d", match.group(1)))
        for match in pattern.finditer(text)
    }
    candidates = {candidate for candidate in candidates if len(candidate) >= 8}
    if not candidates:
        raise StatementImportError("Sber statement account identity is missing")
    if len(candidates) != 1:
        raise StatementImportError("Sber statement account identity is ambiguous")
    return f"••••{next(iter(candidates))[-4:]}"


def _sber_word_groups(page: object) -> list[tuple[float, list[tuple[float, str]]]]:
    extract_words = getattr(page, "extract_words", None)
    if not callable(extract_words):
        raise StatementImportError("Sber statement layout is unavailable")
    grouped: list[tuple[float, list[tuple[float, str]]]] = []
    for word in sorted(extract_words(), key=lambda item: float(item["top"])):
        top = float(word["top"])
        if not grouped or top - grouped[-1][0] > 1.5:
            grouped.append((top, []))
        grouped[-1][1].append((float(word["x0"]), str(word["text"])))
    return grouped


def _sber_has_balance_header(pages: Sequence[object]) -> bool:
    for page in pages:
        for _, words in _sber_word_groups(page):
            has_date = any(x < 100 and re.search(r"date|дата", token, re.I) for x, token in words)
            has_amount = any(
                350 <= x < 500 and re.search(r"amount|сумма", token, re.I)
                for x, token in words
            )
            has_balance = any(
                350 <= x < 550 and re.search(r"balance|остаток|баланс", token, re.I)
                for x, token in words
            )
            if has_date and has_amount and has_balance:
                return True
    return False


def _read_sber_balance_snapshots(
    path: Path, *, account_id: str, timezone_name: str
) -> list[StatementBalanceSnapshot]:
    try:
        with open_pdf(path) as pdf:
            pages = list(pdf.pages)
            text = "\n".join(page.extract_text() or "" for page in pages)
            account_number_masked = _sber_account_number_masked(text)
            currency = _sber_currency(text)
            if not _sber_has_balance_header(pages):
                raise StatementImportError("Sber statement balance column is not explicit")

            snapshots: list[StatementBalanceSnapshot] = []
            for page_index, page in enumerate(pages, start=1):
                grouped_words = _sber_word_groups(page)
                for top, words in grouped_words:
                    date_tokens = [
                        token for x, token in words if x < 100 and _DATE_RE.search(token)
                    ]
                    time_tokens = [
                        token
                        for _, token in words
                        if re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", token)
                    ]
                    if not date_tokens:
                        continue
                    amount_tokens = [
                        token for x, token in words if 350 <= x < 500 and re.search(r"\d", token)
                    ]
                    balance_tokens = [
                        token for x, token in words if x >= 500 and re.search(r"\d", token)
                    ]
                    if not amount_tokens and not balance_tokens:
                        continue
                    if (
                        not amount_tokens
                        or not balance_tokens
                        or len(set(time_tokens)) != 1
                    ):
                        raise StatementImportError(
                            "Sber statement contains an ambiguous balance row"
                        )
                    amount_text = " ".join(amount_tokens)
                    balance_text = " ".join(balance_tokens)
                    if not _has_money(amount_text) or not _has_money(balance_text):
                        raise StatementImportError(
                            "Sber statement contains an invalid balance row"
                        )
                    balance = _parse_money(balance_text)
                    as_of = _parse_date(
                        f"{_extract_statement_date(' '.join(date_tokens))} {time_tokens[0]}",
                        timezone_name,
                    )
                    snapshots.append(
                        StatementBalanceSnapshot(
                            snapshot=BalanceSnapshot(
                                account_id=account_id,
                                amount=balance,
                                currency=currency,
                                as_of=as_of,
                            ),
                            source_provider=StatementProvider.SBER,
                            source_account_number_masked=account_number_masked,
                            source_origin=f"page:{page_index}:y:{top:.1f}",
                        )
                    )
            if not snapshots:
                raise StatementImportError("Sber statement has no supported balance snapshots")
            if len({row.source_origin for row in snapshots}) != len(snapshots):
                raise StatementImportError("Sber statement balance row locations are ambiguous")
            return snapshots
    except StatementImportError:
        raise
    except Exception as error:
        raise StatementImportError("Sber balance snapshots could not be read safely") from error


def _sber_direction(description: str, amount: str) -> str:
    normalized = description.casefold()
    if normalized.strip() in {Direction.IN.value, "income", "credit"}:
        return Direction.IN.value
    if normalized.strip() in {Direction.OUT.value, "expense", "debit"}:
        return Direction.OUT.value
    outgoing_markers = (
        "оплат",
        "покуп",
        "сняти",
        "комисс",
        "списан",
        "расход",
        "погаш",
        "перевод на карту",
        "перевод на счет",
        "перевод на счёт",
        "перевод в пользу",
    )
    incoming_markers = (
        "поступ",
        "зачисл",
        "пополн",
        "возврат",
        "кэшб",
        "перевод от",
        "перевод с карты",
    )
    outgoing = any(marker in normalized for marker in outgoing_markers)
    incoming = any(marker in normalized for marker in incoming_markers)
    if outgoing and not incoming:
        return Direction.OUT.value
    if incoming and not outgoing:
        return Direction.IN.value
    normalized_amount = amount.replace("−", "-").strip()
    if normalized_amount.startswith("-"):
        return Direction.OUT.value
    if normalized_amount.startswith("+"):
        return Direction.IN.value
    return ""


def _direction(amount: Decimal, operation_type: str) -> Direction:
    label = operation_type.strip().casefold()
    if any(word in label for word in ("расход", "списан", "debit", "expense", "out")):
        return Direction.OUT
    if any(word in label for word in ("доход", "поступ", "зачисл", "credit", "income", "in")):
        return Direction.IN
    if amount < 0:
        return Direction.OUT
    if amount > 0:
        return Direction.IN
    return Direction.UNKNOWN


def _category(name: str, description: str, direction: Direction) -> TransactionCategory:
    if name.strip():
        return TransactionCategory(name=name.strip())
    text = description.casefold()
    if direction is Direction.IN:
        inferred = "Income"
    elif any(marker in text for marker in _TRANSFER_MARKERS):
        inferred = "Transfers"
    elif any(
        marker in text for marker in ("grocery", "groceries", "супермаркет", "продукт", "кафе")
    ):
        inferred = "Food"
    elif any(marker in text for marker in ("taxi", "транспорт", "метро", "автобус")):
        inferred = "Transport"
    else:
        inferred = "Uncategorized"
    return TransactionCategory(name=inferred)


def _is_internal_transfer(description: str) -> bool:
    text = description.casefold()
    return any(marker in text for marker in _TRANSFER_MARKERS)


def parse_statement_csv(content: str, account_id: str) -> list[Transaction]:
    """Parse a user-exported CSV without logging or retaining raw source rows."""
    sample = content[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(
        csv.reader(
            io.StringIO(content.lstrip("\ufeff")),
            delimiter=dialect.delimiter,
            quotechar='"',
            doublequote=True,
        )
    )
    return [
        row.transaction for row in _parse_rows(rows, account_id=account_id, timezone_name="UTC")
    ]


def read_statement_balance_snapshots(
    path: Path,
    *,
    account_id: str,
    timezone_name: str = "Europe/Moscow",
) -> list[StatementBalanceSnapshot]:
    """Read explicit Sber transaction-balance rows into local snapshots."""
    if not account_id.strip():
        raise StatementImportError("A mapped local account is required for balance snapshots")
    if path.suffix.casefold() != ".pdf":
        raise StatementImportError("Balance snapshots are supported only for Sber PDF statements")
    try:
        if path.stat().st_size > 50_000_000:
            raise StatementImportError("Statement exceeds the supported file size")
    except OSError as error:
        raise StatementImportError("Sber statement could not be read safely") from error
    return _read_sber_balance_snapshots(
        path, account_id=account_id, timezone_name=timezone_name
    )


def read_statement_file(
    path: Path, *, timezone_name: str = "Europe/Moscow"
) -> list[StatementOperation]:
    """Read CSV, XLSX or supported bank PDF without retaining raw source rows."""
    try:
        if path.stat().st_size > 50_000_000:
            raise StatementImportError("Statement exceeds the supported file size")
        suffix = path.suffix.casefold()
        if suffix == ".csv":
            try:
                content = path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError:
                content = path.read_text(encoding="cp1251")
            sample = content[:4096]
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            rows: list[Sequence[object]] = list(
                csv.reader(
                    io.StringIO(content.lstrip("\ufeff")),
                    delimiter=dialect.delimiter,
                    quotechar='"',
                    doublequote=True,
                )
            )
        elif suffix == ".xlsx":
            with catch_warnings():
                filterwarnings("ignore", message="Workbook contains no default style")
                workbook = load_workbook(path, read_only=True, data_only=True)
            try:
                sheet = workbook.active
                if sheet is None:
                    raise StatementImportError("Workbook has no active worksheet")
                rows = list(sheet.iter_rows(values_only=True))
            finally:
                workbook.close()
        elif suffix == ".pdf":
            return _read_sber_pdf(path, timezone_name=timezone_name)
        else:
            raise StatementImportError("Supported statement formats are CSV, XLSX and PDF")
        return _parse_rows(rows, account_id="statement-unmapped", timezone_name=timezone_name)
    except StatementImportError:
        raise
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise StatementImportError("Statement could not be read") from error


def parse_statement_file(
    path: Path, account_id: str, *, timezone_name: str = "UTC"
) -> list[Transaction]:
    """Backward-compatible typed file import for callers with a known account ID."""
    return [
        row.transaction.model_copy(update={"account_id": account_id})
        for row in read_statement_file(path, timezone_name=timezone_name)
    ]

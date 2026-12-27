"""Coordinate-based helpers for native Credistory PDF tables."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum


class NativeSection(StrEnum):
    SUMMARY = "summary"
    CONTRACTS = "contracts"
    DEBT_HISTORY = "debt_history"
    PAYMENTS = "payments"
    RATES = "rates"
    CREDIT_LIMITS = "credit_limits"
    SCHEDULES = "schedules"
    CREDIT_RATING = "credit_rating"


@dataclass(frozen=True, slots=True)
class PositionedWord:
    text: str
    x0: float
    top: float
    x1: float
    bottom: float
    font_size: float = 0.0

    @property
    def center_x(self) -> float:
        return (self.x0 + self.x1) / 2


@dataclass(frozen=True, slots=True)
class HeaderSchema:
    section: NativeSection
    header_top: float
    anchors: tuple[tuple[str, float], ...]


@dataclass(frozen=True, slots=True)
class PositionedRow:
    page_number: int
    top: float
    cells: dict[str, str]


@dataclass(frozen=True, slots=True)
class ContractAnchor:
    page_number: int
    top: float
    source_contract_ref: str


@dataclass(frozen=True, slots=True)
class NativeSectionRow:
    section: NativeSection
    source_contract_ref: str | None
    page_number: int
    row_number: int
    cells: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class NativeFieldValue:
    field: str
    value: str
    source_contract_ref: str | None
    page_number: int
    row_number: int


@dataclass(frozen=True, slots=True)
class NativePdfExtraction:
    page_count: int
    table_count: int
    anchors: tuple[ContractAnchor, ...]
    rows: tuple[NativeSectionRow, ...]
    unsupported_tables: tuple[tuple[int, int], ...]
    detected_sections: tuple[NativeSection, ...]
    field_values: tuple[NativeFieldValue, ...]


_FIELD_PHRASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("идентификатор", "договора"), "contract_ref"),
    (("номер", "договора"), "contract_ref"),
    (("номер", "сделки"), "contract_ref"),
    (("дата", "начала", "договора"), "contract_start_date"),
    (("дата", "открытия", "договора"), "contract_start_date"),
    (("дата", "заключения", "договора"), "contract_start_date"),
    (("дата", "состояния", "задолженности"), "effective_date"),
    (("дата", "актуальности", "задолженности"), "effective_date"),
    (("дата", "отчета", "по", "договору"), "effective_date"),
    (("общая", "задолженность"), "balance_total"),
    (("сумма", "задолженности"), "balance_total"),
    (("текущая", "задолженность"), "balance_total"),
    (("основной", "долг"), "principal"),
    (("основная", "задолженность"), "principal"),
    (("начисленные", "проценты"), "interest"),
    (("кредитор",), "creditor"),
    (("кредитная", "организация"), "creditor"),
    (("статус", "договора"), "status"),
    (("состояние", "договора"), "status"),
    (("валюта",), "currency"),
    (("кредитный", "лимит"), "credit_limit"),
    (("лимит", "кредитования"), "credit_limit"),
    (("процентная", "ставка"), "nominal_rate"),
    (("ставка", "годовых"), "nominal_rate"),
    (("пск",), "effective_cost"),
    (("полная", "стоимость", "кредита"), "effective_cost"),
    (("дата", "платежа"), "paid_on"),
    (("дата", "платежей"), "paid_on"),
    (("дата", "погашения"), "paid_on"),
    (("плановый", "платеж"), "due_on"),
    (("сумма", "платежа"), "total"),
    (("сумма", "платежей"), "total"),
    (("основной", "задолженности"), "principal"),
    (("проценты",), "interest"),
    (("иное",), "other"),
    (("дата", "задолженности"), "effective_date"),
    (("дата", "состояния", "задолженности"), "effective_date"),
    (("общая", "задолженность"), "balance_total"),
    (("сумма", "задолженности"), "balance_total"),
    (("задолженность",), "balance_total"),
    (("кредитная", "организация"), "creditor"),
    (("кредитор",), "creditor"),
    (("статус", "договора"), "status"),
    (("идентификатор", "договора"), "contract_ref"),
    (("номер", "договора"), "contract_ref"),
    (("рейтинг",), "rating"),
    (("скоринговый", "балл"), "rating"),
    (("кредитный", "балл"), "rating"),
)
_PARTIAL_DATE = re.compile(
    r"^\s*\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|"
    r"сентября|октября|ноября|декабря)\s*$",
    re.IGNORECASE,
)
_FULL_DATE = re.compile(
    r"(?:\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b|"
    r"\b\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|"
    r"сентября|октября|ноября|декабря)\s+\d{4}\b)",
    re.IGNORECASE,
)
_DATE_ONLY = re.compile(
    r"^(?:\d{1,2}[./-]\d{1,2}[./-]\d{4}|\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\s+\d{4})$",
    re.IGNORECASE,
)
_AMOUNT_PART = re.compile(r"^(?:-?\d+(?:[,.]\d{1,2})?|[,.])$")
_CURRENCY_MARKERS = {
    "₽": "RUB",
    "руб": "RUB",
    "руб.": "RUB",
    "р.": "RUB",
    "rub": "RUB",
    "rur": "RUR",
}
_SUMMARY_AMOUNT = re.compile(
    r"(?<!\d)-?\d{1,3}(?:[ \u00a0\u202f]\d{3})*(?:[,.]\d{2})(?!\d)"
)


def _normalize(text: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", text)
        .casefold()
        .replace("ё", "е")
        .replace("-", " ")
        .split()
    )


def group_words_by_line(
    words: Sequence[PositionedWord], *, tolerance: float = 2.5
) -> tuple[tuple[PositionedWord, ...], ...]:
    """Group positioned words by baseline while retaining left-to-right order."""
    if tolerance <= 0:
        raise ValueError("line tolerance must be positive")
    groups: list[list[PositionedWord]] = []
    for word in sorted(words, key=lambda item: (item.top, item.x0)):
        if not groups or abs(word.top - groups[-1][0].top) > tolerance:
            groups.append([word])
        else:
            groups[-1].append(word)
    return tuple(tuple(sorted(group, key=lambda item: item.x0)) for group in groups)


def _phrase_field(text: str) -> str | None:
    normalized = _normalize(text)
    tokens = tuple(re.findall(r"[а-я0-9]+", normalized))
    for phrase, field in _FIELD_PHRASES:
        size = len(phrase)
        if any(tokens[index : index + size] == phrase for index in range(len(tokens) - size + 1)):
            return field
    return None


def _field_and_tail(words: Sequence[PositionedWord]) -> tuple[str, str] | None:
    tokens_by_word = [
        tuple(re.findall(r"[а-я0-9]+", _normalize(word.text))) for word in words
    ]
    tokens = tuple(token for word_tokens in tokens_by_word for token in word_tokens)
    for phrase, field in _FIELD_PHRASES:
        size = len(phrase)
        if tokens[:size] != phrase:
            continue
        remaining: list[str] = []
        passed = 0
        for word, word_tokens in zip(words, tokens_by_word, strict=True):
            if passed >= size or passed + len(word_tokens) > size:
                remaining.append(word.text)
            passed += len(word_tokens)
        return field, " ".join(remaining).strip()
    return None


def _text_line_field_value(text: str) -> tuple[str, str] | None:
    """Parse an explicitly labeled contract reference from one native text line."""
    labels = (
        ("идентификатор договора", "contract_ref"),
        ("номер договора", "contract_ref"),
        ("номер сделки", "contract_ref"),
        ("договор", "contract_ref"),
    )
    stripped = text.strip()
    value_tail = ""
    matched_field = False
    for delimiter in ("|", ":"):
        if delimiter in stripped:
            key, value = stripped.split(delimiter, 1)
            normalized = _normalize(key).rstrip(":")
            for label, _field in labels:
                if normalized == label:
                    value_tail = value.strip()
                    matched_field = True
                    break
            if matched_field:
                break
    if not matched_field:
        normalized = _normalize(stripped)
        for label, _field in labels:
            if normalized.startswith(label + " "):
                value_tail = stripped[len(label) :].strip(" :|\t")
                matched_field = True
                break
    identifier = re.match(r"^([A-Za-zА-Яа-я0-9][A-Za-zА-Яа-я0-9./-]{3,})\b", value_tail)
    if (
        not matched_field
        or identifier is None
        or not any(char.isdigit() for char in identifier.group(1))
    ):
        return None
    return "contract_ref", identifier.group(1)


def _section_for(fields: set[str]) -> NativeSection | None:
    if {"paid_on", "total"} <= fields and ("principal" in fields or "interest" in fields):
        return NativeSection.PAYMENTS
    if "due_on" in fields or ("total" in fields and "paid_on" in fields):
        return NativeSection.SCHEDULES
    if "effective_date" in fields and "balance_total" in fields:
        return NativeSection.DEBT_HISTORY
    if "effective_cost" in fields or "nominal_rate" in fields:
        return NativeSection.RATES
    if "credit_limit" in fields:
        return NativeSection.CREDIT_LIMITS
    if "rating" in fields:
        return NativeSection.CREDIT_RATING
    if "contract_ref" in fields or ("creditor" in fields and "status" in fields):
        return NativeSection.CONTRACTS
    if "balance_total" in fields or "status" in fields:
        return NativeSection.SUMMARY
    return None


def detect_header_schema(
    words: Sequence[PositionedWord], *, line_tolerance: float = 2.5, max_gap: float = 18.0
) -> HeaderSchema:
    """Detect labeled columns by word coordinates, not fixed text offsets."""
    candidates: list[tuple[int, NativeSection, float, tuple[tuple[str, float], ...]]] = []
    for line in group_words_by_line(words, tolerance=line_tolerance):
        clusters: list[list[PositionedWord]] = []
        for word in line:
            if not clusters or word.x0 - clusters[-1][-1].x1 > max_gap:
                clusters.append([word])
            else:
                clusters[-1].append(word)
        anchors: list[tuple[str, float]] = []
        for cluster in clusters:
            field = _phrase_field(" ".join(word.text for word in cluster))
            if field:
                anchors.append((field, sum(word.center_x for word in cluster) / len(cluster)))
        fields = {field for field, _ in anchors}
        section = _section_for(fields)
        if section is not None and len(anchors) >= 2:
            candidates.append((len(anchors), section, line[0].top, tuple(anchors)))
    if not candidates:
        raise ValueError("native table header not found")
    _, section, top, selected_anchors = max(
        candidates, key=lambda item: (item[0], -item[2])
    )
    if len({field for field, _ in selected_anchors}) != len(selected_anchors):
        raise ValueError("duplicate native table header column")
    return HeaderSchema(section, top, selected_anchors)


def _field_for_x(x: float, anchors: tuple[tuple[str, float], ...]) -> str:
    ordered = sorted(anchors, key=lambda item: item[1])
    for index, (field, center) in enumerate(ordered):
        left = float("-inf") if index == 0 else (ordered[index - 1][1] + center) / 2
        right = float("inf") if index == len(ordered) - 1 else (center + ordered[index + 1][1]) / 2
        if left <= x < right:
            return field
    raise ValueError("word falls outside native header columns")


def extract_positioned_rows(
    words: Sequence[PositionedWord],
    schema: HeaderSchema,
    *,
    page_number: int = 1,
    line_tolerance: float = 2.5,
) -> tuple[PositionedRow, ...]:
    """Read visual rows under a header; wrap continuation lines into prior cells."""
    rows: list[PositionedRow] = []
    for line in group_words_by_line(words, tolerance=line_tolerance):
        top = line[0].top
        if top <= schema.header_top + line_tolerance:
            continue
        cells: dict[str, list[str]] = {}
        for word in line:
            field = _field_for_x(word.center_x, schema.anchors)
            cells.setdefault(field, []).append(word.text)
        current = {key: " ".join(value).strip() for key, value in cells.items()}
        starts_record = any(
            key in current
            and (
                _FULL_DATE.search(current[key])
                or _PARTIAL_DATE.fullmatch(current[key])
            )
            for key in ("paid_on", "due_on", "effective_date")
        )
        if not starts_record and rows:
            previous = rows[-1]
            merged = dict(previous.cells)
            for key, value in current.items():
                merged[key] = " ".join(part for part in (merged.get(key, ""), value) if part)
            rows[-1] = PositionedRow(page_number, previous.top, merged)
        elif current:
            rows.append(PositionedRow(page_number, top, current))
    return tuple(rows)


def extract_multiline_cells(
    table_rows: Sequence[Sequence[str | None]],
    column_centers: Sequence[float],
    schema: HeaderSchema,
    *,
    page_number: int,
) -> tuple[PositionedRow, ...]:
    """Split vertically stacked values in a bounded table row by shared ordinal.

    A one-line cell can be a row-level label and is repeated. Any other
    unequal line counts are ambiguous and fail closed for that visual row.
    """
    output: list[PositionedRow] = []
    for row_index, cells in enumerate(table_rows, start=1):
        if len(cells) != len(column_centers):
            continue
        values = [
            [line.strip() for line in (cell or "").splitlines() if line.strip()]
            for cell in cells
        ]
        count = max((len(lines) for lines in values), default=0)
        if count == 0:
            continue
        if count == 1:
            records = [[lines[0] if lines else "" for lines in values]]
        elif any(len(lines) not in {0, 1, count} for lines in values):
            continue
        else:
            records = [
                [
                    "" if not lines else lines[0] if len(lines) == 1 else lines[index]
                    for lines in values
                ]
                for index in range(count)
            ]
        for ordinal, record in enumerate(records, start=1):
            mapped: dict[str, str] = {}
            for center, value in zip(column_centers, record, strict=True):
                if not value:
                    continue
                field = _field_for_x(center, schema.anchors)
                if field in mapped:
                    mapped[field] = " ".join((mapped[field], value))
                else:
                    mapped[field] = value
            if mapped:
                output.append(
                    PositionedRow(page_number, float(row_index) + ordinal / 1000, mapped)
                )
    return tuple(output)


def choose_section_rows(
    line_rows: tuple[PositionedRow, ...],
    multiline_rows: tuple[PositionedRow, ...],
    table_cells: Sequence[Sequence[str | None]],
) -> tuple[PositionedRow, ...]:
    """Prefer ordinal-aligned records when a bounded table stacks values.

    Baseline extraction sees labels and subheadings as rows in these layouts.
    The cell splitter is authoritative only when the PDF table cells actually
    contain vertically stacked text and it produced records.
    """
    has_stacked_cells = any(
        len([line for line in (cell or "").splitlines() if line.strip()]) > 1
        for row in table_cells
        for cell in row
    )
    line_density = sum(len(row.cells) for row in line_rows)
    multiline_density = sum(len(row.cells) for row in multiline_rows)
    if has_stacked_cells and multiline_rows and multiline_density > line_density:
        return multiline_rows
    return line_rows or multiline_rows


def extract_positioned_line_rows(
    words: Sequence[PositionedWord],
    schema: HeaderSchema,
    *,
    page_number: int,
    top: float,
    bottom: float,
    line_tolerance: float = 2.5,
) -> tuple[PositionedRow, ...]:
    """Treat each bounded visual baseline as a record in stacked table cells."""
    result: list[PositionedRow] = []
    bounded = tuple(word for word in words if top <= word.top < bottom)
    for line in group_words_by_line(bounded, tolerance=line_tolerance):
        if line[0].top <= schema.header_top + line_tolerance:
            continue
        cells: dict[str, list[str]] = {}
        for word in line:
            field = _field_for_x(word.center_x, schema.anchors)
            cells.setdefault(field, []).append(word.text)
        mapped = {key: " ".join(value).strip() for key, value in cells.items()}
        if mapped:
            result.append(PositionedRow(page_number, line[0].top, mapped))
    return tuple(result)


def extract_debt_history_rows(
    words: Sequence[PositionedWord],
    schema: HeaderSchema,
    *,
    page_number: int,
    source_contract_ref: str | None,
) -> tuple[NativeSectionRow, ...]:
    """Read the Credistory debt-history layout with a separate right date column.

    The native report groups balance components on the left and places the
    effective date in a separate right-side column. Table borders merge these
    groups, so this parser uses the four confirmed component header anchors and
    requires an explicit date and currency token on each emitted row.
    """
    if schema.section != NativeSection.SUMMARY or not {
        "balance_total",
        "principal",
        "interest",
        "other",
    } <= {field for field, _ in schema.anchors}:
        return ()
    anchors = tuple(sorted(schema.anchors, key=lambda item: item[1]))
    cutoff = anchors[-1][1] + 30
    output: list[NativeSectionRow] = []
    for row_number, line in enumerate(group_words_by_line(words), start=1):
        if line[0].top <= schema.header_top + 2.5:
            continue
        date_words = [
            word for word in line if word.x0 >= cutoff and _DATE_ONLY.fullmatch(word.text)
        ]
        if len(date_words) != 1:
            continue
        currency_values = {
            _CURRENCY_MARKERS[word.text.strip().casefold()]
            for word in line
            if word.text.strip().casefold() in _CURRENCY_MARKERS
        }
        if len(currency_values) != 1:
            continue
        grouped: dict[str, list[str]] = {}
        invalid_amount = False
        for word in line:
            if word in date_words or word.text.strip().casefold() in _CURRENCY_MARKERS:
                continue
            if word.x0 < anchors[0][1] - 25:
                continue
            if word.x0 >= cutoff:
                continue
            field_name = _field_for_x(word.center_x, schema.anchors)
            token = word.text.strip()
            if not _AMOUNT_PART.fullmatch(token):
                invalid_amount = True
                break
            grouped.setdefault(field_name, []).append(token)
        if invalid_amount:
            continue
        amounts: dict[str, str] = {}
        for field_name, parts in grouped.items():
            amount = "".join(parts)
            if not re.fullmatch(r"-?\d+(?:[,.]\d{1,2})?", amount):
                invalid_amount = True
                break
            amounts[field_name] = amount
        if invalid_amount or not amounts.get("balance_total"):
            continue
        cells = {
            **amounts,
            "currency": next(iter(currency_values)),
            "effective_date": date_words[0].text,
        }
        output.append(
            NativeSectionRow(
                NativeSection.DEBT_HISTORY,
                source_contract_ref,
                page_number,
                row_number,
                tuple(sorted(cells.items())),
            )
        )
    return tuple(output)


def parse_contract_summary_table(
    table_rows: Sequence[Sequence[str | None]], *, page_number: int
) -> tuple[NativeSectionRow, ...]:
    """Parse the report's compact summary rows by their own header columns."""
    header_index: int | None = None
    columns: dict[str, int] = {}
    for row_index, row in enumerate(table_rows[:12]):
        candidate: dict[str, int] = {}
        for column, cell in enumerate(row):
            text = _normalize(cell or "")
            if "задолж" in text and any(token in text for token in ("общая", "всего", "сумма")):
                candidate["balance_total"] = column
            if "статус" in text and "договора" in text:
                candidate["contract_status"] = column
        if "balance_total" in candidate or "contract_status" in candidate:
            header_index = row_index
            columns = candidate
            break
    if header_index is None:
        return ()

    output: list[NativeSectionRow] = []
    for row_index, row in enumerate(table_rows[header_index + 1 :], start=header_index + 2):
        cells: dict[str, str] = {}
        balance_index = columns.get("balance_total")
        if balance_index is not None and balance_index < len(row):
            raw_balance = (row[balance_index] or "").strip()
            matches = _SUMMARY_AMOUNT.findall(raw_balance)
            currencies = {
                code
                for marker, code in _CURRENCY_MARKERS.items()
                if re.search(re.escape(marker), raw_balance, re.IGNORECASE)
            }
            if len(matches) == 1 and len(currencies) == 1:
                cells["balance_total"] = re.sub(r"[ \u00a0\u202f]", "", matches[0])
                cells["currency"] = next(iter(currencies))
        status_column = columns.get("contract_status")
        if status_column is not None and status_column < len(row):
            raw_status = (row[status_column] or "").strip()
            status = _normalize(raw_status)
            if status in {
                "закрыт",
                "закрыто",
                "погашен",
                "исполнен",
                "прекращен",
                "прекращенный",
                "действует",
                "активен",
                "активный",
                "обслуживается",
                "открыт",
            }:
                cells["contract_status"] = raw_status
        if cells:
            output.append(
                NativeSectionRow(
                    NativeSection.SUMMARY,
                    None,
                    page_number,
                    row_index,
                    tuple(sorted(cells.items())),
                )
            )
    return tuple(output)


def extract_paginated_section_rows(
    page_words: Sequence[Sequence[PositionedWord]],
    *,
    expected_section: NativeSection,
    first_page_number: int = 1,
) -> tuple[PositionedRow, ...]:
    """Carry a confirmed table schema over pages that omit repeated headers.

    A different recognized section resets the carry state. Pages without a
    header are interpreted only while a matching section schema is active.
    """
    schema: HeaderSchema | None = None
    result: list[PositionedRow] = []
    for offset, words in enumerate(page_words):
        page_number = first_page_number + offset
        try:
            found = detect_header_schema(words)
        except ValueError:
            found = None
        if found is not None:
            if found.section != expected_section:
                schema = None
                continue
            schema = found
        elif schema is not None:
            schema = HeaderSchema(schema.section, float("-inf"), schema.anchors)
        if schema is not None:
            result.extend(
                extract_positioned_rows(words, schema, page_number=page_number)
            )
    return tuple(result)


def contract_anchor_ref(document_sha256: str, page_number: int, top: float) -> str:
    """Stable source-local reference for a visually explicit contract-card title."""
    if not re.fullmatch(r"[0-9a-f]{64}", document_sha256) or page_number < 1:
        raise ValueError("document hash and positive page are required")
    anchor = f"{document_sha256}\x1fcontract\x1f{page_number}\x1f{round(top, 1):.1f}"
    return hashlib.sha256(anchor.encode("ascii")).hexdigest()


def _positioned_words(words: Sequence[dict[str, object]]) -> tuple[PositionedWord, ...]:
    result: list[PositionedWord] = []
    for word in words:
        text = word.get("text")
        x0, top, x1, bottom = (
            word.get("x0"),
            word.get("top"),
            word.get("x1"),
            word.get("bottom"),
        )
        if (
            not isinstance(text, str)
            or not isinstance(x0, (int, float))
            or not isinstance(top, (int, float))
            or not isinstance(x1, (int, float))
            or not isinstance(bottom, (int, float))
        ):
            continue
        size = word.get("size", 0.0)
        result.append(
            PositionedWord(
                text,
                float(x0),
                float(top),
                float(x1),
                float(bottom),
                float(size) if isinstance(size, (int, float)) else 0.0,
            )
        )
    return tuple(result)


def _contract_anchors(
    words: Sequence[PositionedWord], document_sha256: str, page_number: int
) -> tuple[ContractAnchor, ...]:
    anchors: list[ContractAnchor] = []
    for line in group_words_by_line(words):
        text = _normalize(" ".join(word.text for word in line))
        size = max((word.font_size for word in line), default=0.0)
        # Native report detail cards use numbered, larger-font headings; the
        # ordinary label "Договор" inside a card is smaller and is not an anchor.
        if (
            not 8 <= page_number <= 42
            or line[0].x0 > 80
            or size < 8.5
            or not re.match(r"^\d+[.)]\s+", text)
            or not re.search(r"\b(?:ао|пао|ооо|банк|кб)\b", text)
        ):
            continue
        anchors.append(
            ContractAnchor(
                page_number,
                line[0].top,
                contract_anchor_ref(document_sha256, page_number, line[0].top),
            )
        )
    return tuple(anchors)


def _section_markers(words: Sequence[PositionedWord]) -> set[NativeSection]:
    markers: set[NativeSection] = set()
    lines = group_words_by_line(words)
    for line in lines:
        text = _normalize(" ".join(word.text for word in line))
        tokens = set(re.findall(r"[а-я0-9]+", text))
        if not text:
            continue
        if "рейтинг" in text or "скоринговый балл" in text:
            markers.add(NativeSection.CREDIT_RATING)
        if "фактические платежи" in text or "история платеж" in text:
            markers.add(NativeSection.PAYMENTS)
        if (
            "плановые платежи" in text
            or "график платеж" in text
            or "срок платежа" in text
            or {"срок", "платежа"} <= tokens
        ):
            markers.add(NativeSection.SCHEDULES)
        if (
            "история задолженности" in text
            or "история долга" in text
            or ("задолж" in text and ("сведения" in text or "состояние" in text))
        ):
            markers.add(NativeSection.DEBT_HISTORY)
        if "процентная ставка" in text or "полная стоимость кредита" in text or "пск" in text:
            markers.add(NativeSection.RATES)
        if "лимит" in text:
            markers.add(NativeSection.CREDIT_LIMITS)
        if "сведения о договоре" in text or "договоры" in text:
            markers.add(NativeSection.CONTRACTS)
        if (
            "сводная информация" in text
            or "сводные сведения" in text
            or "общее количество" in text
            or {"статус", "платежа", "задолженность"} <= tokens
        ):
            markers.add(NativeSection.SUMMARY)
    return markers


def extract_native_pdf(pdf: object, document_sha256: str) -> NativePdfExtraction:
    """Extract coordinate-bounded table records without assuming their meanings.

    `pdf` is a pdfplumber PDF. A table must contain a recognized header before
    any row is exposed; unmatched table text stays diagnostic-only.
    """
    pages = getattr(pdf, "pages", None)
    if not isinstance(pages, list):
        raise ValueError("unsupported native PDF handle")
    anchors: list[ContractAnchor] = []
    section_markers: set[NativeSection] = set()
    detected: list[tuple[int, int, HeaderSchema, tuple[PositionedWord, ...]]] = []
    unsupported: list[tuple[int, int]] = []
    table_count = 0
    field_candidates: list[tuple[str, str, int, float, int]] = []
    for page_number, page in enumerate(pages, start=1):
        page_words = _positioned_words(page.extract_words(extra_attrs=["size"]))
        section_markers.update(_section_markers(page_words))
        anchors.extend(_contract_anchors(page_words, document_sha256, page_number))
        if 8 <= page_number <= 42:
            for row_number, text_line in enumerate(page.extract_text_lines(), start=1):
                line_top = text_line.get("top")
                text = text_line.get("text")
                if not isinstance(line_top, (int, float)) or not isinstance(text, str):
                    continue
                candidate = _text_line_field_value(text)
                if candidate is not None and candidate[1]:
                    field_candidates.append(
                        (candidate[0], candidate[1], page_number, float(line_top), row_number)
                    )
            for row_number, line in enumerate(group_words_by_line(page_words), start=1):
                clusters: list[list[PositionedWord]] = []
                for word in line:
                    if not clusters or word.x0 - clusters[-1][-1].x1 > 18:
                        clusters.append([word])
                    else:
                        clusters[-1].append(word)
                for cluster_index, cluster in enumerate(clusters):
                    if cluster[0].x0 >= 200:
                        break
                    candidate = _field_and_tail(cluster)
                    if candidate is None:
                        continue
                    field, inline_value = candidate
                    if field == "contract_ref":
                        continue
                    following = next(
                        (
                            item
                            for item in clusters[cluster_index + 1 :]
                            if item[0].x0 >= cluster[-1].x1
                        ),
                        [],
                    )
                    value_words = (
                        [inline_value]
                        if inline_value
                        else [word.text for word in following]
                    )
                    if field in {
                        "contract_ref",
                        "creditor",
                        "contract_start_date",
                        "effective_date",
                        "balance_total",
                        "principal",
                        "interest",
                        "currency",
                        "credit_limit",
                        "nominal_rate",
                        "effective_cost",
                        "status",
                    } and value_words:
                        field_candidates.append(
                            (
                                field,
                                " ".join(value_words),
                                page_number,
                                line[0].top,
                                row_number,
                            )
                        )
        tables = page.find_tables()
        table_count += len(tables)
        for table_number, table in enumerate(tables, start=1):
            x0, top, x1, bottom = table.bbox
            words = tuple(
                word
                for word in page_words
                if x0 <= word.x0 and word.x1 <= x1 and top <= word.top <= bottom
            )
            try:
                schema = detect_header_schema(words)
            except ValueError:
                unsupported.append((page_number, table_number))
                continue
            detected.append((page_number, table_number, schema, words))

    all_anchors = tuple(sorted(anchors, key=lambda anchor: (anchor.page_number, anchor.top)))
    field_values = tuple(
        NativeFieldValue(
            field,
            value,
            next(
                (
                    anchor.source_contract_ref
                    for anchor in reversed(all_anchors)
                    if (anchor.page_number, anchor.top) < (page_number, top)
                ),
                None,
            ),
            page_number,
            row_number,
        )
        for field, value, page_number, top, row_number in field_candidates
    )
    rows: list[NativeSectionRow] = []
    for page_number, table_number, schema, words in detected:
        page = pages[page_number - 1]
        table = page.find_tables()[table_number - 1]
        preceding = [
            anchor
            for anchor in all_anchors
            if (anchor.page_number, anchor.top) < (page_number, schema.header_top)
        ]
        contract_ref = preceding[-1].source_contract_ref if preceding else None
        history_rows = extract_debt_history_rows(
            words,
            schema,
            page_number=page_number,
            source_contract_ref=contract_ref,
        )
        if history_rows:
            rows.extend(history_rows)
            continue
        cell_text = table.extract()
        table_rows: tuple[PositionedRow, ...] = ()
        multiline_rows: tuple[PositionedRow, ...] = ()
        for index, row_cells in enumerate(table.rows):
            if not row_cells.cells:
                continue
            boxes = [cell for cell in row_cells.cells if cell is not None]
            if not boxes:
                continue
            row_top = min(cell[1] for cell in boxes)
            if row_top <= schema.header_top + 2.5:
                continue
            row_bottom = max(cell[3] for cell in boxes)
            extracted = extract_positioned_line_rows(
                words,
                schema,
                page_number=page_number,
                top=row_top,
                bottom=row_bottom,
            )
            table_rows = (*table_rows, *extracted)
            if index < len(cell_text):
                centers = tuple(
                    (cell[0] + cell[2]) / 2 for cell in row_cells.cells if cell
                )
                values = tuple(
                    cell_text[index][cell_index]
                    for cell_index, cell in enumerate(row_cells.cells)
                    if cell
                )
                multiline_rows = (
                    *multiline_rows,
                    *extract_multiline_cells(
                        (values,), centers, schema, page_number=page_number
                    ),
                )
        table_rows = choose_section_rows(table_rows, multiline_rows, cell_text)
        if not table_rows:
            table_rows = extract_positioned_rows(words, schema, page_number=page_number)
        if not table_rows:
            unsupported.append((page_number, table_number))
            continue
        rows.extend(
            NativeSectionRow(
                schema.section,
                contract_ref,
                row.page_number,
                row_number,
                tuple(sorted(row.cells.items())),
            )
            for row_number, row in enumerate(table_rows, start=1)
        )
    summary_rows: list[NativeSectionRow] = []
    table_settings = {"vertical_strategy": "text", "horizontal_strategy": "text"}
    for page_number, page in enumerate(pages, start=1):
        if not 8 <= page_number <= 42:
            continue
        summary_crop = page.crop((24, 90, min(571.0, float(page.width)), 310))
        for table in summary_crop.find_tables(table_settings):
            table_cells = table.extract() or []
            summary_rows.extend(
                parse_contract_summary_table(table_cells, page_number=page_number)
            )
    rows.extend(summary_rows)
    return NativePdfExtraction(
        len(pages),
        table_count,
        all_anchors,
        tuple(rows),
        tuple(unsupported),
        tuple(sorted(section_markers, key=lambda section: section.value)),
        field_values,
    )

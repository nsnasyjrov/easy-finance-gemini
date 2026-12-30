"""Passive, in-memory capture of normal T-Bank browser responses."""

from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol, cast
from urllib.parse import urljoin, urlsplit

from easy_finance.account_targets import PRIORITY_ACCOUNTS
from easy_finance.auth.browser_diagnostics import navigation_error_category
from easy_finance.auth.policy import AuthorizationPolicy, AuthorizationSource
from easy_finance.build_info import get_build_info
from easy_finance.models import (
    BalanceSnapshot,
    BankAccount,
    Direction,
    InstitutionId,
    Transaction,
)
from easy_finance.services.schema_inspector import SchemaInputError, inspect_json_value

ACCOUNTS_PATH = "/api/common/v1/accounts_light_ib"
OPERATIONS_PATH = "/mybank/api/operations/timeline/public/legacy/v1/operations"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 150_000
_COLLECTION_KEYS = {
    "operations": {"operations", "operationlist", "transactions", "items"},
}
_SETTLED_STATUSES = {
    "booked",
    "completed",
    "confirmed",
    "done",
    "executed",
    "posted",
    "succeeded",
}
_AUTH_FAILURE_CODES = {
    "authrequired",
    "authenticationrequired",
    "notauthorized",
    "sessionexpired",
    "unauthorized",
}
_ACCESS_BLOCK_CODES = {
    "accessdenied",
    "antifraud",
    "antifraudcheck",
    "captcha",
    "challenge",
    "forbidden",
    "securitychallenge",
    "securitycheck",
}


def _is_financial_api_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == "www.tbank.ru"
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
        and parsed.path in {ACCOUNTS_PATH, OPERATIONS_PATH}
    )


class CaptureRequest(Protocol):
    method: str


class CaptureResponse(Protocol):
    request: CaptureRequest
    url: str
    status: int
    headers: Mapping[str, str]

    def body(self) -> bytes: ...


@dataclass(frozen=True)
class CapturedAccount:
    account: BankAccount
    balance: BalanceSnapshot | None
    credit_debt: Decimal | None
    debt_currency: str | None
    money_amount: Decimal | None = None
    money_amount_currency: str | None = None
    debt_amount: Decimal | None = None
    debt_balance: Decimal | None = None
    credit_limit: Decimal | None = None
    current_minimal_payment: Decimal | None = None
    next_payment_amount: Decimal | None = None
    next_payment_date: datetime | None = None
    grace_period_end_date: datetime | None = None
    remaining_payments_count: int | None = None
    past_due_debt: Decimal | None = None
    goal_amount: Decimal | None = None
    debt_amount_currency: str | None = None
    debt_balance_currency: str | None = None
    credit_limit_currency: str | None = None
    current_minimal_payment_currency: str | None = None
    next_payment_currency: str | None = None
    past_due_debt_currency: str | None = None
    goal_amount_currency: str | None = None
    own_funds: Decimal | None = None
    own_funds_currency: str | None = None


@dataclass(frozen=True)
class CapturedOperation:
    transaction: Transaction
    row_identifier: str | None
    amount_value: Decimal
    account_amount: Decimal | None
    account_currency: str | None
    cashback_amount: Decimal | None
    operation_type: str | None
    status: str | None
    description: str | None
    category_info_present: bool
    brand_present: bool | None


@dataclass
class DatasetStatus:
    status: str = "not_captured"
    received_at: datetime | None = None
    message: str | None = None


@dataclass
class SyncLifecycle:
    authorization_state: str = "not_checked"
    authorization_at: datetime | None = None
    operations_navigation_state: str = "not_started"
    operations_navigation_at: datetime | None = None
    operations_response_state: str = "not_received"
    operations_response_at: datetime | None = None
    persistence_state: str = "not_started"
    persistence_at: datetime | None = None
    browser_session_state: str = "not_started"
    browser_session_closed_at: datetime | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "authorization_state": self.authorization_state,
            "authorization_at": self.authorization_at.isoformat()
            if self.authorization_at else None,
            "operations_navigation_state": self.operations_navigation_state,
            "operations_navigation_at": self.operations_navigation_at.isoformat()
            if self.operations_navigation_at else None,
            "operations_response_state": self.operations_response_state,
            "operations_response_at": self.operations_response_at.isoformat()
            if self.operations_response_at else None,
            "persistence_state": self.persistence_state,
            "persistence_at": self.persistence_at.isoformat()
            if self.persistence_at else None,
            "browser_session_state": self.browser_session_state,
            "browser_session_closed_at": self.browser_session_closed_at.isoformat()
            if self.browser_session_closed_at else None,
        }


@dataclass
class ResponseDiagnostics:
    endpoint: str
    http_status: int
    content_type: str
    body_size_bytes: int | None = None
    root_json_type: str | None = None
    root_known_fields: dict[str, str] | None = None
    account_known_field_types: dict[str, str] | None = None
    operation_known_field_types: dict[str, str] | None = None
    known_field_shapes: dict[str, str] | None = None
    conflicting_field_paths: dict[str, int] | None = None
    validation_error_category: str | None = None
    json_nodes_processed: int | None = None


class CapturePayloadError(ValueError):
    """An expected bank response did not match a usable JSON shape."""

    def __init__(self, category: str, *, field_paths: tuple[str, ...] = ()) -> None:
        super().__init__(category)
        self.category = category
        self.field_paths = field_paths


def _normalise_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


class _InvalidJsonConstant(ValueError):
    """Marker only; never carries response content."""


class _DuplicateJsonKey(ValueError):
    """Marker only; never carries response content."""


class _JsonTreeError(Exception):
    """Tree validation failure with a fixed safe category and processed node count."""

    def __init__(self, category: str, nodes: int) -> None:
        super().__init__(category)
        self.category = category
        self.nodes = nodes


def _reject_json_constant(value: str) -> None:
    raise _InvalidJsonConstant("invalid_json_constant")


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey("duplicate_json_key")
        result[key] = value
    return result


def _validate_tree(value: object) -> int:
    """Validate structure; return processed node count or raise _JsonTreeError."""
    nodes = 0

    def visit(item: object, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > MAX_JSON_DEPTH:
            raise _JsonTreeError("json_depth_limit", nodes)
        if nodes > MAX_JSON_NODES:
            raise _JsonTreeError("json_node_limit", nodes)
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or len(key) > 1024:
                    raise _JsonTreeError("json_tree_invalid", nodes)
                visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                visit(child, depth + 1)
        elif isinstance(item, str) and len(item) > MAX_RESPONSE_BYTES:
            raise _JsonTreeError("json_tree_invalid", nodes)
        elif item is not None and not isinstance(item, (str, bool, int, Decimal)):
            raise _JsonTreeError("json_tree_invalid", nodes)

    visit(value, 0)
    return nodes


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, Decimal)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported"


def _safe_key_types(value: object, aliases: Mapping[str, set[str]]) -> dict[str, str]:
    """Return only fixed, known field labels and JSON types; never values or arbitrary keys."""
    found: dict[str, set[str]] = defaultdict(set)

    def visit(item: object, depth: int) -> None:
        if depth > MAX_JSON_DEPTH:
            return
        if isinstance(item, dict):
            for key, child in item.items():
                normalised = _normalise_key(key)
                for label, accepted in aliases.items():
                    if normalised in accepted:
                        found[label].add(_json_type(child))
                visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item[:1]:
                visit(child, depth + 1)

    visit(value, 0)
    return {key: ",".join(sorted(types)) for key, types in sorted(found.items())}


def _safe_content_type(headers: Mapping[str, str]) -> str:
    raw = headers.get("content-type", "")
    media_type = raw.split(";", maxsplit=1)[0].strip().casefold()
    is_valid = re.fullmatch(r"[a-z0-9.+-]{1,48}/[a-z0-9.+-]{1,48}", media_type)
    return media_type if is_valid else "other"


_ROOT_DIAGNOSTIC_FIELDS = {
    "payload": {"payload"},
    "accounts": {"accounts", "accountlist", "accountslist"},
    "operations": {"operations", "operationlist", "transactions", "items"},
    "data": {"data"},
    "result": {"result"},
}
_ACCOUNT_DIAGNOSTIC_FIELDS = {
    "id": {_normalise_key(key) for key in ("id", "accountId", "account_id", "ucid")},
    "name": {_normalise_key(key) for key in ("name", "accountName", "productName")},
    "account_type": {_normalise_key(key) for key in ("accountType", "type", "productType")},
    "currency": {_normalise_key(key) for key in ("currency", "currencyCode", "currencyName")},
    "available_balance": {_normalise_key("availableBalance")},
    "money_amount": {_normalise_key("moneyAmount")},
    "debt_amount": {_normalise_key("debtAmount")},
    "debt_balance": {_normalise_key("debtBalance")},
    "current_minimal_payment": {_normalise_key("currentMinimalPayment")},
    "next_payment_amount": {_normalise_key("nextPaymentAmount")},
    "past_due_debt": {_normalise_key("pastDueDebt")},
    "goal_amount": {_normalise_key("goalAmount")},
    "own_funds": {_normalise_key(key) for key in ("ownFunds", "ownBalance")},
    "credit_limit": {_normalise_key(key) for key in ("creditLimit", "availableCreditLimit")},
    "credit_debt": {
        _normalise_key(key) for key in ("creditDebt", "creditDebtAmount")
    },
    "account_number": {_normalise_key(key) for key in ("accountNumber", "number", "pan")},
}
_OPERATION_DIAGNOSTIC_FIELDS = {
    "id": {_normalise_key("id")},
    "operation_id": {
        _normalise_key(key)
        for key in ("operationId", "operation_id", "bankOperationId")
    },
    "account": {_normalise_key("account")},
    "account_id": {_normalise_key(key) for key in ("accountId", "account_id")},
    "amount": {_normalise_key(key) for key in ("amount", "operationAmount", "sum")},
    "currency": {_normalise_key(key) for key in ("currency", "currencyCode", "currencyName")},
    "date": {_normalise_key(key) for key in ("occurredAt", "operationDate", "date", "createdAt")},
    "status": {_normalise_key(key) for key in ("status", "operationStatus")},
    "direction": {
        _normalise_key(key)
        for key in ("direction", "operationDirection", "operationType", "flow", "type")
    },
}
_NESTED_VALUE_LABELS = {
    "amount": "amount",
    "sum": "sum",
    "value": "value",
    "currency": "currency",
    "currencycode": "currency_code",
    "code": "code",
    "isocode": "iso_code",
    "date": "date",
    "operationdate": "operation_date",
    "occurredat": "occurred_at",
    "createdat": "created_at",
    "status": "status",
    "operationstatus": "operation_status",
    "accountid": "account_id",
    "operationid": "operation_id",
    "id": "id",
    "direction": "direction",
    "type": "type",
}


def _safe_field_shapes(value: object, endpoint: str) -> dict[str, str]:
    aliases = _ACCOUNT_DIAGNOSTIC_FIELDS if endpoint == "accounts" else _OPERATION_DIAGNOSTIC_FIELDS
    found: dict[str, set[str]] = defaultdict(set)
    top_labels = set(aliases)
    rows = value if isinstance(value, list) else []
    object_rows = [row for row in rows[:20] if isinstance(row, Mapping)]
    for label in top_labels:
        present = False
        for row in object_rows:
            for key, child in row.items():
                if _normalise_key(key) in aliases[label]:
                    present = True
                    found[f"{endpoint}.{label}"].add(_json_type(child))
                    _nested_shapes(child, f"{endpoint}.{label}", found, 0)
        if object_rows and not present:
            found[f"{endpoint}.{label}"].add("missing")
    return {path: ",".join(sorted(types)) for path, types in sorted(found.items())}


def _nested_shapes(value: object, path: str, found: dict[str, set[str]], depth: int) -> None:
    if depth >= 5:
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            label = _NESTED_VALUE_LABELS.get(_normalise_key(str(key)))
            next_path = f"{path}.{label}" if label else f"{path}.nested"
            if label:
                found[next_path].add(_json_type(child))
            _nested_shapes(child, next_path, found, depth + 1)
    elif isinstance(value, list):
        for child in value[:3]:
            _nested_shapes(child, path, found, depth + 1)


def _decode_response(
    body: bytes, diagnostics: ResponseDiagnostics | None = None
) -> dict[str, object]:
    if diagnostics is not None:
        diagnostics.body_size_bytes = len(body)
    if len(body) > MAX_RESPONSE_BYTES:
        raise CapturePayloadError("response_size_limit")
    try:
        value = json.loads(
            body,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_pairs,
        )
        if diagnostics is not None:
            diagnostics.root_json_type = _json_type(value)
            if isinstance(value, dict):
                diagnostics.root_known_fields = {
                    label: _json_type(child)
                    for key, child in value.items()
                    for label, accepted in _ROOT_DIAGNOSTIC_FIELDS.items()
                    if _normalise_key(key) in accepted
                }
        nodes_processed = _validate_tree(value)
        if diagnostics is not None:
            diagnostics.json_nodes_processed = nodes_processed
    except _JsonTreeError as tree_error:
        if diagnostics is not None:
            diagnostics.json_nodes_processed = tree_error.nodes
        raise CapturePayloadError(tree_error.category) from None
    except _DuplicateJsonKey:
        raise CapturePayloadError("duplicate_json_key") from None
    except _InvalidJsonConstant:
        raise CapturePayloadError("invalid_json_constant") from None
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidOperation, RecursionError, ValueError):
        raise CapturePayloadError("json_decode_error") from None
    if not isinstance(value, dict):
        raise CapturePayloadError("unexpected_root_shape")
    if diagnostics is not None:
        field_aliases = (
            _ACCOUNT_DIAGNOSTIC_FIELDS
            if diagnostics.endpoint == "accounts"
            else _OPERATION_DIAGNOSTIC_FIELDS
        )
        known_types = _safe_key_types(value, field_aliases)
        if diagnostics.endpoint == "accounts":
            diagnostics.account_known_field_types = known_types
        else:
            diagnostics.operation_known_field_types = known_types
    return value


def _diagnostics_summary(value: ResponseDiagnostics | None) -> dict[str, object] | None:
    if value is None:
        return None
    return {
        "endpoint": value.endpoint,
        "http_status": value.http_status,
        "content_type": value.content_type,
        "body_size_bytes": value.body_size_bytes,
        "root_json_type": value.root_json_type,
        "json_nodes_processed": value.json_nodes_processed,
        "root_known_fields": value.root_known_fields,
        "known_field_types": (
            value.account_known_field_types
            if value.endpoint == "accounts"
            else value.operation_known_field_types
        ),
        "known_field_shapes": value.known_field_shapes,
        "conflicting_field_paths": value.conflicting_field_paths,
        "validation_error_category": value.validation_error_category,
    }


def _response_failure(value: object) -> str | None:
    code_keys = {"code", "errorcode", "resultcode", "sessionstatus"}
    flag_keys = {"antifraud", "captcha", "challenge", "securitychallenge"}
    if isinstance(value, dict):
        for key, child in value.items():
            normal_key = _normalise_key(key)
            if normal_key in code_keys and isinstance(child, str):
                normal_code = _normalise_key(child)
                if normal_code in _AUTH_FAILURE_CODES:
                    return "session_expired"
                if normal_code in _ACCESS_BLOCK_CODES:
                    return "access_denied"
            if normal_key in flag_keys and child is True:
                return "access_denied"
            failure = _response_failure(child)
            if failure:
                return failure
    elif isinstance(value, list):
        for item in value:
            failure = _response_failure(item)
            if failure:
                return failure
    return None


def _find_collections(value: object, keys: set[str]) -> list[list[object]]:
    found: list[list[object]] = []

    def visit(item: object, depth: int) -> None:
        if depth > MAX_JSON_DEPTH:
            return
        if isinstance(item, dict):
            for key, child in item.items():
                if _normalise_key(key) in keys and isinstance(child, list):
                    found.append(child)
                else:
                    visit(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                visit(child, depth + 1)

    visit(value, 0)
    return found


def _contains_true(value: object, key_name: str) -> bool:
    wanted = _normalise_key(key_name)
    if isinstance(value, dict):
        for key, child in value.items():
            if _normalise_key(key) == wanted and child is True:
                return True
            if _contains_true(child, key_name):
                return True
        return False
    if isinstance(value, list):
        return any(_contains_true(item, key_name) for item in value)
    return False


def _field(
    row: Mapping[str, object], *aliases: str, path: str = "$"
) -> object | None:
    wanted = {_normalise_key(alias) for alias in aliases}
    matches = [value for key, value in row.items() if _normalise_key(key) in wanted]
    present = [value for value in matches if value is not None]
    if not present:
        return None
    if len(present) > 1 and any(value != present[0] for value in present[1:]):
        matched_paths = tuple(
            sorted(f"{path}.{key}" for key in row if _normalise_key(key) in wanted)
        )
        raise CapturePayloadError("ambiguous_field", field_paths=matched_paths)
    return present[0]


def _text(value: object | None, *, max_length: int = 256) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (str, int, Decimal)):
        text = str(value).strip()
        if text and len(text) <= max_length:
            return text
    return None


def _money(value: object | None, *, path: str = "$") -> Decimal | None:
    for _ in range(5):
        if not isinstance(value, Mapping):
            break
        value = _field(value, "amount", "value", "sum", path=path)
    if isinstance(value, bool) or value is None or isinstance(value, float):
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or len(amount.as_tuple().digits) > 36:
        return None
    if amount and abs(amount.adjusted()) > 18:
        return None
    return amount


def _confirmed_money(value: object | None, *, path: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CapturePayloadError("invalid_money_field")
    if "value" not in value:
        return _money(value, path=path)
    raw = value["value"]
    if raw is None:
        return None
    if isinstance(raw, Mapping):
        return _money(value, path=path)
    if isinstance(raw, bool) or not isinstance(raw, (int, Decimal)):
        raise CapturePayloadError("invalid_money_field")
    result = _money(raw, path=f"{path}.value")
    if result is None:
        raise CapturePayloadError("invalid_money_field")
    return result


def _optional_money(
    item: Mapping[str, object], key: str, *, path: str = "$"
) -> Decimal | None:
    raw = _field(item, key)
    if raw is None:
        return None
    amount = _money(raw, path=f"{path}.{key}")
    if amount is None:
        raise CapturePayloadError("invalid_money_field")
    return amount


def _currency(
    row: Mapping[str, object], nested_amount: object | None = None, *, path: str = "$"
) -> str | None:
    raw = None
    if isinstance(nested_amount, Mapping):
        nested_value: object = nested_amount
        for _ in range(5):
            if not isinstance(nested_value, Mapping):
                break
            raw = _field(
                nested_value,
                "currency",
                "currencyCode",
                "currencyName",
                path=path,
            )
            if raw is not None:
                break
            nested_value = _field(
                nested_value, "amount", "value", "sum", path=path
            )
    if raw is None:
        raw = _field(row, "currency", "currencyCode", "currencyName", path=path)
    if isinstance(raw, Mapping):
        currency_object = raw
        accepted = {"code", "strcode", "currencycode", "isocode"}
        code_pairs = [
            (key, _normalise_currency(child))
            for key, child in currency_object.items()
            if _normalise_key(key) in accepted
        ]
        codes = [(key, code) for key, code in code_pairs if code is not None]
        if codes:
            if any(code != codes[0][1] for _, code in codes[1:]):
                field_paths = tuple(
                    sorted(f"{path}.currency.{key}" for key, _ in codes)
                )
                raise CapturePayloadError("ambiguous_field", field_paths=field_paths)
            return codes[0][1]
        raw = _field(
            currency_object,
            "currencyName",
            "name",
            "value",
            path=f"{path}.currency",
        )
    return _normalise_currency(raw)


def _normalise_currency(value: object | None) -> str | None:
    text = _text(value, max_length=3)
    if not text or not re.fullmatch(r"(?:[A-Za-z]{3}|[0-9]{3})", text):
        return None
    normalised = text.upper()
    numeric_codes = {
        "643": "RUB",
        "840": "USD",
        "978": "EUR",
        "156": "CNY",
        "985": "PLN",
    }
    return numeric_codes.get(normalised) if normalised.isdigit() else normalised


def _parse_time(value: object | None) -> datetime | None:
    text = _text(value, max_length=64)
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.utcoffset() is not None else None


def _datetime_from_unix_milliseconds(value: object | None) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return None
    milliseconds = Decimal(value)
    if not milliseconds.is_finite() or milliseconds != milliseconds.to_integral_value():
        return None
    seconds = int(milliseconds // 1000)
    remainder = int(milliseconds - seconds * 1000)
    try:
        return datetime.fromtimestamp(seconds, UTC) + timedelta(milliseconds=remainder)
    except (OverflowError, OSError, ValueError):
        return None


def _optional_milliseconds(item: Mapping[str, object], key: str) -> datetime | None:
    value = _field(item, key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise CapturePayloadError("invalid_date_field")
    milliseconds = _field(value, "milliseconds")
    if milliseconds is None:
        raise CapturePayloadError("invalid_date_field")
    result = _datetime_from_unix_milliseconds(milliseconds)
    if result is None:
        raise CapturePayloadError("invalid_date_field")
    return result


def _optional_count(item: Mapping[str, object], key: str) -> int | None:
    value = _field(item, key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise CapturePayloadError("invalid_count_field")
    count = Decimal(value)
    if count < 0 or count != count.to_integral_value():
        raise CapturePayloadError("invalid_count_field")
    return int(count)


def _optional_string(item: Mapping[str, object], key: str, *, max_length: int = 256) -> str | None:
    value = _field(item, key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CapturePayloadError("invalid_string_field")
    result = value.strip()
    if len(result) > max_length:
        raise CapturePayloadError("invalid_string_field")
    return result or None


def mask_identifier(value: str) -> str:
    visible = "".join(character for character in value if character.isalnum())
    return f"••••{visible[-4:]}" if visible else "••••"


def _safe_label(value: str) -> str:
    def mask_match(match: re.Match[str]) -> str:
        digits = "".join(character for character in match.group() if character.isdigit())
        return f"••••{digits[-4:]}"

    return re.sub(r"(?<!\d)(?:\d[ -]?){5,}\d(?!\d)", mask_match, value[:120])


def _safe_operation_description(operation: CapturedOperation) -> str | None:
    description = operation.description
    if description is None:
        return None
    for identifier in (
        operation.transaction.account_id,
        operation.transaction.bank_operation_id,
    ):
        if identifier:
            description = description.replace(identifier, mask_identifier(identifier))
    return _safe_label(description)


def _account_rows(
    payload: dict[str, object], *, missing_currency_candidates: dict[str, int] | None = None,
) -> tuple[list[CapturedAccount], int, int, dict[str, int]]:
    collection = payload.get("payload")
    if not isinstance(collection, list):
        raise CapturePayloadError("payload_not_array")
    captured_at = datetime.now(UTC)
    parsed: list[CapturedAccount] = []
    incomplete_rows = 0
    missing_balances = 0
    rejection_counts: dict[str, int] = {}

    def reject(category: str) -> None:
        rejection_counts[category] = rejection_counts.get(category, 0) + 1

    seen_account_ids: set[str] = set()
    for item in collection:
        if not isinstance(item, Mapping):
            incomplete_rows += 1
            reject("non_object_row")
            continue
        try:
            account_id = _text(_field(item, "id", "accountId", "account_id", "ucid"))
            name = _text(_field(item, "name", "accountName", "productName"))
            account_type = _text(_field(item, "accountType", "type", "productType"))
            amount_value = _field(item, "availableBalance")
            amount = _optional_money(item, "availableBalance")
            money_amount_value = _field(item, "moneyAmount")
            money_amount = _optional_money(item, "moneyAmount")
            money_amount_currency = _currency({}, money_amount_value)
            try:
                own_value = _field(item, "ownFunds", "ownBalance")
                own_funds = _money(own_value)
                own_currency = _currency({}, own_value) if own_funds is not None else None
            except CapturePayloadError:
                own_funds, own_currency = None, None
            # A monetary field may have a different denomination from the account.
            currency = _currency(item)
            missing_fields = []
            if account_id is None:
                missing_fields.append("missing_or_invalid_id")
            if name is None:
                missing_fields.append("missing_name")
            if account_type is None:
                missing_fields.append("missing_account_type")
            if currency is None:
                missing_fields.append("missing_currency")
            if missing_fields:
                if ("missing_currency" in missing_fields and missing_currency_candidates is not None
                        and account_id is not None):
                    for target in PRIORITY_ACCOUNTS:
                        if name == target.name and account_type == target.account_type:
                            missing_currency_candidates[target.key] = (
                                missing_currency_candidates.get(target.key, 0) + 1
                            )
                incomplete_rows += 1
                for category in missing_fields:
                    reject(category)
                continue
            assert account_id is not None
            assert name is not None
            assert account_type is not None
            assert currency is not None
            if account_id in seen_account_ids:
                raise CapturePayloadError("duplicate_account_id")
            seen_account_ids.add(account_id)

            if amount is None:
                missing_balances += 1
            number = _text(_field(item, "accountNumber", "number", "pan"))
            masked_number = mask_identifier(number) if number else None
            account = BankAccount(
                id=account_id,
                connection_id="tbank",
                institution_id=InstitutionId.TBANK,
                name=name,
                account_type=account_type,
                currency=currency,
                account_number_masked=masked_number,
            )
            balance = (
                BalanceSnapshot(
                    account_id=account.id,
                    amount=amount,
                    currency=_currency({}, amount_value) or currency,
                    as_of=captured_at,
                )
                if amount is not None
                else None
            )
            debt_value = _field(item, "creditDebt", "creditDebtAmount")
            debt = _money(debt_value)
            debt_currency = _currency(item, debt_value) if debt is not None else None
            debt_amount = _optional_money(item, "debtAmount")
            debt_balance = _optional_money(item, "debtBalance")
            credit_limit = _optional_money(item, "creditLimit")
            current_minimal_payment = _optional_money(item, "currentMinimalPayment")
            next_payment_amount = _optional_money(item, "nextPaymentAmount")
            next_payment_date = _optional_milliseconds(item, "nextPaymentDate")
            grace_period_end_date = _optional_milliseconds(item, "gracePeriodEndDate")
            remaining_payments_count = _optional_count(item, "remainingPaymentsCount")
            past_due_debt = _optional_money(item, "pastDueDebt")
            goal_amount = _optional_money(item, "goalAmount")
            if debt_value is not None and debt is None:
                incomplete_rows += 1
                reject("invalid_legacy_credit_debt")
            parsed.append(
                CapturedAccount(
                    account=account,
                    balance=balance,
                    credit_debt=debt,
                    debt_currency=debt_currency,
                    money_amount=money_amount,
                    money_amount_currency=money_amount_currency,
                    own_funds=own_funds,
                    own_funds_currency=own_currency,
                    debt_amount=debt_amount,
                    debt_balance=debt_balance,
                    credit_limit=credit_limit,
                    current_minimal_payment=current_minimal_payment,
                    next_payment_amount=next_payment_amount,
                    next_payment_date=next_payment_date,
                    grace_period_end_date=grace_period_end_date,
                    remaining_payments_count=remaining_payments_count,
                    past_due_debt=past_due_debt,
                    goal_amount=goal_amount,
                    debt_amount_currency=_currency({}, _field(item, "debtAmount")),
                    debt_balance_currency=_currency({}, _field(item, "debtBalance")),
                    credit_limit_currency=_currency({}, _field(item, "creditLimit")),
                    current_minimal_payment_currency=_currency(
                        {}, _field(item, "currentMinimalPayment")
                    ),
                    next_payment_currency=_currency({}, _field(item, "nextPaymentAmount")),
                    past_due_debt_currency=_currency({}, _field(item, "pastDueDebt")),
                    goal_amount_currency=_currency({}, _field(item, "goalAmount")),
                )
            )
        except CapturePayloadError as error:
            if error.category == "duplicate_account_id":
                raise
            incomplete_rows += 1
            reject(error.category)
        except ValueError:
            incomplete_rows += 1
            reject("invalid_account_row")
    return parsed, incomplete_rows, missing_balances, rejection_counts


def _direction(value: object | None) -> Direction:
    raw = _text(value, max_length=40)
    normalised = raw.casefold() if raw else ""
    if normalised in {"in", "income", "incoming", "credit", "deposit"}:
        return Direction.IN
    if normalised in {"out", "expense", "outgoing", "debit", "withdrawal"}:
        return Direction.OUT
    return Direction.UNKNOWN


def _operation_identifier(item: Mapping[str, object]) -> str | None:
    # Generic id may identify the response row; only operationId identifies the operation.
    value = item.get("operationId")
    if value is None:
        value = item.get("operation_id")
    if value is None:
        value = item.get("bankOperationId")
    if isinstance(value, Mapping):
        value = value.get("value")
    return _text(value)


def _uses_observed_flow_fields(operation: CapturedOperation) -> bool:
    operation_type = operation.operation_type.casefold() if operation.operation_type else ""
    status = operation.status.casefold() if operation.status else ""
    return operation_type in {"debit", "credit"} or status in {"ok", "failed"}


def _flow_classification(operation: CapturedOperation) -> str:
    operation_type = operation.operation_type.casefold() if operation.operation_type else ""
    status = operation.status.casefold() if operation.status else ""
    if status == "failed":
        return "excluded_failed_status"
    if status != "ok":
        return "excluded_unknown_status"
    if operation_type == "debit":
        return "unclassified_debit"
    if operation_type == "credit":
        return "unclassified_credit"
    return "excluded_unknown_type"


def _transaction_rows(
    payload: dict[str, object],
) -> tuple[list[CapturedOperation], int, bool, dict[str, int], dict[str, int]]:
    collection = payload.get("payload")
    if not isinstance(collection, list):
        raise CapturePayloadError("payload_not_array")
    parsed: list[CapturedOperation] = []
    invalid_rows = 0
    has_more = False
    rejection_counts = {
        "missing_or_invalid_account_id": 0,
        "missing_or_invalid_amount": 0,
        "missing_or_invalid_currency": 0,
        "missing_or_invalid_date": 0,
        "non_object_row": 0,
        "ambiguous_field": 0,
        "duplicate_operation": 0,
        "other_row_error": 0,
    }
    conflicting_field_paths: dict[str, int] = {}
    has_more = _contains_true(payload, "hasMore") or _contains_true(payload, "hasNextPage")
    seen: dict[tuple[str, str], CapturedOperation] = {}
    for item in collection:
        if not isinstance(item, Mapping):
            invalid_rows += 1
            rejection_counts["non_object_row"] += 1
            continue
        try:
            operation_id = _operation_identifier(item)
            account_value = (
                item.get("account")
                if "account" in item
                else _field(
                    item,
                    "accountId",
                    "account_id",
                    path="operations[]",
                )
            )
            if account_value is not None and not isinstance(account_value, str):
                raise CapturePayloadError("invalid_account_identifier")
            account_id = _text(account_value)
            amount_value = item.get("amount")
            if amount_value is None:
                amount_value = _field(
                    item,
                    "operationAmount",
                    "sum",
                    path="operations[]",
                )
            signed_amount = _confirmed_money(
                amount_value,
                path="operations[].amount",
            )
            currency = _currency({}, amount_value, path="operations[].amount")
            operation_time = item.get("operationTime")
            if operation_time is not None:
                if not isinstance(operation_time, Mapping):
                    raise CapturePayloadError("invalid_date_field")
                occurred_at = _datetime_from_unix_milliseconds(
                    operation_time.get("milliseconds")
                )
            else:
                occurred_at = _parse_time(
                    _field(item, "occurredAt", "operationDate", "date", "createdAt")
                )
            row_errors = []
            if account_id is None:
                row_errors.append("missing_or_invalid_account_id")
            if signed_amount is None:
                row_errors.append("missing_or_invalid_amount")
            if currency is None:
                row_errors.append("missing_or_invalid_currency")
            if occurred_at is None:
                row_errors.append("missing_or_invalid_date")
            if row_errors:
                for category in row_errors:
                    rejection_counts[category] += 1
                invalid_rows += 1
                continue
            assert account_id is not None
            assert signed_amount is not None
            assert currency is not None
            assert occurred_at is not None
            account_amount_value = item.get("accountAmount")
            account_amount = _confirmed_money(
                account_amount_value,
                path="operations[].accountAmount",
            )
            account_currency = _currency(
                {}, account_amount_value, path="operations[].accountAmount"
            )
            cashback_amount = _confirmed_money(
                item.get("cashbackAmount"),
                path="operations[].cashbackAmount",
            )
            operation_type = _optional_string(item, "type", max_length=80)
            status = _optional_string(item, "status", max_length=80)
            description = _optional_string(item, "description", max_length=1024)
            category_info = _field(item, "categoryInfo")
            if category_info is not None and not isinstance(category_info, Mapping):
                raise CapturePayloadError("invalid_category_info")
            brand = _field(item, "brand")
            if brand is not None and not isinstance(brand, Mapping):
                raise CapturePayloadError("invalid_brand")
            direction = _direction(
                _field(item, "direction", "operationDirection", "flow")
            )
            transaction = Transaction(
                bank_operation_id=operation_id,
                account_id=account_id,
                occurred_at=occurred_at,
                amount=abs(signed_amount),
                currency=currency,
                direction=direction,
                status=status or "",
                description=description,
            )
            operation = CapturedOperation(
                transaction=transaction,
                row_identifier=_text(item.get("id")),
                amount_value=signed_amount,
                account_amount=account_amount,
                account_currency=account_currency,
                cashback_amount=cashback_amount,
                operation_type=operation_type,
                status=status,
                description=description,
                category_info_present=isinstance(category_info, Mapping),
                brand_present=True if isinstance(brand, Mapping) else None,
            )
            if operation_id:
                key = (account_id, operation_id)
                previous = seen.get(key)
                if previous is not None:
                    same_transaction = previous.transaction.model_dump(
                        exclude={"id", "imported_at"}
                    ) == transaction.model_dump(exclude={"id", "imported_at"})
                    same_metadata = (
                        previous.amount_value == operation.amount_value
                        and previous.account_amount == operation.account_amount
                        and previous.account_currency == operation.account_currency
                        and previous.cashback_amount == operation.cashback_amount
                        and previous.operation_type == operation.operation_type
                        and previous.status == operation.status
                        and previous.description == operation.description
                        and previous.category_info_present == operation.category_info_present
                        and previous.brand_present == operation.brand_present
                    )
                    if not (same_transaction and same_metadata):
                        raise CapturePayloadError("conflicting_duplicate_operation")
                    continue
                seen[key] = operation
            parsed.append(operation)
        except CapturePayloadError as error:
            invalid_rows += 1
            for field_path in error.field_paths:
                conflicting_field_paths[field_path] = (
                    conflicting_field_paths.get(field_path, 0) + 1
                )
            category = (
                "duplicate_operation"
                if error.category == "conflicting_duplicate_operation"
                else "ambiguous_field"
                if error.category in {"ambiguous_field", "ambiguous_currency"}
                else "other_row_error"
            )
            rejection_counts[category] += 1
        except ValueError:
            invalid_rows += 1
            rejection_counts["other_row_error"] += 1
    return parsed, invalid_rows, has_more, rejection_counts, conflicting_field_paths


class TBankCapture:
    """Collect only the two confirmed GET responses from the normal browser flow."""

    def __init__(self, *, schema_only: bool = False) -> None:
        self.schema_only = schema_only
        self.started_at = datetime.now(UTC)
        self.started_monotonic = time.monotonic()
        self.sync_lifecycle = SyncLifecycle()
        self.accounts_status = DatasetStatus()
        self.balances_status = DatasetStatus()
        self.operations_status = DatasetStatus()
        self.accounts_data_received_at: datetime | None = None
        self.operations_data_received_at: datetime | None = None
        self.accounts: list[CapturedAccount] = []
        self.transactions: list[Transaction] = []
        self.captured_operations: list[CapturedOperation] = []
        self._operation_ids: dict[tuple[str, str], Transaction] = {}
        self._operation_details_by_id: dict[tuple[str, str], CapturedOperation] = {}
        self.operation_invalid_rows = 0
        self.operation_payload_rows = 0
        self.operation_rejection_counts: dict[str, int] = {}
        self.operation_conflicting_field_paths: dict[str, int] = {}
        self.account_invalid_rows = 0
        self.account_payload_rows = 0
        self.account_missing_balance_rows = 0
        self.account_rejection_counts: dict[str, int] = {}
        self.priority_currency_candidates: dict[str, int] = {}
        self.history_has_more = False
        self.stopped = False
        self._stop_message: str | None = None
        self.account_response_diagnostics: ResponseDiagnostics | None = None
        self.operation_response_diagnostics: ResponseDiagnostics | None = None
        self.browser_diagnostic: dict[str, str] | None = None
        self.navigation_diagnostics: list[dict[str, Any]] = []
        self.stage_events: list[dict[str, str | None]] = []
        self.authorization_diagnostics: list[dict[str, str | int | None]] = []
        self.schemas: dict[str, dict[str, object] | None] = {
            "accounts": None,
            "operations": None,
        }

    def record_stage_event(
        self,
        name: str,
        *,
        result: str = "success",
        reason: str | None = None,
    ) -> None:
        allowed = {
            "AUTHORIZED_UI_DETECTED", "OPERATIONS_NAVIGATION_STARTED",
            "OPERATIONS_ROUTE_REACHED", "OPERATIONS_RESPONSE_RECEIVED",
            "OPERATIONS_RESPONSE_VALIDATED", "SQLITE_COMMIT_COMPLETED",
            "BROWSER_CONTEXT_CLOSED",
        }
        safe_reasons = {
            "authorization_not_confirmed", "navigation_failed", "route_not_reached",
            "response_timeout", "invalid_response", "sqlite_commit_failed",
            "context_close_failed", "bank_response_rejected",
        }
        if name not in allowed or result not in {"success", "failed"}:
            return
        if reason is not None and reason not in safe_reasons:
            reason = None
        if any(event["name"] == name for event in self.stage_events):
            return
        self.stage_events.append({
            "name": name,
            "timestamp": datetime.now(UTC).isoformat(),
            "result": result,
            "reason": reason,
        })

    def on_response(self, response: CaptureResponse) -> None:
        if self.stopped or response.request.method != "GET":
            return
        try:
            parsed_url = urlsplit(response.url)
            try:
                port = parsed_url.port
            except ValueError:
                return
            if (
                parsed_url.scheme != "https"
                or parsed_url.hostname != "www.tbank.ru"
                or port not in (None, 443)
                or parsed_url.username is not None
                or parsed_url.password is not None
            ):
                return
            endpoint = {
                ACCOUNTS_PATH: "accounts",
                OPERATIONS_PATH: "operations",
            }.get(parsed_url.path)
            if endpoint is None:
                return
            if endpoint == "operations":
                self.record_stage_event("OPERATIONS_RESPONSE_RECEIVED")
            target_status = (
                self.operations_status if endpoint == "operations" else self.accounts_status
            )
            diagnostics = ResponseDiagnostics(
                endpoint=endpoint,
                http_status=response.status,
                content_type=_safe_content_type(response.headers),
            )
            if endpoint == "accounts":
                self.account_response_diagnostics = diagnostics
            else:
                self.operation_response_diagnostics = diagnostics
            if response.status in (401, 403):
                if endpoint == "operations":
                    self.sync_lifecycle.operations_response_state = "authorization_required"
                    self.record_stage_event(
                        "OPERATIONS_RESPONSE_VALIDATED",
                        result="failed",
                        reason="bank_response_rejected",
                    )
                diagnostics.validation_error_category = (
                    "http_401_session_expired"
                    if response.status == 401
                    else "http_403_access_denied"
                )
                target_status.status = (
                    "session_expired" if response.status == 401 else "access_denied"
                )
                target_status.message = (
                    "Manual sign-in is required."
                    if response.status == 401
                    else "Access was denied; stop and verify the bank session manually."
                )
                if target_status is self.accounts_status:
                    self.balances_status = DatasetStatus(
                        status=target_status.status,
                        received_at=datetime.now(UTC),
                        message=target_status.message,
                    )
                self._stop(target_status.status)
                return
            if response.status != 200:
                if endpoint == "operations":
                    self.sync_lifecycle.operations_response_state = "invalid"
                    self.record_stage_event(
                        "OPERATIONS_RESPONSE_VALIDATED",
                        result="failed",
                        reason="bank_response_rejected",
                    )
                diagnostics.validation_error_category = "unexpected_http_status"
                target_status.status = "failed"
                target_status.message = "The bank returned an unexpected response."
                self._stop("unexpected_response")
                return
            content_length = response.headers.get("content-length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except (TypeError, ValueError):
                    raise CapturePayloadError("invalid_content_length") from None
                if declared_size < 0:
                    raise CapturePayloadError("invalid_content_length")
                diagnostics.body_size_bytes = declared_size
                if declared_size > MAX_RESPONSE_BYTES:
                    raise CapturePayloadError("response_size_limit")
            if diagnostics.content_type != "application/json":
                raise CapturePayloadError("unexpected_content_type")
            payload = _decode_response(response.body(), diagnostics)
            diagnostics.known_field_shapes = _safe_field_shapes(
                payload.get("payload"), endpoint
            )
            received_at = datetime.now(UTC)
            response_failure = _response_failure(payload)
            if response_failure:
                if endpoint == "operations":
                    self.sync_lifecycle.operations_response_state = "authorization_required"
                    self.record_stage_event(
                        "OPERATIONS_RESPONSE_VALIDATED",
                        result="failed",
                        reason="bank_response_rejected",
                    )
                diagnostics.validation_error_category = response_failure
                target_status.status = response_failure
                target_status.received_at = received_at
                target_status.message = (
                    "Manual sign-in is required."
                    if response_failure == "session_expired"
                    else "A bank protection or access response was detected; capture stopped."
                )
                if target_status is self.accounts_status:
                    self.balances_status = DatasetStatus(
                        status=response_failure,
                        received_at=received_at,
                        message=target_status.message,
                    )
                self._stop(response_failure)
                return
            if self.schema_only:
                try:
                    self.schemas[endpoint] = inspect_json_value(payload)
                except SchemaInputError as error:
                    raise CapturePayloadError(error.category) from None
                target_status.status = "success"
                target_status.received_at = received_at
                if endpoint == "accounts":
                    self.balances_status = DatasetStatus(
                        status="success",
                        received_at=received_at,
                    )
                return
            if endpoint == "accounts":
                candidates: dict[str, int] = {}
                (
                    self.accounts,
                    invalid_rows,
                    missing_balances,
                    rejection_counts,
                ) = _account_rows(payload, missing_currency_candidates=candidates)
                self.priority_currency_candidates = candidates
                self.account_invalid_rows = invalid_rows
                self.account_rejection_counts = rejection_counts
                account_rows = payload.get("payload")
                self.account_payload_rows = (
                    len(account_rows) if isinstance(account_rows, list) else 0
                )
                self.account_missing_balance_rows = missing_balances
                self.accounts_status = DatasetStatus(
                    status="partial" if invalid_rows else "success",
                    received_at=received_at,
                    message=("Some account rows were incomplete." if invalid_rows else None),
                )
                self.accounts_data_received_at = received_at
                self.balances_status = DatasetStatus(
                    status="partial" if invalid_rows or missing_balances else "success",
                    received_at=received_at,
                    message=(
                        "Some balance values were unavailable."
                        if invalid_rows or missing_balances
                        else None
                    ),
                )
            else:
                operation_payload = payload.get("payload")
                if isinstance(operation_payload, list):
                    self.operation_payload_rows += len(operation_payload)
                (
                    operations,
                    invalid_rows,
                    has_more,
                    rejection_counts,
                    conflicting_field_paths,
                ) = _transaction_rows(payload)
                self._merge_transactions(operations)
                self.operation_invalid_rows += invalid_rows
                for category, count in rejection_counts.items():
                    self.operation_rejection_counts[category] = (
                        self.operation_rejection_counts.get(category, 0) + count
                    )
                for field_path, count in conflicting_field_paths.items():
                    self.operation_conflicting_field_paths[field_path] = (
                        self.operation_conflicting_field_paths.get(field_path, 0) + count
                    )
                if self.operation_conflicting_field_paths:
                    diagnostics.conflicting_field_paths = dict(
                        sorted(self.operation_conflicting_field_paths.items())
                    )
                self.history_has_more = self.history_has_more or has_more
                self.operations_status = DatasetStatus(
                    status=(
                        "partial"
                        if self.operation_invalid_rows or self.history_has_more
                        else "success"
                    ),
                    received_at=received_at,
                    message=(
                        "History may be incomplete or some operations were unusable."
                        if self.operation_invalid_rows or self.history_has_more
                        else "The captured period may not cover full account history."
                    ),
                )
                self.operations_data_received_at = received_at
                self.sync_lifecycle.operations_response_state = "received"
                self.sync_lifecycle.operations_response_at = received_at
                self.record_stage_event("OPERATIONS_RESPONSE_VALIDATED")
        except Exception as error:
            self._fail_current_target(response, error)

    def _merge_transactions(self, operations: list[CapturedOperation]) -> None:
        for operation in operations:
            transaction = operation.transaction
            operation_id = transaction.bank_operation_id
            if operation_id:
                key = (transaction.account_id, operation_id)
                previous = self._operation_ids.get(key)
                if previous is not None:
                    previous_operation = self._operation_details_by_id[key]
                    same_transaction = previous.model_dump(
                        exclude={"id", "imported_at"}
                    ) == transaction.model_dump(exclude={"id", "imported_at"})
                    same_metadata = (
                        previous_operation.amount_value == operation.amount_value
                        and previous_operation.account_amount == operation.account_amount
                        and previous_operation.account_currency == operation.account_currency
                        and previous_operation.cashback_amount == operation.cashback_amount
                        and previous_operation.operation_type == operation.operation_type
                        and previous_operation.status == operation.status
                        and previous_operation.description == operation.description
                        and previous_operation.category_info_present
                        == operation.category_info_present
                        and previous_operation.brand_present == operation.brand_present
                    )
                    if not (same_transaction and same_metadata):
                        raise CapturePayloadError("conflicting_duplicate_operation")
                    continue
                self._operation_ids[key] = transaction
                self._operation_details_by_id[key] = operation
            self.transactions.append(transaction)
            self.captured_operations.append(operation)

    def _fail_current_target(self, response: CaptureResponse, error: Exception) -> None:
        diagnostics = (
            self.operation_response_diagnostics
            if urlsplit(response.url).path == OPERATIONS_PATH
            else self.account_response_diagnostics
        )
        if diagnostics is not None:
            if isinstance(error, CapturePayloadError):
                diagnostics.validation_error_category = error.category
            elif type(error).__name__ == "ValidationError":
                diagnostics.validation_error_category = "model_validation_error"
            else:
                diagnostics.validation_error_category = "response_processing_error"
        path = urlsplit(response.url).path
        target = self.operations_status if path == OPERATIONS_PATH else self.accounts_status
        target.status = "failed"
        target.received_at = datetime.now(UTC)
        if target is self.operations_status:
            self.sync_lifecycle.operations_response_state = "invalid"
            self.sync_lifecycle.operations_response_at = target.received_at
        target.message = "The response could not be safely validated."
        if target is self.operations_status:
            self.record_stage_event(
                "OPERATIONS_RESPONSE_VALIDATED", result="failed", reason="invalid_response"
            )
        if target is self.accounts_status:
            self.balances_status.status = "failed"
            self.balances_status.received_at = target.received_at
            self.balances_status.message = target.message
            # A local Accounts parse/validation failure says nothing about
            # authorization and must not suppress the independent Operations
            # request. Bank denials and protection responses are handled before
            # this local exception path and still stop capture immediately.
            return
        self._stop("invalid_response")

    def _stop(self, reason: str) -> None:
        if self.stopped:
            return
        self.stopped = True
        self._stop_message = reason

    def summary(self) -> dict[str, object]:
        captured_at = datetime.now(UTC)
        accounts = [
            {
                "identifier": account.account.account_number_masked
                or mask_identifier(account.account.id),
                "name": _safe_label(account.account.name),
                "type": account.account.account_type,
                "currency": account.account.currency,
                "available_balance": (
                    str(account.balance.amount) if account.balance is not None else None
                ),
                "credit_debt": (
                    str(account.credit_debt) if account.credit_debt is not None else None
                ),
                "debt_currency": account.debt_currency,
                "money_amount": (
                    str(account.money_amount) if account.money_amount is not None else None
                ),
                "money_amount_currency": account.money_amount_currency,
                "debt_amount": (
                    str(account.debt_amount) if account.debt_amount is not None else None
                ),
                "debt_balance": (
                    str(account.debt_balance) if account.debt_balance is not None else None
                ),
                "credit_limit": (
                    str(account.credit_limit) if account.credit_limit is not None else None
                ),
                "current_minimal_payment": (
                    str(account.current_minimal_payment)
                    if account.current_minimal_payment is not None
                    else None
                ),
                "next_payment_amount": (
                    str(account.next_payment_amount)
                    if account.next_payment_amount is not None
                    else None
                ),
                "next_payment_date": (
                    account.next_payment_date.isoformat()
                    if account.next_payment_date is not None
                    else None
                ),
                "grace_period_end_date": (
                    account.grace_period_end_date.isoformat()
                    if account.grace_period_end_date is not None
                    else None
                ),
                "remaining_payments_count": account.remaining_payments_count,
                "past_due_debt": (
                    str(account.past_due_debt) if account.past_due_debt is not None else None
                ),
                "goal_amount": (
                    str(account.goal_amount) if account.goal_amount is not None else None
                ),
            }
            for account in self.accounts
        ]
        income: dict[str, Decimal] = defaultdict(Decimal)
        expenses: dict[str, Decimal] = defaultdict(Decimal)
        excluded = 0
        gross_debits: dict[str, Decimal] = defaultdict(Decimal)
        gross_credits: dict[str, Decimal] = defaultdict(Decimal)
        observed_flow_transaction_ids: set[int] = set()
        flow_classifications: dict[int, str] = {}
        failed_status_count = 0
        unknown_status_count = 0
        unknown_type_count = 0
        unclassified_flow_count = 0
        for operation in self.captured_operations:
            if not _uses_observed_flow_fields(operation):
                continue
            transaction_id = id(operation.transaction)
            observed_flow_transaction_ids.add(transaction_id)
            classification = _flow_classification(operation)
            flow_classifications[id(operation)] = classification
            status = operation.status.casefold() if operation.status else ""
            if classification == "unclassified_debit":
                gross_debits[operation.transaction.currency] += abs(operation.amount_value)
                unclassified_flow_count += 1
            elif classification == "unclassified_credit":
                gross_credits[operation.transaction.currency] += abs(operation.amount_value)
                unclassified_flow_count += 1
            else:
                excluded += 1
                if status == "failed":
                    failed_status_count += 1
                elif status != "ok":
                    unknown_status_count += 1
                else:
                    unknown_type_count += 1
        for transaction in self.transactions:
            if id(transaction) in observed_flow_transaction_ids:
                continue
            if transaction.status.casefold() not in _SETTLED_STATUSES:
                excluded += 1
                continue
            if transaction.direction is Direction.IN:
                income[transaction.currency] += transaction.amount
            elif transaction.direction is Direction.OUT:
                expenses[transaction.currency] += transaction.amount
            else:
                excluded += 1
        timestamps = [transaction.occurred_at for transaction in self.transactions]
        period = (
            {"from": min(timestamps).isoformat(), "to": max(timestamps).isoformat()}
            if timestamps
            else None
        )
        return {
            "captured_at": captured_at.isoformat(),
            "accounts": {
                "status": self.accounts_status.status,
                "received_at": (
                    self.accounts_status.received_at.isoformat()
                    if self.accounts_status.received_at
                    else None
                ),
                "incomplete_rows": self.account_invalid_rows,
                "rejection_counts_by_category": dict(
                    sorted(self.account_rejection_counts.items())
                ),
                "rows_received": self.account_payload_rows,
                "parsed_accounts": len(self.accounts),
                "unconfirmed_currency_candidates_by_target": dict(
                    self.priority_currency_candidates
                ),
                "items": accounts,
            },
            "balances": {
                "status": self.balances_status.status,
                "rows_missing_available_balance": self.account_missing_balance_rows,
                "received_at": (
                    self.balances_status.received_at.isoformat()
                    if self.balances_status.received_at
                    else None
                ),
            },
            "operations": {
                "status": self.operations_status.status,
                "received_at": (
                    self.operations_status.received_at.isoformat()
                    if self.operations_status.received_at
                    else None
                ),
                "received_count": len(self.transactions),
                "rows_received": self.operation_payload_rows,
                "items": [
                    {
                        "operation_id": (
                            mask_identifier(operation.transaction.bank_operation_id)
                            if operation.transaction.bank_operation_id
                            else None
                        ),
                        "id": (
                            mask_identifier(operation.row_identifier)
                            if operation.row_identifier
                            else None
                        ),
                        "account": mask_identifier(operation.transaction.account_id),
                        "operation_time": operation.transaction.occurred_at.isoformat(),
                        "amount": str(operation.amount_value),
                        "currency": operation.transaction.currency,
                        "account_amount": (
                            str(operation.account_amount)
                            if operation.account_amount is not None
                            else None
                        ),
                        "account_currency": operation.account_currency,
                        "description": (
                            _safe_operation_description(operation)
                        ),
                        "type": operation.operation_type,
                        "status": operation.status,
                        "category_info_type": (
                            "object" if operation.category_info_present else None
                        ),
                        "cashback_amount": (
                            str(operation.cashback_amount)
                            if operation.cashback_amount is not None
                            else None
                        ),
                        "brand_type": "object" if operation.brand_present else None,
                        "flow_classification": flow_classifications.get(
                            id(operation), "legacy_or_unclassified"
                        ),
                    }
                    for operation in self.captured_operations
                ],
                "unusable_rows": self.operation_invalid_rows,
                "rejection_counts_by_category": dict(
                    sorted(self.operation_rejection_counts.items())
                ),
                "period_from_received_rows": period,
                "history_completeness": "partial" if self.history_has_more else "unknown",
                "income_totals": self._totals(income),
                "expense_totals": self._totals(expenses),
                "gross_debit_totals": self._totals(gross_debits),
                "gross_credit_totals": self._totals(gross_credits),
                "unclassified_debit_totals": self._totals(gross_debits),
                "unclassified_credit_totals": self._totals(gross_credits),
                "classified_consumer_expense_totals": [],
                "classified_external_income_totals": [],
                "internal_transfer_totals": [],
                "flow_classification_note": (
                    "Consumer, external-income, and internal-transfer categories remain "
                    "unclassified until category semantics are confirmed."
                ),
                "unclassified_flow_count": unclassified_flow_count,
                "failed_status_count": failed_status_count,
                "unknown_status_count": unknown_status_count,
                "unknown_type_count": unknown_type_count,
                "excluded_from_totals": excluded,
            },
            "capture_stopped": self.stopped,
            "sync_lifecycle": self.sync_lifecycle.as_dict(),
            "stage_events": list(self.stage_events),
            "authorization_diagnostics": list(self.authorization_diagnostics),
            "stop_reason": self._stop_message,
            "response_diagnostics": {
                "accounts": _diagnostics_summary(self.account_response_diagnostics),
                "operations": _diagnostics_summary(self.operation_response_diagnostics),
            },
            "browser_diagnostic": self.browser_diagnostic,
            "navigation_diagnostics": self.navigation_diagnostics,
        }

    def schema_summary(self) -> dict[str, object]:
        """Return only schema metadata and safe capture outcome flags."""
        return {
            "mode": "schema_only",
            "accounts": {
                "status": self.accounts_status.status,
                "schema": self.schemas["accounts"],
            },
            "operations": {
                "status": self.operations_status.status,
                "schema": self.schemas["operations"],
            },
            "capture_stopped": self.stopped,
            "stop_reason": self._stop_message,
        }

    @staticmethod
    def _totals(values: Mapping[str, Decimal]) -> list[dict[str, str]]:
        return [
            {"currency": currency, "amount": str(values[currency])}
            for currency in sorted(values)
        ]


def capture_with_browser(
    *,
    prompt: Callable[[str], str] = input,
    on_notice: Callable[[str], None] | None = None,
    anonymous: bool = False,
    schema_only: bool = False,
    on_capture: Callable[[TBankCapture], None] | None = None,
    automated: bool = False,
    authorization_policy: AuthorizationPolicy = AuthorizationPolicy.BOUNDED_INTERACTIVE_WAIT,
    authorization_source: AuthorizationSource = AuthorizationSource.CLI,
    on_credential_entry_start: Callable[[], object] | None = None,
    on_credential_entry_confirmed: Callable[[], object] | None = None,
) -> dict[str, Any]:
    """Open the isolated browser and passively observe responses until Enter or a failure."""
    from threading import Event, Thread

    from easy_finance.auth.browser import (
        BlockedRequestInfo,
        BrowserUnavailable,
        _guard_browser_request,
        browser_exception_category,
        local_profile_status,
        persistent_firefox_context,
    )
    from easy_finance.auth.policy import uses_background_browser

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise BrowserUnavailable(
            "Playwright is not installed",
            stage="load_playwright",
            category="dependency_missing",
        ) from error

    capture = TBankCapture(schema_only=schema_only)
    prior_profile = local_profile_status().value == "unknown"
    blocked_requests: set[BlockedRequestInfo] = set()
    js_error_types: set[str] = set()
    console_error_categories: set[str] = set()
    auth_document_statuses: set[tuple[str, int]] = set()
    auth_page_domains: set[str] = set()
    page_domains: set[str] = set()
    auth_redirect_domains: set[str] = set()
    auth_page_present = False
    auth_visible_phone_field = False
    auth_form_element_present = False
    auth_visible_action = False
    auth_body_has_text = False
    authorization_form_visible = False

    def guard_request(route: Any) -> None:
        request = route.request
        if anonymous and _is_financial_api_url(request.url):
            resource_type = request.resource_type
            if resource_type not in {
                "document", "stylesheet", "image", "media", "font", "script",
                "texttrack", "xhr", "fetch", "eventsource", "websocket",
                "manifest", "other",
            }:
                resource_type = "other"
            blocked_requests.add(
                BlockedRequestInfo(
                    domain="www.tbank.ru",
                    resource_type=resource_type,
                    reason="financial_api_disabled",
                )
            )
            route.abort("blockedbyclient")
            return
        _guard_browser_request(route, blocked_requests)

    browser_runtime: dict[str, str] = {}
    browser_stage = "start_playwright"
    try:
        if automated and on_notice is not None:
            on_notice("Sync: opening isolated persistent Firefox.")
        with sync_playwright() as playwright:
            browser_stage = "launch_firefox_context"
            headless = automated and not anonymous and uses_background_browser(
                authorization_policy, authorization_source
            )
            from easy_finance.auth.browser import browser_runtime_metadata

            browser_runtime = browser_runtime_metadata(
                getattr(getattr(playwright, "firefox", None), "executable_path", None),
                headless=headless,
            )
            with persistent_firefox_context(playwright, headless=headless) as context:
                capture.sync_lifecycle.browser_session_state = "open"
                browser_stage = "install_network_guard"
                context.route(
                    "**/*",
                    guard_request,
                )

                if not anonymous:
                    def receive_response(response: object) -> None:
                        capture.on_response(cast(CaptureResponse, response))

                    context.on("response", receive_response)
                else:
                    def observe_auth_response(response: Any) -> None:
                        try:
                            parsed = urlsplit(response.url)
                        except ValueError:
                            return
                        if (
                            parsed.scheme == "https"
                            and parsed.hostname in {"id.tbank.ru", "id.tbank-online.com"}
                            and response.request.resource_type == "document"
                        ):
                            auth_document_statuses.add((parsed.hostname, response.status))
                        if 300 <= response.status < 400:
                            location = response.headers.get("location", "")
                            if location:
                                try:
                                    redirect = urlsplit(urljoin(response.url, location))
                                except ValueError:
                                    return
                                if redirect.scheme == "https" and redirect.hostname:
                                    auth_redirect_domains.add(redirect.hostname)

                    context.on("response", observe_auth_response)

                def observe_page(target: Any) -> None:
                    def record_page_error(error: object) -> None:
                        name = type(error).__name__
                        if name.isidentifier() and len(name) <= 48:
                            js_error_types.add(name)
                        else:
                            js_error_types.add("JavaScriptError")

                    target.on("pageerror", record_page_error)

                    def record_console_error(message: Any) -> None:
                        if message.type != "error":
                            return
                        detail = message.text
                        if "ERR_BLOCKED_BY_CLIENT" in detail:
                            console_error_categories.add("resource_blocked")
                        elif "Failed to load resource" in detail:
                            console_error_categories.add("resource_load_failed")
                        else:
                            console_error_categories.add("console_error")

                    target.on("console", record_console_error)

                context.on("page", observe_page)
                page = context.pages[0] if context.pages else context.new_page()
                browser_stage = "open_sync_login" if automated else "open_bank_homepage"
                observe_page(page)
                if automated and on_notice is not None:
                    on_notice("Sync: opening the bank sign-in page.")
                page.goto(
                    "https://www.tbank.ru/auth/login/" if automated else "https://www.tbank.ru/",
                    wait_until="domcontentloaded",
                    timeout=120_000,
                )
                if automated:
                    from easy_finance.services.automated_sync import run_automated_sync_flow

                    browser_stage = "automated_auth_and_navigation"
                    run_automated_sync_flow(
                        page,
                        capture,
                        context=context,
                        prior_profile=prior_profile,
                        prompt=prompt,
                        on_stage=on_notice or (lambda _message: None),
                        authorization_policy=authorization_policy,
                        authorization_source=authorization_source,
                        on_credential_entry_start=on_credential_entry_start,
                        on_credential_entry_confirmed=on_credential_entry_confirmed,
                    )
                else:
                    finished = Event()
                    browser_stage = "wait_for_user"

                    def wait_for_enter() -> None:
                        try:
                            if anonymous:
                                prompt(
                                    "Анонимная проверка: нажмите в окне «Личный кабинет» и "
                                    "проверьте форму без ввода данных. "
                                    "Финансовые endpoint’ы заблокированы; "
                                    "нажмите Enter для завершения. "
                                )
                            else:
                                prompt(
                                    "Режим анализа схемы: откройте разделы счетов/баланса и "
                                    "истории операций. Не открывайте платежи/переводы. "
                                    "При защитной проверке остановитесь. Нажмите Enter здесь, "
                                    "чтобы завершить capture. "
                                    if schema_only
                                    else "Войдите вручную и откройте счета/баланс и историю "
                                    "операций. Не открывайте платежи/переводы. При защитной "
                                    "проверке остановитесь. Нажмите Enter здесь, чтобы завершить "
                                    "capture. "
                                )
                        except (EOFError, OSError):
                            pass
                        finally:
                            finished.set()

                    Thread(target=wait_for_enter, daemon=True).start()
                    while not finished.is_set() and not capture.stopped:
                        page.wait_for_timeout(100)
                browser_stage = "inspect_anonymous_form"
                if anonymous:
                    for candidate in context.pages:
                        try:
                            candidate_host = urlsplit(candidate.url).hostname or ""
                            if candidate_host:
                                page_domains.add(candidate_host)
                            if candidate_host not in {"id.tbank.ru", "id.tbank-online.com"}:
                                continue
                            auth_page_domains.add(candidate_host)
                            auth_page_present = True
                            auth_visible_phone_field = candidate.locator(
                                "input[type='tel']:visible, input[autocomplete='tel']:visible"
                            ).count() > 0
                            auth_form_element_present = (
                                candidate.locator("form:visible").count() > 0
                            )
                            auth_visible_action = candidate.locator(
                                "button:visible, [role='button']:visible, "
                                "input[type='submit']:visible"
                            ).count() > 0
                            auth_body_has_text = bool(
                                candidate.locator("body").inner_text(timeout=1_000).strip()
                            )
                            authorization_form_visible = (
                                auth_visible_phone_field and auth_visible_action
                            )
                            if authorization_form_visible:
                                break
                        except PlaywrightError:
                            continue
                if capture.stopped and on_notice is not None:
                    on_notice("Capture stopped after an access or response error.")
                browser_stage = "close_browser_context"
            capture.sync_lifecycle.browser_session_state = "closed"
            capture.sync_lifecycle.browser_session_closed_at = datetime.now(UTC)
            capture.record_stage_event("BROWSER_CONTEXT_CLOSED")
    except Exception as error:
        category = (
            error.category
            if isinstance(error, BrowserUnavailable)
            else browser_exception_category(error)
        )
        diagnostic = capture.browser_diagnostic or {}
        diagnostic.setdefault(
            "stage", error.stage if isinstance(error, BrowserUnavailable) else browser_stage
        )
        diagnostic["exception_category"] = category
        if browser_stage in {"open_sync_login", "open_bank_homepage"}:
            diagnostic["navigation_error"] = navigation_error_category(error)
        capture.browser_diagnostic = diagnostic
        cleanup_category = getattr(error, "context_close_category", None)
        if isinstance(error, BrowserUnavailable) and error.cleanup_category:
            cleanup_category = error.cleanup_category
        if cleanup_category:
            capture.browser_diagnostic["cleanup_exception_category"] = cleanup_category
        if capture.sync_lifecycle.browser_session_state == "open":
            capture.sync_lifecycle.browser_session_state = (
                "close_failed"
                if cleanup_category or browser_stage == "close_browser_context"
                else "closed"
            )
            if capture.sync_lifecycle.browser_session_state == "closed":
                capture.sync_lifecycle.browser_session_closed_at = datetime.now(UTC)
                capture.record_stage_event("BROWSER_CONTEXT_CLOSED")
            else:
                capture.record_stage_event(
                    "BROWSER_CONTEXT_CLOSED", result="failed", reason="context_close_failed"
                )
        capture._stop("browser_error")
        if on_notice is not None:
            on_notice("Browser capture failed; safe stage and category were saved.")
    summary = capture.schema_summary() if schema_only else capture.summary()
    summary["browser_runtime"] = browser_runtime
    build = get_build_info()
    summary["runtime_build"] = {
        "package_version": build.package_version,
        "source_version": build.source_version,
        "build_id": build.build_id,
        "source_hash": build.source_hash,
    }
    if anonymous:
        summary["mode"] = "anonymous"
        summary["authorization_form_visible"] = authorization_form_visible
        summary["javascript_error_types"] = sorted(js_error_types)
        summary["console_error_categories"] = sorted(console_error_categories)
        summary["auth_page"] = {
            "present": auth_page_present,
            "domains": sorted(auth_page_domains),
            "all_page_domains": sorted(page_domains),
            "document_statuses": [
                {"domain": domain, "status": status}
                for domain, status in sorted(auth_document_statuses)
            ],
            "redirect_domains": sorted(auth_redirect_domains),
            "visible_phone_field": auth_visible_phone_field,
            "form_element_present": auth_form_element_present,
            "visible_action": auth_visible_action,
            "body_has_text": auth_body_has_text,
        }
    if not schema_only:
        summary["blocked_requests"] = [
            {
                "domain": item.domain,
                "type": item.resource_type,
                "reason": item.reason,
            }
            for item in sorted(blocked_requests)
        ]
    if on_capture is not None and not anonymous and not schema_only:
        on_capture(capture)
    return summary

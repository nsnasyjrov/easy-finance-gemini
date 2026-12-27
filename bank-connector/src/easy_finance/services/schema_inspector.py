"""Offline JSON structure inspection that emits paths and types, never values."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

MAX_SCHEMA_INPUT_BYTES = 4 * 1024 * 1024
MAX_SCHEMA_DEPTH = 64
MAX_SCHEMA_NODES = 200_000

_SAFE_KEY = re.compile(r"[a-z][A-Za-z0-9_-]{0,63}\Z")
_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\Z", re.IGNORECASE)
_LONG_DIGITS = re.compile(r"\d{6,}")
_OPAQUE_KEY = re.compile(r"[A-Za-z0-9_-]{32,}\Z")
_DATE_KEY = re.compile(r"\d{4}[-_/]\d{1,2}[-_/]\d{1,2}\Z")
_SENSITIVE_KEY_PARTS = (
    "token",
    "secret",
    "password",
    "cookie",
    "session",
    "authorization",
    "credential",
    "phone",
    "mobile",
    "email",
    "card",
    "pan",
    "accountnumber",
    "operationid",
    "customer",
    "clientid",
    "userid",
    "deviceid",
    "identifier",
    "name",
    "address",
    "passport",
    "birth",
    "snils",
    "surname",
    "patronymic",
    "taxid",
    "inn",
    "tin",
    "dob",
)
_SENSITIVE_KEY_NAMES = {
    "id",
    "uuid",
    "guid",
    "accountid",
    "userid",
    "sessionid",
    "apikey",
    "accesskey",
    "privatekey",
    "publickey",
}


class SchemaInputError(ValueError):
    """Safe, value-free input error represented by a stable category."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def _reject_constant(_value: str) -> None:
    raise SchemaInputError("invalid_json_constant")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise SchemaInputError("duplicate_json_key")
        result[key] = value
    return result


def _json_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float, Decimal)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported"


def _key_policy(key: str) -> str:
    """Return include, dynamic or sensitive. Never returns an unsafe key value."""
    normalised = re.sub(r"[^a-z0-9]", "", key.casefold())
    has_identifier_suffix = key.endswith(("_id", "-id", "Id", "ID"))
    if normalised in _SENSITIVE_KEY_NAMES or has_identifier_suffix or any(
        token in normalised for token in _SENSITIVE_KEY_PARTS
    ):
        return "sensitive"
    if (
        len(key) > 64
        or _UUID.fullmatch(key)
        or _DATE_KEY.fullmatch(key)
        or any(character.isdigit() for character in key)
        or key.isdigit()
        or _LONG_DIGITS.search(key)
        or _OPAQUE_KEY.fullmatch(key)
        or not _SAFE_KEY.fullmatch(key)
    ):
        return "dynamic"
    return "include"


@dataclass
class _SchemaStats:
    types: set[str] = field(default_factory=set)
    instances: int = 0


class _SchemaCollector:
    def __init__(self) -> None:
        self.stats: dict[str, _SchemaStats] = defaultdict(_SchemaStats)
        self.object_instances: dict[str, int] = defaultdict(int)
        self.field_presence: dict[str, int] = defaultdict(int)
        self.field_parents: dict[str, str] = {}
        self.dynamic_key_count = 0
        self.redacted_field_count = 0
        self.nodes = 0

    def visit(self, value: object, path: str, depth: int = 0) -> None:
        self.nodes += 1
        if depth > MAX_SCHEMA_DEPTH or self.nodes > MAX_SCHEMA_NODES:
            raise SchemaInputError("structure_limit")
        stat = self.stats[path]
        stat.types.add(_json_type(value))
        stat.instances += 1

        if isinstance(value, dict):
            self.object_instances[path] += 1
            child_paths: list[tuple[str, object]] = []
            seen_paths: set[str] = set()
            for key, child in value.items():
                policy = _key_policy(key)
                if policy == "sensitive":
                    self.redacted_field_count += 1
                    continue
                if policy == "dynamic":
                    self.dynamic_key_count += 1
                    child_path = f"{path}.*"
                else:
                    child_path = f"{path}.{key}"
                child_paths.append((child_path, child))
                self.field_parents[child_path] = path
                seen_paths.add(child_path)
            for child_path in seen_paths:
                self.field_presence[child_path] += 1
            for child_path, child in child_paths:
                self.visit(child, child_path, depth + 1)
        elif isinstance(value, list):
            for child in value:
                self.visit(child, f"{path}[]", depth + 1)

    def result(self) -> dict[str, object]:
        fields: list[dict[str, object]] = []
        for path, stat in sorted(self.stats.items()):
            item: dict[str, object] = {
                "path": path,
                "types": sorted(stat.types),
                "instances": stat.instances,
            }
            parent_path = self.field_parents.get(path)
            if parent_path is not None:
                parent_count = self.object_instances[parent_path]
                present_count = self.field_presence[path]
                item.update(
                    {
                        "present_in": present_count,
                        "parent_objects": parent_count,
                        "presence_percent": round(100 * present_count / parent_count, 2)
                        if parent_count
                        else 0.0,
                    }
                )
            fields.append(item)
        return {
            "fields": fields,
            "dynamic_keys_omitted": self.dynamic_key_count,
            "sensitive_fields_omitted": self.redacted_field_count,
        }


def inspect_json_schema(source: bytes | str) -> dict[str, object]:
    """Analyze one JSON document in memory and return only structural metadata."""
    try:
        raw = source.encode("utf-8") if isinstance(source, str) else source
        if len(raw) > MAX_SCHEMA_INPUT_BYTES:
            raise SchemaInputError("input_size_limit")
        value = json.loads(
            raw,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_reject_constant,
            object_pairs_hook=_unique_object,
        )
    except SchemaInputError:
        raise
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise SchemaInputError("invalid_json") from None

    return inspect_json_value(value)


def inspect_json_value(value: object) -> dict[str, object]:
    """Analyze an already parsed JSON value without serializing or retaining it."""
    collector = _SchemaCollector()
    collector.visit(value, "$")
    return collector.result()

"""Local, bounded acquisition metadata. Never serialize bank payloads or arbitrary strings."""

from __future__ import annotations

import hashlib
import json
import re
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

MAX_TOTAL_BYTES = 500_000_000
MAX_FILE_BYTES = 50_000_000
_FILE_COUNT = 10
_MAX_EVENT_BYTES = 32_768
_LOCK = threading.Lock()
_BUILD = re.compile(r"easy-finance-[a-f0-9]{16}")
_TYPES = {"null", "boolean", "number", "string", "array", "object", "missing", "unsupported"}
_FIELDS = {
    "accounts", "operations", "id", "name", "account_type", "currency",
    "available_balance", "own_funds", "credit_limit", "credit_debt", "account_number",
    "money_amount", "debt_amount", "debt_balance", "current_minimal_payment",
    "next_payment_amount", "past_due_debt", "goal_amount", "operation_id",
    "account", "account_id", "amount", "date", "status", "direction",
    "sum", "value", "currency_code", "code", "iso_code", "operation_date",
    "occurred_at", "created_at", "operation_status", "type", "nested",
}
_REJECTIONS = {
    "missing_currency", "missing_name", "missing_account_type", "missing_or_invalid_id",
    "non_object_row", "invalid_account_row", "invalid_legacy_credit_debt",
    "invalid_money_field", "invalid_currency_field", "invalid_string_field",
    "invalid_count_field", "invalid_operation_row", "conflicting_duplicate_operation",
}
_STATUSES = {"success", "partial", "failed", "not_captured", "session_expired", "access_denied"}
_ROOT_JSON_TYPES = frozenset({"object", "array", "string", "number", "boolean", "null"})


def _optional_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return min(value, 1_000_000_000)


SAFE_VALIDATION_ERROR_CATEGORIES = frozenset({
    "response_size_limit",
    "invalid_json",
    "json_decode_error",
    "duplicate_json_key",
    "invalid_json_constant",
    "json_depth_limit",
    "json_node_limit",
    "json_tree_invalid",
    "unexpected_root_shape",
    "ambiguous_field",
    "invalid_money_field",
    "invalid_date_field",
    "invalid_count_field",
    "invalid_string_field",
    "payload_not_array",
    "duplicate_account_id",
    "invalid_account_identifier",
    "invalid_category_info",
    "invalid_brand",
    "conflicting_duplicate_operation",
    "invalid_content_length",
    "unexpected_content_type",
    "unexpected_http_status",
    "http_401_session_expired",
    "http_403_access_denied",
    "session_expired",
    "access_denied",
    "additional_verification_required",
    "model_validation_error",
    "response_processing_error",
})


def safe_shapes(value: object, dataset: str) -> dict[str, str]:
    """Accept only canonical field labels and type tokens, even from internal callers."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for key, types in value.items():
        if not isinstance(key, str) or not isinstance(types, str):
            continue
        parts = key.split(".")
        if not 2 <= len(parts) <= 7 or parts[0] != dataset:
            continue
        if not all(part in _FIELDS for part in parts):
            continue
        tokens = set(types.split(","))
        if tokens and tokens <= _TYPES:
            result[key] = ",".join(sorted(tokens))
    return dict(sorted(result.items())[:256])


def _count(value: object) -> int:
    return value if type(value) is int and 0 <= value <= 100_000_000 else 0


def _timestamp(value: datetime | None) -> str | None:
    if value is None or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(UTC).isoformat()


class AcquisitionJournal:
    """One writer per sync coordinator; rotation also serialized within the process."""

    def __init__(
        self, directory: Path, *, file_bytes: int = MAX_FILE_BYTES,
        file_count: int = _FILE_COUNT, max_total_bytes: int = MAX_TOTAL_BYTES,
    ) -> None:
        if not 1 <= file_count <= _FILE_COUNT:
            raise ValueError("invalid journal file count")
        if not 1 <= file_bytes <= MAX_FILE_BYTES:
            raise ValueError("invalid journal file size")
        if not file_bytes <= max_total_bytes <= MAX_TOTAL_BYTES:
            raise ValueError("invalid journal total size")
        self.directory = directory
        self.file_bytes = file_bytes
        self.file_count = file_count
        self.max_total_bytes = max_total_bytes

    def _path(self, index: int) -> Path:
        name = "acquisition.jsonl" if index == 0 else f"acquisition.jsonl.{index}"
        return self.directory / name

    @staticmethod
    def _is_reparse_or_link(path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        attributes = getattr(info, "st_file_attributes", 0)
        reparse_point = bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        return stat.S_ISLNK(info.st_mode) or reparse_point or path.is_junction()

    def _prepare_directory(self) -> bool:
        try:
            self.directory.mkdir(exist_ok=True)
            if self._is_reparse_or_link(self.directory) or not self.directory.is_dir():
                return False
            # Resolve the full path so a junction/symlink in any component is rejected.
            return self.directory.resolve(strict=True) == self.directory.absolute()
        except OSError:
            return False

    def _managed_files_are_safe(self) -> bool:
        for index in range(_FILE_COUNT):
            path = self._path(index)
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                return False
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or self._is_reparse_or_link(path)
            ):
                return False
        return True

    def _size(self, index: int) -> int:
        try:
            return self._path(index).stat().st_size
        except FileNotFoundError:
            return 0

    def _total_size(self) -> int:
        return sum(self._size(index) for index in range(self.file_count))

    def _remove_oldest_archive(self) -> bool:
        for index in range(self.file_count - 1, 0, -1):
            path = self._path(index)
            if path.exists():
                path.unlink()
                return True
        return False

    def _previous_schema(self, dataset: str) -> str | None:
        # Bounded tail scan; never load a whole 50 MB file into memory.
        for index in range(self.file_count):
            path = self._path(index)
            if not path.exists():
                continue
            with path.open("rb") as stream:
                stream.seek(0, 2)
                size = stream.tell()
                start = max(0, size - 262_144)
                stream.seek(start)
                if start:
                    stream.readline()
                for line in reversed(stream.read(262_144).splitlines()):
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(event, dict) or event.get("dataset") != dataset:
                        continue
                    fingerprint = event.get("schema_fingerprint")
                    if isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint):
                        return fingerprint
        return None

    def record(
        self, *, run_id: UUID, component: str, dataset: str,
        received_at: datetime | None, build_id: str, status: str,
        shapes: object, rows_received: int, rows_parsed: int,
        rows_rejected: int, rejections: dict[str, int],
        persistence: str, identity_conflicts: int = 0,
        validation_error_category: str | None = None,
        body_size_bytes: int | None = None,
        root_json_type: str | None = None,
        json_nodes_processed: int | None = None,
    ) -> bool:
        if dataset not in {"accounts", "operations"}:
            return False
        fields = safe_shapes(shapes, dataset)
        fingerprint = (
            hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
            if fields else None
        )
        safe_validation_category = (
            validation_error_category
            if isinstance(validation_error_category, str)
            and validation_error_category in SAFE_VALIDATION_ERROR_CATEGORIES
            else None
        )
        event = {
            "timestamp": datetime.now(UTC).isoformat(),
            "received_at": _timestamp(received_at),
            "source": "tbank",
            "component": component if component in {"desktop", "cli"} else "unknown",
            "run_id": str(run_id) if isinstance(run_id, UUID) else None,
            "build_id": build_id if _BUILD.fullmatch(build_id) else None,
            "dataset": dataset,
            "event": "acquisition_result",
            "fields": fields,
            "schema_fingerprint": fingerprint,
            "status": status if status in _STATUSES else "unknown",
            "persistence": persistence if persistence in {"saved", "failed"} else "unknown",
            "rows_received": _count(rows_received),
            "rows_parsed": _count(rows_parsed),
            "rows_rejected": _count(rows_rejected),
            "identity_conflicts": _count(identity_conflicts),
            "validation_error_category": safe_validation_category,
            "body_size_bytes": _optional_count(body_size_bytes),
            "root_json_type": (
                root_json_type if root_json_type in _ROOT_JSON_TYPES else None
            ),
            "json_nodes_processed": _optional_count(json_nodes_processed),
            "rejections": {
                key: _count(value) for key, value in rejections.items() if key in _REJECTIONS
            },
        }
        try:
            with _LOCK:
                if not self._prepare_directory() or not self._managed_files_are_safe():
                    return False
                previous = self._previous_schema(dataset) if fingerprint else None
                event["schema_changed"] = (
                    previous != fingerprint if previous is not None else None
                )
                data = (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode()
                if len(data) > min(self.file_bytes, _MAX_EVENT_BYTES, self.max_total_bytes):
                    return False
                active = self._path(0)
                for index in range(self.file_count, _FILE_COUNT):
                    self._path(index).unlink(missing_ok=True)
                for index in range(self.file_count):
                    if self._size(index) > self.file_bytes:
                        self._path(index).unlink(missing_ok=True)
                if active.exists() and self._size(0) + len(data) > self.file_bytes:
                    self._path(self.file_count - 1).unlink(missing_ok=True)
                    for index in range(self.file_count - 2, -1, -1):
                        old = self._path(index)
                        if old.exists():
                            old.replace(self._path(index + 1))
                while self._total_size() + len(data) > self.max_total_bytes:
                    if not self._remove_oldest_archive():
                        return False
                with active.open("ab") as stream:
                    stream.write(data)
                return True
        except OSError:
            return False

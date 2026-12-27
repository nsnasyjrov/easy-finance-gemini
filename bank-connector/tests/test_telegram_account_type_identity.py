"""End-to-end synthetic coverage for the priority account type identity.

Capture, persistence and target resolution are exercised together so the stored
``account_type`` of a priority account is observable without any bank access.
Only synthetic payloads and temporary databases are used.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from easy_finance.account_targets import (
    PRIORITY_ACCOUNTS,
    priority_identity_report,
    safe_identity_label,
)
from easy_finance.desktop.telegram.priority_accounts import resolve_priority_account_ids
from easy_finance.services.tbank_capture import ACCOUNTS_PATH, TBankCapture
from easy_finance.storage.repository import SQLiteRepository
from easy_finance.storage.sync import persist_capture


class _Response:
    def __init__(self, path: str, body: bytes) -> None:
        self.request = SimpleNamespace(method="GET")
        self.url = f"https://www.tbank.ru{path}"
        self.status = 200
        self.headers = {"content-type": "application/json"}
        self._body = body

    def body(self) -> bytes:
        return self._body


def _accounts_payload(account_type: str) -> bytes:
    items = [
        {
            "id": f"synthetic-{target.key}",
            "name": target.name,
            "accountType": account_type,
            "currency": {"code": target.currency},
            "availableBalance": {"amount": "10.00", "currency": target.currency},
        }
        for target in PRIORITY_ACCOUNTS
    ]
    return json.dumps({"payload": items}).encode("utf-8")


def _capture_and_persist(tmp_path, account_type: str) -> SQLiteRepository:
    capture = TBankCapture()
    capture.on_response(_Response(ACCOUNTS_PATH, _accounts_payload(account_type)))
    repository = SQLiteRepository(tmp_path / "synthetic.sqlite3")
    persist_capture(repository, capture)
    return repository


@pytest.mark.parametrize("account_type", ["Current", "DEBIT"])
def test_captured_account_type_is_persisted_verbatim(tmp_path, account_type: str) -> None:
    repository = _capture_and_persist(tmp_path, account_type)

    stored = repository.list_accounts()

    assert len(stored) == len(PRIORITY_ACCOUNTS)
    assert {row["account_type"] for row in stored} == {account_type}
    assert {row["name"] for row in stored} == {target.name for target in PRIORITY_ACCOUNTS}
    assert {row["currency"] for row in stored} == {"RUB"}


def test_expected_account_type_resolves_both_targets(tmp_path) -> None:
    repository = _capture_and_persist(tmp_path, "Current")

    resolution = resolve_priority_account_ids(repository.list_accounts(), {})

    assert set(resolution.account_ids) == {target.key for target in PRIORITY_ACCOUNTS}
    assert resolution.reasons == {}


def test_other_account_type_resolves_nothing_and_fails_closed(tmp_path) -> None:
    """Documents the open question: a different stored type disables the feature."""
    repository = _capture_and_persist(tmp_path, "DEBIT")

    resolution = resolve_priority_account_ids(repository.list_accounts(), {})

    assert resolution.account_ids == {}
    assert resolution.reasons == {
        target.key: "priority_account_not_found" for target in PRIORITY_ACCOUNTS
    }


@pytest.mark.parametrize("account_type", ["Current", "DEBIT"])
def test_report_shows_the_stored_type_for_each_target(tmp_path, account_type: str) -> None:
    repository = _capture_and_persist(tmp_path, account_type)

    report = priority_identity_report(repository.list_accounts())

    assert [entry["key"] for entry in report] == [target.key for target in PRIORITY_ACCOUNTS]
    for entry in report:
        assert entry["name_matches"] == 1
        assert entry["types_for_name_and_currency"] == {account_type: 1}
        assert entry["currencies_for_name"] == {"RUB": 1}
        assert entry["exact_matches"] == (1 if account_type == "Current" else 0)


def test_report_never_exposes_identifiers_numbers_or_balances(tmp_path) -> None:
    repository = _capture_and_persist(tmp_path, "DEBIT")
    with repository._connect() as db:
        db.execute(
            "UPDATE accounts SET account_number_masked='••••0000' WHERE name='Example Daily'"
        )
    stored = repository.list_accounts()

    serialized = json.dumps(priority_identity_report(stored), ensure_ascii=False)

    for row in stored:
        assert str(row["id"]) not in serialized
        assert str(row["connection_id"]) not in serialized
    assert "5678" not in serialized
    assert "10.00" not in serialized
    assert "available" not in serialized


def test_report_counts_candidates_without_resolving_them() -> None:
    accounts = [
        {"id": "one", "institution_id": "tbank", "name": "Example Daily",
         "account_type": "DEBIT", "currency": "RUB"},
        {"id": "two", "institution_id": "tbank", "name": "Example Daily",
         "account_type": "Current", "currency": "EUR"},
        {"id": "three", "institution_id": "other", "name": "Example Daily",
         "account_type": "Current", "currency": "RUB"},
        {"id": "four", "institution_id": "tbank", "name": "Example Credit",
         "account_type": "Current", "currency": "RUB"},
    ]

    report = {entry["key"]: entry for entry in priority_identity_report(accounts)}

    assert report["b"]["exact_matches"] == 0
    assert report["b"]["name_matches"] == 2
    assert report["b"]["types_for_name_and_currency"] == {"DEBIT": 1}
    assert report["b"]["types_for_name"] == {"DEBIT": 1, "Current": 1}
    assert report["b"]["currencies_for_name"] == {"RUB": 1, "EUR": 1}
    assert report["k"]["exact_matches"] == 1
    # Counting a candidate must not bind it.
    assert resolve_priority_account_ids(accounts, {}).account_ids == {"k": "four"}


def test_report_bounds_unexpected_type_labels() -> None:
    accounts = [
        {"id": "one", "institution_id": "tbank", "name": "Example Daily",
         "account_type": "A" * 80 + "\n\u0007payload", "currency": "RUB"},
        {"id": "two", "institution_id": "tbank", "name": "Example Credit",
         "account_type": 42, "currency": "RUB"},
    ]

    report = {entry["key"]: entry for entry in priority_identity_report(accounts)}

    assert report["b"]["types_for_name_and_currency"] == {"A" * 32: 1}
    assert report["k"]["types_for_name_and_currency"] == {}
    assert report["k"]["name_matches"] == 1
    assert safe_identity_label(" ") is None
    assert safe_identity_label(None) is None

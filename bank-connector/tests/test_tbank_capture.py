import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace

from easy_finance.services.tbank_capture import (
    ACCOUNTS_PATH,
    OPERATIONS_PATH,
    TBankCapture,
    _currency,
    _decode_response,
    _is_financial_api_url,
    _money,
    _operation_identifier,
    _safe_field_shapes,
)


class FakeResponse:
    def __init__(self, path: str, body: bytes, *, status: int = 200, method: str = "GET") -> None:
        self.request = SimpleNamespace(method=method)
        self.url = f"https://www.tbank.ru{path}?sessionid=synthetic-secret"
        self.status = status
        self.headers = {"content-type": "application/json"}
        self._body = body

    def body(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def test_accounts_and_balances_are_validated_and_masked() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            ACCOUNTS_PATH,
            b'{"payload":[{"id":"acct-001","name":"Main 2200700012345678",'
            b'"accountType":"DEBIT","currency":{"code":"RUB","name":"Rouble"},'
            b'"accountNumber":"2200700012345678",'
            b'"availableBalance":{"amount":1250.10,"currency":"RUB"},'
                b'"creditDebt":"0.00"}]}',
        )
    )

    summary = capture.summary()
    account = summary["accounts"]["items"][0]
    assert account["identifier"] == "••••5678"
    assert account["name"] == "Main ••••5678"
    assert account["available_balance"] == "1250.10"
    assert account["credit_debt"] == "0.00"
    assert summary["accounts"]["status"] == "success"
    assert summary["balances"]["status"] == "success"
    assert "2200700012345678" not in json.dumps(summary, ensure_ascii=False)


def test_local_accounts_processing_failure_does_not_stop_operations_capture() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b"not-json"))

    assert capture.accounts_status.status == "failed"
    assert capture.stopped is False
    capture.on_response(FakeResponse(OPERATIONS_PATH, b'{"hasMore":false,"payload":[]}'))

    assert capture.operations_status.status == "success"
    assert capture.operations_data_received_at is not None
    assert capture.stopped is False


def test_operations_totals_are_exact_currency_scoped_and_status_aware() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            OPERATIONS_PATH,
            b'{"hasMore":true,"payload":['
            b'{"id":"op-1","accountId":"acct-1","amount":{"amount":10.15,"currency":"RUB"},'
            b'"operationDate":"2026-12-01T10:00:00+03:00","direction":"IN","status":"COMPLETED"},'
            b'{"id":"op-2","accountId":"acct-1","amount":{"amount":3.05,"currency":"RUB"},'
            b'"operationDate":"2026-12-02T10:00:00+03:00","direction":"OUT","status":"BOOKED"},'
            b'{"id":"op-3","accountId":"acct-1","amount":{"amount":2.00,"currency":"USD"},'
            b'"operationDate":"2026-12-02T12:00:00+03:00","direction":"OUT","status":"PENDING"},'
            b'{"id":"op-4","accountId":"acct-1","amount":{"amount":5.00,"currency":"RUB"},'
            b'"operationDate":"2026-12-02T13:00:00+03:00","status":"SUCCEEDED"}]}',
        )
    )

    operations = capture.summary()["operations"]
    assert operations["received_count"] == 4
    assert operations["income_totals"] == [{"currency": "RUB", "amount": "10.15"}]
    assert operations["expense_totals"] == [{"currency": "RUB", "amount": "3.05"}]
    assert operations["excluded_from_totals"] == 2
    assert operations["history_completeness"] == "partial"
    assert operations["status"] == "partial"


def test_empty_operations_response_is_a_fresh_valid_response() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(OPERATIONS_PATH, b'{"hasMore":false,"payload":[]}'))

    assert capture.operations_status.status == "success"
    assert capture.operations_status.received_at is not None
    assert capture.operations_data_received_at is not None
    assert capture.operation_payload_rows == 0
    assert capture.summary()["sync_lifecycle"]["operations_response_state"] == "received"
    assert [event["name"] for event in capture.summary()["stage_events"]] == [
        "OPERATIONS_RESPONSE_RECEIVED",
        "OPERATIONS_RESPONSE_VALIDATED",
    ]


def test_only_exact_https_get_endpoints_are_observed() -> None:
    capture = TBankCapture()
    body = b'{"payload":[]}'
    capture.on_response(FakeResponse(ACCOUNTS_PATH, body, method="POST"))
    capture.on_response(
        FakeResponse("/api/common/v1/other", body)
    )
    capture.on_response(
        SimpleNamespace(
            request=SimpleNamespace(method="GET"),
            url=f"https://evil.example{ACCOUNTS_PATH}",
            status=200,
            headers={"content-type": "application/json"},
            body=lambda: body,
        )
    )
    for url in (
        f"http://www.tbank.ru{ACCOUNTS_PATH}",
        f"https://api.tbank.ru{ACCOUNTS_PATH}",
        f"https://www.tbank.ru.evil.example{ACCOUNTS_PATH}",
        f"https://www.tbank.ru:4443{ACCOUNTS_PATH}",
        f"https://user:pass@www.tbank.ru{ACCOUNTS_PATH}",
    ):
        capture.on_response(
            SimpleNamespace(
                request=SimpleNamespace(method="GET"),
                url=url,
                status=200,
                headers={"content-type": "application/json"},
                body=lambda: body,
            )
        )
    assert capture.summary()["accounts"]["status"] == "not_captured"


def test_anonymous_mode_financial_request_blocker_is_exact() -> None:
    for path in (ACCOUNTS_PATH, OPERATIONS_PATH):
        assert _is_financial_api_url(f"https://www.tbank.ru{path}?synthetic=value")
    for url in (
        f"http://www.tbank.ru{ACCOUNTS_PATH}",
        f"https://api.tbank.ru{ACCOUNTS_PATH}",
        f"https://www.tbank.ru:4443{ACCOUNTS_PATH}",
        f"https://www.tbank.ru{ACCOUNTS_PATH}/extra",
        "https://www.tbank.ru/api/public/homepage",
    ):
        assert not _is_financial_api_url(url)


def test_expired_session_stops_capture_without_recording_url() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(OPERATIONS_PATH, b"{}", status=401))
    report = json.dumps(capture.summary(), ensure_ascii=False)
    assert capture.summary()["operations"]["status"] == "session_expired"
    assert capture.summary()["capture_stopped"] is True
    assert "synthetic-secret" not in report
    operations_events = [
        event for event in capture.summary()["stage_events"]
        if event["name"] in {
            "OPERATIONS_RESPONSE_RECEIVED", "OPERATIONS_RESPONSE_VALIDATED"
        }
    ]
    assert [event["result"] for event in operations_events] == ["success", "failed"]
    assert operations_events[-1]["reason"] == "bank_response_rejected"


def test_json_session_expiry_marker_stops_capture() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b'{"resultCode":"SESSION_EXPIRED"}'))
    assert capture.summary()["accounts"]["status"] == "session_expired"
    assert capture.summary()["balances"]["status"] == "session_expired"
    assert capture.summary()["capture_stopped"] is True


def test_access_denial_stops_without_claiming_session_expired() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b"{}", status=403))
    summary = capture.summary()
    assert summary["accounts"]["status"] == "access_denied"
    assert summary["balances"]["status"] == "access_denied"
    assert summary["capture_stopped"] is True


def test_unexpected_json_and_duplicate_keys_stop_capture_safely() -> None:
    for body in (b"[]", b'{"payload":[],"payload":[]}'):
        capture = TBankCapture()
        capture.on_response(FakeResponse(ACCOUNTS_PATH, body))
        summary = capture.summary()
        assert summary["accounts"]["status"] == "failed"
        assert summary["capture_stopped"] is False


def test_response_timeout_is_sanitized_and_stops_capture() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, TimeoutError("synthetic-secret")))
    report = json.dumps(capture.summary(), ensure_ascii=False)
    assert capture.summary()["accounts"]["status"] == "failed"
    assert capture.summary()["capture_stopped"] is False
    assert "synthetic-secret" not in report


def test_incomplete_account_rows_are_reported_without_default_values() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b'{"payload":[{"id":"acct-1"}]}'))
    summary = capture.summary()
    assert summary["accounts"]["status"] == "partial"
    assert summary["accounts"]["items"] == []
    assert summary["balances"]["status"] == "partial"


def test_incomplete_rows_counts_unparsed_rows_not_missing_available_balance() -> None:
    valid_rows = [
        {
            "id": f"acct-{index}",
            "name": "Synthetic",
            "accountType": "DEBIT",
            "currency": {"code": 643},
        }
        for index in range(10)
    ]
    invalid_rows = [{"id": f"invalid-{index}"} for index in range(5)]
    body = json.dumps({"payload": valid_rows + invalid_rows}).encode()
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, body))

    accounts = capture.summary()["accounts"]
    assert accounts["rows_received"] == 15
    assert accounts["parsed_accounts"] == 10
    assert accounts["incomplete_rows"] == 5
    assert capture.summary()["balances"]["rows_missing_available_balance"] == 10


def test_account_rejection_summary_identifies_missing_product_fields() -> None:
    payload = {
        "payload": [
            {"id": "synthetic-one", "accountType": "SYNTHETIC"},
            {
                "name": "Synthetic two",
                "accountType": "SYNTHETIC",
                "currency": {"code": 643},
            },
            {"id": "synthetic-three", "name": "Synthetic three", "currency": {"code": 643}},
            {"id": "synthetic-four", "name": "Synthetic four", "accountType": "SYNTHETIC"},
        ]
    }
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, json.dumps(payload).encode()))

    accounts = capture.summary()["accounts"]

    assert accounts["parsed_accounts"] == 0
    assert accounts["incomplete_rows"] == 4
    assert accounts["rejection_counts_by_category"] == {
        "missing_account_type": 1,
        "missing_currency": 2,
        "missing_name": 1,
        "missing_or_invalid_id": 1,
    }


def test_observed_debit_credit_statuses_aggregate_gross_flows_conservatively() -> None:
    rows = []
    for index in range(283):
        rows.append(("Debit", "OK", index))
    for index in range(40):
        rows.append(("Credit", "OK", 283 + index))
    for index in range(2):
        rows.append(("Debit", "FAILED", 323 + index))
    rows.append(("Credit", "WAITING", 325))
    payload = {
        "payload": [
            {
                "id": f"synthetic-row-{index}",
                "operationId": f"synthetic-operation-{index}",
                "operationTime": {"milliseconds": 978307200000 + index},
                "account": "synthetic-account",
                "amount": {"value": 1.00, "currency": {"strCode": "RUB"}},
                "type": operation_type,
                "status": status,
            }
            for operation_type, status, index in rows
        ]
    }
    capture = TBankCapture()
    capture.on_response(FakeResponse(OPERATIONS_PATH, json.dumps(payload).encode()))

    operations = capture.summary()["operations"]

    assert operations["received_count"] == 326
    assert operations["gross_debit_totals"] == [{"currency": "RUB", "amount": "283.0"}]
    assert operations["gross_credit_totals"] == [{"currency": "RUB", "amount": "40.0"}]
    assert operations["unclassified_debit_totals"] == operations["gross_debit_totals"]
    assert operations["unclassified_credit_totals"] == operations["gross_credit_totals"]
    assert operations["classified_consumer_expense_totals"] == []
    assert operations["classified_external_income_totals"] == []
    assert operations["internal_transfer_totals"] == []
    assert "remain unclassified" in operations["flow_classification_note"]
    assert operations["unclassified_flow_count"] == 323
    assert operations["failed_status_count"] == 2
    assert operations["unknown_status_count"] == 1
    assert operations["excluded_from_totals"] == 3
    assert operations["income_totals"] == []
    assert operations["expense_totals"] == []
    assert operations["history_completeness"] == "unknown"


def test_confirmed_operation_shape_is_checked_offline_without_invented_date() -> None:
    fixture_path = Path(__file__).parent / "fixtures" / "tbank_operations_confirmed_shape.json"
    body = fixture_path.read_bytes()
    payload = _decode_response(body)
    row = payload["payload"][0]
    assert isinstance(row, dict)
    assert _money(row["amount"]) == Decimal("125.25")
    assert _currency(row, row["amount"]) == "RUB"
    assert _operation_identifier(row) == "synthetic-operation-001"

    capture = TBankCapture()
    capture.on_response(FakeResponse(OPERATIONS_PATH, body))
    summary = capture.summary()
    operation_diagnostics = summary["response_diagnostics"]["operations"]
    assert summary["operations"]["unusable_rows"] == 1
    assert summary["operations"]["received_count"] == 0
    assert summary["operations"]["rejection_counts_by_category"] == {
        "ambiguous_field": 0,
        "duplicate_operation": 0,
        "missing_or_invalid_account_id": 0,
        "missing_or_invalid_amount": 0,
        "missing_or_invalid_currency": 0,
        "missing_or_invalid_date": 1,
        "non_object_row": 0,
        "other_row_error": 0,
    }
    assert operation_diagnostics["known_field_shapes"]["operations.date"] == "missing"
    assert (
        operation_diagnostics["known_field_shapes"]["operations.operation_id.value"]
        == "string"
    )
    assert summary["capture_stopped"] is False
    assert summary["browser_diagnostic"] is None
    rendered = json.dumps(operation_diagnostics)
    assert "synthetic-operation-001" not in rendered
    assert "synthetic-account-001" not in rendered


def test_payload_array_accounts_ignore_nested_collections_and_parse_currency_object() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            ACCOUNTS_PATH,
            b'{"payload":[{"id":"synthetic-account-id","name":"Synthetic",'
            b'"accountType":"DEBIT","currency":{"code":"RUB","name":"Rouble"},'
            b'"availableBalance":{"amount":1250.10,"currency":{"code":"RUB"}},'
            b'"left":{"accounts":[]},"right":{"accountList":[]}}]}',
        )
    )

    summary = capture.summary()
    diagnostic = summary["response_diagnostics"]["accounts"]
    assert diagnostic["root_known_fields"] == {"payload": "array"}
    assert diagnostic["known_field_types"] == {
        "account_type": "string",
        "available_balance": "object",
        "currency": "object",
        "id": "string",
        "name": "string",
    }
    assert diagnostic["validation_error_category"] is None
    assert summary["accounts"]["status"] == "success"
    assert summary["balances"]["status"] == "success"
    assert summary["accounts"]["items"][0]["currency"] == "RUB"
    assert summary["accounts"]["items"][0]["available_balance"] == "1250.10"
    assert diagnostic["known_field_shapes"]["accounts.available_balance.amount"] == "number"
    rendered = json.dumps(diagnostic, ensure_ascii=False)
    secret_like_values = ("synthetic-account-id", "Synthetic", "1250.10", "Rouble")
    for secret_like in secret_like_values:
        assert secret_like not in rendered


def test_account_shape_journal_recognizes_known_credit_fields_without_values() -> None:
    shapes = _safe_field_shapes(
        [{
            "moneyAmount": {"amount": "123.45"},
            "debtAmount": {"value": "456.78"},
            "debtBalance": 12,
            "currentMinimalPayment": 20,
            "nextPaymentAmount": 30,
            "pastDueDebt": 40,
            "goalAmount": 50,
        }],
        "accounts",
    )

    assert shapes["accounts.money_amount.amount"] == "string"
    assert shapes["accounts.debt_amount.value"] == "string"
    assert shapes["accounts.debt_balance"] == "number"
    assert shapes["accounts.current_minimal_payment"] == "number"
    assert shapes["accounts.next_payment_amount"] == "number"
    assert shapes["accounts.past_due_debt"] == "number"
    assert shapes["accounts.goal_amount"] == "number"
    assert "123.45" not in str(shapes)


def test_money_preserves_zero_missing_values_and_separates_credit_limit() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            ACCOUNTS_PATH,
            b'{"payload":['
            b'{"id":"zero","name":"Zero","accountType":"DEBIT",'
            b'"currency":{"code":643},"availableBalance":{"value":{"amount":"0.00"}},'
            b'"creditDebt":{"amount":{"value":"0.00"}},'
            b'"availableCreditLimit":{"amount":"9999.00"},"ownFunds":{"amount":"5.00"}},'
            b'{"id":"missing","name":"Missing","accountType":"DEBIT",'
            b'"currency":{"code":643}}]}',
        )
    )

    summary = capture.summary()
    rows = summary["accounts"]["items"]
    assert rows[0]["available_balance"] == "0.00"
    assert rows[0]["credit_debt"] == "0.00"
    assert rows[1]["available_balance"] is None
    assert rows[1]["credit_debt"] is None
    assert summary["accounts"]["incomplete_rows"] == 0
    assert summary["balances"]["status"] == "partial"
    assert summary["response_diagnostics"]["accounts"]["known_field_shapes"][
        "accounts.available_balance.value.amount"
    ] == "string"


def test_confirmed_account_fields_parse_separately_and_preserve_missing_values() -> None:
    fixture = Path(__file__).parent / "fixtures" / "tbank_accounts_confirmed_fields.json"
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, fixture.read_bytes()))

    summary = capture.summary()
    first, second, third = summary["accounts"]["items"]

    assert first["available_balance"] == "300.25"
    assert first["money_amount"] == "350.25"
    assert first["money_amount_currency"] == "RUB"
    assert first["debt_amount"] == "225.25"
    assert first["debt_balance"] == "275.25"
    assert first["credit_limit"] == '375.25'
    assert first["current_minimal_payment"] == "150.25"
    assert first["next_payment_amount"] == '175.25'
    assert first["next_payment_date"] == '2000-01-01T00:00:00+00:00'
    assert datetime.fromisoformat(first["next_payment_date"]).utcoffset() == UTC.utcoffset(None)
    assert first["grace_period_end_date"] == '2000-01-03T00:00:00+00:00'
    assert first["remaining_payments_count"] == 12
    assert first["past_due_debt"] == '3.5'
    assert first["goal_amount"] == '425.25'
    assert second["available_balance"] is None
    assert second["money_amount"] is None
    assert second["debt_amount"] is None
    assert second["debt_balance"] is None
    assert second["credit_limit"] is None
    assert third["debt_amount"] == '-200.25'
    assert third["debt_balance"] == '-250.25'
    assert third["credit_limit"] == '-325.25'
    assert summary["accounts"]["incomplete_rows"] == 0
    assert summary["accounts"]["items"][0]["identifier"] == '••••1234'


def test_confirmed_operation_fields_keep_amounts_and_enums_uninterpreted() -> None:
    fixture = Path(__file__).parent / "fixtures" / "tbank_operations_confirmed_fields.json"
    capture = TBankCapture()
    capture.on_response(FakeResponse(OPERATIONS_PATH, fixture.read_bytes()))

    summary = capture.summary()
    operations = summary["operations"]
    first, second = operations["items"]

    assert operations["received_count"] == 2
    assert first["amount"] == '100.25'
    assert first["currency"] == "RUB"
    assert first["account_amount"] == "400.25"
    assert first["account_currency"] == "USD"
    assert first["cashback_amount"] == '0.3'
    assert first["operation_time"] == '2000-01-01T00:00:00+00:00'
    assert first["type"] == "SYNTHETIC_TYPE"
    assert first["status"] == "SYNTHETIC_STATUS"
    assert first["description"] == 'Synthetic shop ••••1234'
    assert first["category_info_type"] == "object"
    assert first["brand_type"] == "object"
    assert first["id"] == "••••9999"
    assert first["operation_id"] == "••••4444"
    diagnostics = summary["response_diagnostics"]["operations"]
    assert diagnostics["known_field_types"]["id"] == "string"
    assert diagnostics["known_field_types"]["operation_id"] == "object,string"
    assert first["account"] == '••••1234'
    assert second["amount"] == "0"
    assert second["account_amount"] is None
    assert second["account_currency"] is None
    assert second["cashback_amount"] is None
    assert second["brand_type"] is None
    assert operations["income_totals"] == []
    assert operations["expense_totals"] == []
    assert operations["history_completeness"] == "unknown"


def test_ambiguous_legacy_aliases_report_only_conflicting_paths() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            OPERATIONS_PATH,
            b'{"payload":[{"accountId":"synthetic-account-id-one",'
            b'"account_id":"synthetic-account-id-two",'
            b'"amount":{"value":1,"currency":{"strCode":"RUB"}},'
            b'"operationTime":{"milliseconds":978393600000}}]}',
        )
    )

    summary = capture.summary()
    diagnostics = summary["response_diagnostics"]["operations"]
    assert summary["operations"]["rejection_counts_by_category"]["ambiguous_field"] == 1
    assert diagnostics["conflicting_field_paths"] == {
        "operations[].accountId": 1,
        "operations[].account_id": 1,
    }
    rendered = json.dumps(summary)
    assert "synthetic-account-id-one" not in rendered
    assert "synthetic-account-id-two" not in rendered


def test_operation_id_is_dedupe_key_while_generic_id_is_retained_separately() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            OPERATIONS_PATH,
            b'{"payload":['
            b'{"id":"synthetic-row-id-1111","operationId":"synthetic-op-id-2222",'
            b'"account":"synthetic-account-id",'
            b'"operationTime":{"milliseconds":978393600000},'
            b'"amount":{"value":2.50,"currency":{"strCode":"RUB"}}},'
            b'{"id":"synthetic-row-id-2222","operationId":"synthetic-op-id-2222",'
            b'"account":"synthetic-account-id",'
            b'"operationTime":{"milliseconds":978393600000},'
            b'"amount":{"value":2.50,"currency":{"strCode":"RUB"}}}]}',
        )
    )

    summary = capture.summary()

    assert summary["operations"]["received_count"] == 1
    assert summary["operations"]["rejection_counts_by_category"]["ambiguous_field"] == 0
    assert summary["operations"]["items"][0]["id"] == "••••1111"
    assert summary["operations"]["items"][0]["operation_id"] == "••••2222"


def test_numeric_iso_currency_codes_are_normalized() -> None:
    codes = {"643": "RUB", "840": "USD", "978": "EUR", "156": "CNY", "985": "PLN"}
    rows = b",".join(
        (
            b'{"id":"' + code.encode() + b'","name":"Synthetic",'
            b'"accountType":"DEBIT","currency":{"code":' + code.encode() + b'},'
            b'"availableBalance":{"amount":"1.00"}}'
        )
        for code in codes
    )
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b'{"payload":[' + rows + b"]}"))

    actual = {row["identifier"]: row["currency"] for row in capture.summary()["accounts"]["items"]}
    assert actual == {f"••••{code[-4:]}": currency for code, currency in codes.items()}


def test_operations_payload_array_parses_without_recursive_collection_ambiguity() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            OPERATIONS_PATH,
            b'{"payload":[{"id":"op-synthetic","accountId":"acct-synthetic",'
            b'"amount":{"value":{"amount":"12.30","currency":{"code":643}}},'
            b'"operationDate":"2026-12-02T10:00:00+03:00","status":"COMPLETED",'
            b'"meta":{"operations":[],"items":[]}}]}',
        )
    )

    summary = capture.summary()
    diagnostic = summary["response_diagnostics"]["operations"]
    assert summary["operations"]["received_count"] == 1
    assert summary["operations"]["income_totals"] == []
    assert summary["operations"]["excluded_from_totals"] == 1
    assert diagnostic["root_known_fields"] == {"payload": "array"}
    assert diagnostic["known_field_types"]["amount"] == "object,string"
    assert diagnostic["known_field_shapes"]["operations.amount.value.amount"] == "string"
    assert diagnostic["known_field_shapes"]["operations.currency"] == "missing"
    assert capture.operations_status.status == "success"


def test_duplicate_account_ids_fail_closed() -> None:
    row = (
        b'{"id":"duplicate-id","name":"Synthetic",'
        b'"accountType":"DEBIT","currency":{"code":"RUB"},'
        b'"availableBalance":{"amount":1}}'
    )
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b'{"payload":[' + row + b"," + row + b"]}"))

    summary = capture.summary()
    assert summary["accounts"]["status"] == "failed"
    assert summary["balances"]["status"] == "failed"
    assert (
        summary["response_diagnostics"]["accounts"]["validation_error_category"]
        == "duplicate_account_id"
    )


def test_malformed_json_diagnostics_do_not_include_body_or_url() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b"synthetic-private-response"))

    summary = capture.summary()
    diagnostic = summary["response_diagnostics"]["accounts"]
    assert diagnostic["root_json_type"] is None
    assert diagnostic["validation_error_category"] == "json_decode_error"
    assert diagnostic["body_size_bytes"] == len(b"synthetic-private-response")
    rendered = json.dumps(summary, ensure_ascii=False)
    assert "synthetic-private-response" not in rendered
    assert "sessionid=" not in rendered


def test_first_capture_stop_reason_is_preserved() -> None:
    capture = TBankCapture()
    capture._stop("invalid_response")
    capture._stop("browser_error")

    assert capture.summary()["stop_reason"] == "invalid_response"


def test_accounts_and_diagnostics_survive_later_operations_failure() -> None:
    capture = TBankCapture()
    capture.on_response(
        FakeResponse(
            ACCOUNTS_PATH,
            b'{"payload":[{"id":"acct-synthetic","name":"Synthetic",'
            b'"accountType":"DEBIT","currency":{"code":643},'
            b'"availableBalance":{"amount":"0.00"}}]}',
        )
    )
    capture.on_response(FakeResponse(OPERATIONS_PATH, b'{"payload":{}}'))

    summary = capture.summary()
    assert summary["accounts"]["status"] == "success"
    assert summary["accounts"]["items"][0]["available_balance"] == "0.00"
    assert summary["operations"]["status"] == "failed"
    assert summary["response_diagnostics"]["accounts"] is not None
    assert summary["response_diagnostics"]["operations"]["validation_error_category"] == (
        "payload_not_array"
    )


def test_unvisited_operations_section_remains_not_captured() -> None:
    capture = TBankCapture()
    capture.on_response(FakeResponse(ACCOUNTS_PATH, b'{"payload":[]}'))

    summary = capture.summary()
    assert summary["operations"]["status"] == "not_captured"
    assert summary["response_diagnostics"]["operations"] is None
    assert summary["stop_reason"] is None


def test_schema_only_integrates_passive_responses_without_retaining_financial_rows() -> None:
    capture = TBankCapture(schema_only=True)
    capture.on_response(
        FakeResponse(
            ACCOUNTS_PATH,
            b'{"payload":[{"availableBalance":{"amount":98765.43,'
            b'"currency":{"code":643}},"creditDebt":"123.45",'
            b'"accountId":"synthetic-account-id","customerName":"synthetic-person"}]}',
        )
    )
    capture.on_response(
        FakeResponse(
            OPERATIONS_PATH,
            b'{"payload":[{"operationDate":"synthetic-private-date",'
            b'"amount":{"value":54321.10,"currency":{"code":643}},'
            b'"account_id":"synthetic-account-id",'
            b'"operation_id":{"value":"synthetic-operation-id"}}]}',
        )
    )

    summary = capture.schema_summary()
    rendered = json.dumps(summary)
    account_fields = {
        field["path"]: field
        for field in summary["accounts"]["schema"]["fields"]
    }
    operation_fields = {
        field["path"]: field
        for field in summary["operations"]["schema"]["fields"]
    }

    assert summary["accounts"]["status"] == "success"
    assert summary["operations"]["status"] == "success"
    assert "$.payload[].availableBalance.amount" in account_fields
    assert account_fields["$.payload[].availableBalance.amount"]["types"] == ["number"]
    assert "$.payload[].creditDebt" in account_fields
    assert "$.payload[].operationDate" in operation_fields
    assert operation_fields["$.payload[].operationDate"]["types"] == ["string"]
    assert "$.payload[].amount.value" in operation_fields
    assert capture.accounts == []
    assert capture.transactions == []
    for private_value in (
        "98765.43",
        "123.45",
        "54321.10",
        "synthetic-private-date",
        "synthetic-account-id",
        "synthetic-operation-id",
        "synthetic-person",
    ):
        assert private_value not in rendered
    assert "accountId" not in rendered
    assert "operation_id" not in rendered


def test_schema_only_stops_on_bank_access_denial() -> None:
    capture = TBankCapture(schema_only=True)

    capture.on_response(FakeResponse(ACCOUNTS_PATH, b"{}", status=403))

    summary = capture.schema_summary()
    assert summary["capture_stopped"] is True
    assert summary["stop_reason"] == "access_denied"
    assert summary["accounts"]["schema"] is None


def test_schema_only_stops_on_protection_response_inside_success_status() -> None:
    capture = TBankCapture(schema_only=True)

    capture.on_response(
        FakeResponse(OPERATIONS_PATH, b'{"captcha":true,"payload":[]}')
    )

    summary = capture.schema_summary()
    assert summary["capture_stopped"] is True
    assert summary["stop_reason"] == "access_denied"
    assert summary["operations"]["schema"] is None


def test_browser_error_diagnostic_contains_only_stage_and_category(monkeypatch) -> None:
    from easy_finance.auth import browser
    from easy_finance.services.tbank_capture import capture_with_browser

    class Error(Exception):
        pass

    class FakePlaywrightManager:
        def __enter__(self):
            return object()

        def __exit__(self, *_args):
            return False

    playwright_module = ModuleType("playwright")
    sync_api_module = ModuleType("playwright.sync_api")
    sync_api_module.Error = Error
    sync_api_module.sync_playwright = FakePlaywrightManager
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api_module)

    @contextmanager
    def failing_context(_playwright, *, headless=False):
        assert headless is False
        raise Error("synthetic secret path")
        yield

    monkeypatch.setattr(browser, "persistent_firefox_context", failing_context)
    summary = capture_with_browser(prompt=lambda _message: "")

    assert summary["stop_reason"] == "browser_error"
    assert summary["browser_diagnostic"] == {
        "stage": "launch_firefox_context",
        "exception_category": "playwright_error",
    }
    assert "synthetic secret path" not in json.dumps(summary)


def test_automated_capture_records_owned_context_close(monkeypatch) -> None:
    from easy_finance.auth import browser
    from easy_finance.services import automated_sync
    from easy_finance.services.tbank_capture import capture_with_browser

    class FakePage:
        url = "https://www.tbank.ru/auth/login/"

        def on(self, *_args):
            return None

        def goto(self, *_args, **_kwargs):
            return None

    class FakeContext:
        def __init__(self):
            self.pages = [FakePage()]
            self.closed = False

        def route(self, *_args, **_kwargs):
            return None

        def on(self, *_args):
            return None

    context = FakeContext()

    class FakePlaywrightManager:
        def __enter__(self):
            return object()

        def __exit__(self, *_args):
            return False

    playwright_module = ModuleType("playwright")
    sync_api_module = ModuleType("playwright.sync_api")
    sync_api_module.Error = Exception
    sync_api_module.sync_playwright = FakePlaywrightManager
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api_module)

    @contextmanager
    def fake_persistent_context(_playwright, *, headless=False):
        assert headless is False
        try:
            yield context
        finally:
            context.closed = True

    monkeypatch.setattr(browser, "persistent_firefox_context", fake_persistent_context)
    monkeypatch.setattr(
        browser, "local_profile_status", lambda: SimpleNamespace(value="unknown")
    )

    def fake_flow(_page, capture, **_kwargs):
        capture.record_stage_event("AUTHORIZED_UI_DETECTED")
        capture.record_stage_event("OPERATIONS_NAVIGATION_STARTED")
        capture.record_stage_event("OPERATIONS_ROUTE_REACHED")
        capture.record_stage_event("OPERATIONS_RESPONSE_RECEIVED")
        capture.record_stage_event("OPERATIONS_RESPONSE_VALIDATED")

    monkeypatch.setattr(automated_sync, "run_automated_sync_flow", fake_flow)
    summary = capture_with_browser(automated=True, prompt=lambda _message: "")

    assert context.closed is True
    assert summary["stage_events"][-1]["name"] == "BROWSER_CONTEXT_CLOSED"
    assert summary["stage_events"][-1]["result"] == "success"

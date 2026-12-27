import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from easy_finance.cli import app
from easy_finance.services.schema_inspector import SchemaInputError, inspect_json_schema

FIXTURE = Path(__file__).parent / "fixtures" / "schema_analysis_synthetic.json"


def test_synthetic_fixture_reports_paths_types_and_presence_without_values() -> None:
    schema = inspect_json_schema(FIXTURE.read_bytes())
    output = json.dumps(schema)
    fields = {field["path"]: field for field in schema["fields"]}

    assert fields["$.payload[]"]["types"] == ["object"]
    assert fields["$.payload[].operationDate"]["types"] == ["string"]
    assert fields["$.payload[].operationDate"]["presence_percent"] == 50.0
    assert fields["$.payload[].amount.value"]["types"] == ["number"]
    assert fields["$.payload[].amount.currency.code"]["types"] == ["number"]
    assert fields["$.payload[].available_balance"]["types"] == ["number"]
    assert fields["$.payload[].credit_debt"]["types"] == ["null", "number"]
    assert "$..*" not in output
    assert "$.payload[].*" in output
    assert schema["dynamic_keys_omitted"] == 2
    assert schema["sensitive_fields_omitted"] == 6
    for private_value in (
        "synthetic-date-one",
        "synthetic-private-name",
        "synthetic-secret-token",
        "synthetic-account-id",
        "synthetic-dynamic-value",
        "12.34",
    ):
        assert private_value not in output
    assert "customerName" not in output
    assert "sessionToken" not in output
    assert "account_id" not in output
    assert "00000000-0000-4000-8000-000000000001" not in output


def test_schema_command_reads_stdin_and_emits_only_structure() -> None:
    result = CliRunner().invoke(
        app,
        ["schema"],
        input='{"payload":[{"operationDate":"private-date"}]}',
    )

    assert result.exit_code == 0
    assert "$.payload[].operationDate" in result.stdout
    assert "private-date" not in result.stdout


@pytest.mark.parametrize(
    ("source", "category"),
    [
        (b"{invalid", "invalid_json"),
        (b'{"a":1,"a":2}', "duplicate_json_key"),
        (b"NaN", "invalid_json_constant"),
    ],
)
def test_schema_rejects_invalid_json_safely(source: bytes, category: str) -> None:
    with pytest.raises(SchemaInputError) as error:
        inspect_json_schema(source)
    assert error.value.category == category


def test_schema_rejects_oversized_input_without_echoing_content() -> None:
    with pytest.raises(SchemaInputError) as error:
        inspect_json_schema(b" " * (4 * 1024 * 1024 + 1))
    assert error.value.category == "input_size_limit"


def test_schema_collapses_dynamic_map_keys_and_nested_arrays() -> None:
    schema = inspect_json_schema(
        '{"balances":{"643":{"amount":1},"840":{"amount":2}},'
        '"transactions":[[{"status":true}]]}'
    )
    fields = {field["path"]: field for field in schema["fields"]}

    assert "$.balances.*.amount" in fields
    assert "643" not in json.dumps(schema)
    assert "840" not in json.dumps(schema)
    assert "$.transactions[][].status" in fields

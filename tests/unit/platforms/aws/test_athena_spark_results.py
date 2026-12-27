from __future__ import annotations

import io
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.aws import AthenaSparkAdapter

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def _adapter() -> AthenaSparkAdapter:
    with (
        patch("benchbox.platforms.aws.athena_spark_adapter.BOTO3_AVAILABLE", True),
        patch("benchbox.platforms.aws.athena_spark_adapter.boto3", MagicMock()),
        patch("benchbox.platforms.aws.athena_spark_adapter.CloudSparkStaging") as mock_staging,
    ):
        mock_staging.from_uri.return_value = MagicMock()
        return AthenaSparkAdapter(compute_resource="wg", s3_staging_dir="s3://bucket/path")


def test_get_calculation_result_uses_the_result_location_without_stdout() -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution.return_value = {"Result": {"ResultS3Uri": "s3://bucket/results/calc.json"}}

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_read_results_from_s3", return_value=[{"x": 1}]) as mock_read,
    ):
        results = adapter._get_calculation_result("calc-1")

    assert results == [{"x": 1}]
    mock_read.assert_called_once_with("s3://bucket/results/calc.json")


@pytest.mark.parametrize("response", [{"Result": {}}, RuntimeError("boom")], ids=["no location", "status call fails"])
def test_get_calculation_result_raises_when_it_cannot_be_read(response) -> None:
    adapter = _adapter()
    client = MagicMock()
    client.get_calculation_execution.side_effect = [response]

    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        pytest.raises(RuntimeError, match="Could not read the result of Athena Spark calculation calc-1"),
    ):
        adapter._get_calculation_result("calc-1")


def test_read_results_from_s3_parses_json_lines() -> None:
    adapter = _adapter()
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: b'{"a": 1}\n{"b": 2}\n')}

    with patch.object(adapter, "_get_s3_client", return_value=s3):
        results = adapter._read_results_from_s3("s3://bucket/key/data.json")

    assert len(results) == 2


def test_read_results_from_s3_handles_plain_text() -> None:
    adapter = _adapter()
    s3 = MagicMock()
    s3.get_object.return_value = {"Body": MagicMock(read=lambda: b"not json\n")}

    with patch.object(adapter, "_get_s3_client", return_value=s3):
        results = adapter._read_results_from_s3("s3://bucket/key/data.txt")

    assert results[0]["output"] == "not json"


@contextmanager
def _calculation_with_both_locations(stdout: bytes | None):
    adapter = _adapter()
    adapter._session_id = "sess-1"
    client = MagicMock()
    client.get_calculation_execution.return_value = {
        "Result": {"ResultS3Uri": "s3://bucket/calc/results", "StdOutS3Uri": "s3://bucket/calc/stdout"}
    }

    def get_object(Bucket: str, Key: str) -> dict:
        if Key != "calc/stdout" or stdout is None:
            raise RuntimeError("NoSuchKey")
        return {"Body": io.BytesIO(stdout)}

    s3 = MagicMock()
    s3.get_object.side_effect = get_object
    with (
        patch.object(adapter, "_submit_calculation", return_value=("calc-1", "COMPLETED")),
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_get_s3_client", return_value=s3),
    ):
        yield adapter


def test_first_run_lookup_of_an_empty_database_reads_stdout() -> None:
    border = b"+--------+---------+-----------+-----------+\n"
    header = b"|database|tableName|isTemporary|information|\n"

    with _calculation_with_both_locations(border + header + border + border) as adapter:
        assert adapter._lookup_spark_tables(None, "benchbox", ["orders"]) == {}


def test_query_reads_its_rows_from_stdout() -> None:
    with _calculation_with_both_locations(b"|  x|\n| 42|\n") as adapter:
        result = adapter.execute_query(None, "SELECT 42 AS x", "q1")

    assert result["status"] == "SUCCESS"
    assert result["results"] == [{"output": "|  x|"}, {"output": "| 42|"}]


def test_unreadable_stdout_fails_the_query_and_stops_the_lookup() -> None:
    with _calculation_with_both_locations(None) as adapter:
        result = adapter.execute_query(None, "SELECT 42 AS x", "q1")
        with pytest.raises(ConfigurationError, match="no table was changed.*Could not read the result"):
            adapter._lookup_spark_tables(None, "benchbox", ["orders"])

    assert result["status"] == "FAILED"
    assert result["rows_returned"] == 0
    assert "Could not read the result of Athena Spark calculation calc-1: NoSuchKey" in result["error"]

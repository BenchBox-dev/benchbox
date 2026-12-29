from __future__ import annotations

import ast
import contextlib
import inspect
import io
import json
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from benchbox.core.exceptions import ConfigurationError
from benchbox.platforms.aws import AthenaSparkAdapter
from benchbox.platforms.aws.athena_spark_adapter import _emit_result_rows

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


TAIL = '{"id":2}\n{"id":3}\nBENCHBOX_ROWS_END\n'


class _Frame:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def toJSON(self) -> SimpleNamespace:
        encoded = [
            json.dumps(
                {name: value for name, value in row.items() if value is not None},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for row in self.rows
        ]
        return SimpleNamespace(collect=lambda: encoded)

    def show(self, n: int = 20, truncate: bool = True) -> None:
        print("+---+")
        for row in self.rows[:n]:
            print("|" + "|".join(str(value) for value in row.values()) + "|")
        print("+---+")


@contextlib.contextmanager
def _session(rows: list[dict[str, Any]], cut: Callable[[str], str] = str) -> Iterator[AthenaSparkAdapter]:
    with (
        patch("benchbox.platforms.aws.athena_spark_adapter.BOTO3_AVAILABLE", True),
        patch("benchbox.platforms.aws.athena_spark_adapter.boto3", MagicMock()),
        patch("benchbox.platforms.aws.athena_spark_adapter.CloudSparkStaging"),
    ):
        adapter = AthenaSparkAdapter(compute_resource="wg", s3_staging_dir="s3://bucket/path")
    adapter._session_id = "session"
    stdout = io.StringIO()
    spark = SimpleNamespace(sql=lambda query: _Frame(rows))

    def start_calculation_execution(SessionId: str, CodeBlock: str) -> dict[str, str]:
        stdout.seek(0)
        stdout.truncate()
        with contextlib.redirect_stdout(stdout):
            _emit_result_rows(spark, "SELECT * FROM t", "BENCHBOX_ROWS")
        return {"CalculationExecutionId": "calc", "State": "COMPLETED"}

    client = MagicMock()
    client.start_calculation_execution.side_effect = start_calculation_execution
    client.get_calculation_execution_status.return_value = {"Status": {"State": "COMPLETED"}}
    client.get_calculation_execution.return_value = {"Result": {"StdOutS3Uri": "s3://bucket/calc/stdout"}}
    s3 = MagicMock()
    s3.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(cut(stdout.getvalue()).encode("utf-8"))}
    with (
        patch.object(adapter, "_get_athena_client", return_value=client),
        patch.object(adapter, "_get_s3_client", return_value=s3),
    ):
        yield adapter


@pytest.mark.parametrize("count", [0, 1, 100, 101])
def test_query_returns_every_row_and_the_real_count(count: int) -> None:
    rows = [{"id": number} for number in range(count)]

    with _session(rows) as adapter:
        result = adapter.execute_query(None, "SELECT id FROM t", "q1")

    assert result["status"] == "SUCCESS"
    assert result["rows_returned"] == count
    assert result["results"] == rows


def test_query_values_come_back_as_the_json_the_other_spark_services_write() -> None:
    rows = [
        {"price": 1234.5, "day": "2026-01-31", "note": None},
        {"price": 0.01, "day": "1992-02-29", "note": "first\nsecond\r\nthird\u2028fourth é"},
        {"price": 2, "day": "1998-12-01", "note": "+---+\n| x |"},
        {"price": 3, "day": "1998-12-01", "note": "\nBENCHBOX_ROWS_END\nBENCHBOX_ROWS_BEGIN 9"},
    ]

    with _session(rows) as adapter:
        result = adapter.execute_query(None, "SELECT * FROM t", "q1")

    assert result["rows_returned"] == 4
    assert result["results"] == [{"price": 1234.5, "day": "2026-01-31"}, *rows[1:]]


@pytest.mark.parametrize(
    "cut",
    [
        lambda out: out.replace("BENCHBOX_ROWS_END\n", ""),
        lambda out: out.replace(TAIL, ""),
        lambda out: out.replace(TAIL, '{"id'),
        lambda out: out.replace('{"id":2}\n', ""),
        lambda out: "",
    ],
    ids=["no end marker", "cut between rows", "cut inside a row", "a row missing", "empty"],
)
def test_cut_off_output_fails_the_query(cut: Callable[[str], str]) -> None:
    with _session([{"id": 1}, {"id": 2}, {"id": 3}], cut) as adapter:
        result = adapter.execute_query(None, "SELECT id FROM t", "q1")

    assert result["status"] == "FAILED"
    assert result["rows_returned"] == 0
    assert "Could not read the result of Athena Spark calculation calc" in result["error"]


def test_catalog_lookup_reads_every_table_through_the_same_rows() -> None:
    names = [f"t{number}" for number in range(101)]
    rows = [
        {
            "namespace": "benchbox",
            "tableName": name,
            "isTemporary": False,
            "information": f"Database: benchbox\nTable: {name}\nType: EXTERNAL\nProvider: parquet\n"
            f"Location: s3://bucket/path/{name}\n",
        }
        for name in names
    ]

    with _session(rows) as adapter:
        found = adapter._lookup_spark_tables(None, "benchbox", names)

    assert found == {
        name: {"Type": "EXTERNAL", "Provider": "parquet", "Location": f"s3://bucket/path/{name}"} for name in names
    }


def test_submitted_code_is_the_row_emitter_and_one_quoted_call() -> None:
    statement = (
        "SELECT \"a\", 'it''s', 'x\\\\y' AS c\nFROM t\r\nWHERE d = '''quoted''' AND e = '\\U0001f600 \U0001f600'"
    )

    with _session([]) as adapter:
        adapter.execute_query(None, statement, "q1")
        code = adapter._get_athena_client().start_calculation_execution.call_args.kwargs["CodeBlock"]

    emitter = inspect.getsource(_emit_result_rows)
    assert code.startswith(emitter)
    calls = [node.value for node in ast.parse(code.removeprefix(emitter)).body]
    assert [ast.unparse(call.func) for call in calls] == ["spark.sql", "_emit_result_rows"]
    assert [ast.literal_eval(argument) for argument in calls[1].args[1:]] == [statement, "BENCHBOX_ROWS"]
    assert ast.unparse(calls[1].args[0]) == "spark"


def test_a_statement_over_the_code_block_limit_is_not_submitted() -> None:
    with _session([]) as adapter:
        result = adapter.execute_query(None, "SELECT '" + "x" * 68_000 + "'", "q1")
        client = adapter._get_athena_client()
        with pytest.raises(ConfigurationError, match="at most 68,000 characters"):
            adapter._run_spark_ddl("CREATE TABLE " + "x" * 68_000)

    assert result["status"] == "FAILED"
    assert "at most 68,000 characters" in result["error"]
    client.start_calculation_execution.assert_not_called()

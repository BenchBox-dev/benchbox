from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchbox._vendor.sqlglot import exp, parse_one
from benchbox.core.semi_structured.documents import (
    DocumentCapabilityError,
    compile_document_sql,
    document_capability,
    run_document_suite,
)

pytestmark = [pytest.mark.unit, pytest.mark.medium]


@pytest.mark.parametrize(
    ("platform", "table_format", "ddl", "access", "classification"),
    [
        ("Snowflake", None, "DATA VARIANT NOT NULL", "GET_PATH(DATA, 'KIND')", "variant"),
        ("Databricks", "delta", "USING DELTA", "DATA:KIND", "variant"),
        ("Apache Doris", None, "DUPLICATE KEY (EVENT_ID)", "`DATA`['KIND']", "variant"),
        (
            "ClickHouse Server",
            None,
            "DATA JSON NOT NULL) ENGINE=MERGETREE ORDER BY (EVENT_ID)",
            "CAST(DATA.KIND AS NULLABLE(STRING))",
            "document_comparator",
        ),
        ("PostgreSQL", None, "DATA JSONB NOT NULL", "DATA ->> 'KIND'", "document_comparator"),
        ("Redshift", None, "DATA SUPER NOT NULL", "CAST(DATA.KIND AS VARCHAR(MAX))", "document_comparator"),
        ("BigQuery", None, "DATA JSON NOT NULL", "JSON_VALUE(DATA, '$.KIND')", "document_comparator"),
        ("Spark", "delta", "USING DELTA", "VARIANT_GET(DATA, '$.KIND', 'STRING')", "variant"),
        (
            "Spark",
            "iceberg",
            "USING ICEBERG TBLPROPERTIES ('FORMAT-VERSION'='3')",
            "VARIANT_GET(DATA, '$.KIND', 'STRING')",
            "variant",
        ),
    ],
)
def test_compile_native_queries(
    platform: str, table_format: str | None, ddl: str, access: str, classification: str
) -> None:
    capability = document_capability(platform, table_format=table_format)
    statements = {key: sql.upper() for key, sql in compile_document_sql(platform, table_format=table_format).items()}
    assert capability.classification == classification
    assert ddl in statements["create"]
    assert "OR REPLACE" not in statements["create"] and "IF NOT EXISTS" not in statements["create"]
    if platform.startswith("ClickHouse"):
        assert "EVENT_ID INT64" in statements["create"]
    assert access in statements["SS01"] and access in statements["probe"]
    assert "3600000000" in statements["SS03"] and ("%" in statements["SS03"] or "MOD(" in statements["SS03"])
    assert "ORDER BY GRP" in statements["SS01"]
    assert "COUNT(DISTINCT UID)" in statements["SS02"]
    assert all("PARSE_JSON(DATA" not in sql and "GET_JSON_OBJECT" not in sql for sql in statements.values())
    assert "SS03" not in capability.skipped_queries and "SS04" in capability.skipped_queries


def test_document_execution_denials_do_not_open_input_or_touch_connection() -> None:
    with pytest.raises(DocumentCapabilityError, match="enabled=True"):
        run_document_suite(SimpleNamespace(), object(), "unopened.ndjson")
    with pytest.raises(DocumentCapabilityError, match="no native document"):
        run_document_suite(SimpleNamespace(platform_name="SQLite"), object(), "unopened.ndjson", enabled=True)
    with pytest.raises(DocumentCapabilityError, match="requires Delta"):
        compile_document_sql("Databricks", table_format="iceberg")
    with pytest.raises(DocumentCapabilityError, match="Spark 4 or later"):
        run_document_suite(
            SimpleNamespace(platform_name="Spark", table_format="iceberg"),
            SimpleNamespace(version="3.5.5"),
            "unopened.ndjson",
            enabled=True,
            table_format="iceberg",
        )
    with pytest.raises(DocumentCapabilityError, match="native Databricks gateway"):
        run_document_suite(
            SimpleNamespace(platform_name="Databricks", gateway="remote"), object(), "unopened.ndjson", enabled=True
        )
    with pytest.raises(ValueError, match="simple lowercase SQL identifier"):
        compile_document_sql("Snowflake", table="x; DROP TABLE other")
    assert "SS01" in document_capability("SQLite").skipped_queries


class _Cursor:
    def __init__(self, target: _Connection) -> None:
        self.target = target

    def execute(self, sql: str) -> None:
        self.target.statements.append(sql)
        if sql.startswith("CREATE TABLE") and self.target.collision:
            raise RuntimeError("table already exists")

    def fetchall(self) -> list[tuple]:
        return next(self.target.results)

    def close(self) -> None:
        pass


class _Connection:
    def __init__(self, results: list[list[tuple]], *, collision: bool = False) -> None:
        self.results = iter(results)
        self.statements: list[str] = []
        self.collision = collision

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def transaction(self) -> nullcontext[None]:
        return nullcontext()


def _stage(path: Path) -> dict:
    record = {"event_id": 0, "kind": "clicked", "user_id": 3, "time_us": 3_600_000_002, "payload": "'\\😀\n\""}
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return record


def _staged_document(statement: str, dialect: str) -> dict:
    (literal,) = [node.this for node in parse_one(statement, read=dialect).find_all(exp.Literal) if node.is_string]
    return json.loads(literal)


@pytest.mark.parametrize(
    ("platform", "dialect", "parse"),
    [
        ("Snowflake", "snowflake", "PARSE_JSON(doc)"),
        ("Databricks", "databricks", "PARSE_JSON(doc)"),
        ("Apache Doris", "doris", "CAST(doc AS VARIANT)"),
        ("PostgreSQL", "postgres", "CAST(doc AS JSON)"),
        ("Redshift", "redshift", "JSON_PARSE(doc)"),
    ],
)
def test_loads_the_whole_document_then_probes_and_queries(
    tmp_path: Path, platform: str, dialect: str, parse: str
) -> None:
    path = tmp_path / "events.ndjson"
    record = _stage(path)
    connection = _Connection([[(1, 1, 1, 1)], [("clicked", 1)], [("clicked", 1)], [(1, 1)]])
    report = run_document_suite(SimpleNamespace(platform_name=platform), connection, path, enabled=True)
    assert report.row_count == 1
    export = json.loads(json.dumps(asdict(report)))
    assert export["capability"]["storage_type"] == document_capability(platform).storage_type
    assert set(export["query_seconds"]) == {"SS01", "SS02", "SS03"}
    assert export["load_seconds"] >= 0
    assert report.rows == {"SS01": (("clicked", 1),), "SS02": (("clicked", 1),), "SS03": ((1, 1),)}
    insert = connection.statements[1]
    assert parse in insert
    assert _staged_document(insert, dialect) == record


def test_collision_does_not_modify_existing_table(tmp_path: Path) -> None:
    path = tmp_path / "events.ndjson"
    _stage(path)
    connection = _Connection([], collision=True)
    with pytest.raises(RuntimeError, match="table already exists"):
        run_document_suite(SimpleNamespace(platform_name="Snowflake"), connection, path, enabled=True)
    assert len(connection.statements) == 1 and connection.statements[0].startswith("CREATE TABLE")


def test_probe_rejects_a_load_that_cannot_extract_native_values(tmp_path: Path) -> None:
    path = tmp_path / "events.ndjson"
    _stage(path)
    connection = _Connection([[(1, 0, 0, 0)]])
    with pytest.raises(RuntimeError, match="probe did not recover"):
        run_document_suite(SimpleNamespace(platform_name="Snowflake"), connection, path, enabled=True)


@pytest.mark.parametrize(
    ("platform", "table_format", "dialect", "parse"),
    [
        ("Spark", "iceberg", "spark", "PARSE_JSON(doc)"),
        ("BigQuery", None, "bigquery", "PARSE_JSON(doc)"),
        ("ClickHouse Cloud", None, "clickhouse", "CAST(doc AS JSON)"),
    ],
)
def test_runs_via_adapter_native_connection_interfaces(
    tmp_path: Path, platform: str, table_format: str | None, dialect: str, parse: str
) -> None:
    path = tmp_path / "events.ndjson"
    record = _stage(path)
    statements: list[str] = []
    results = iter([[(1, 1, 1, 1)], [("clicked", 1)], [("clicked", 1)], [(1, 1)]])

    def execute(sql: str) -> list[tuple]:
        statements.append(sql)
        return next(results) if sql.startswith("SELECT") else []

    def query(sql: str) -> SimpleNamespace:
        return SimpleNamespace(result=lambda: execute(sql))

    def spark_sql(sql: str) -> SimpleNamespace:
        result = execute(sql)
        return SimpleNamespace(collect=lambda: result)

    adapter = SimpleNamespace(
        platform_name=platform, table_format=table_format, project_id="project-123", dataset_id="test_dataset"
    )
    connection = SimpleNamespace(query=query, sql=spark_sql, version="4.0.0", execute=execute)
    report = run_document_suite(adapter, connection, path, enabled=True, table_format=table_format)
    assert report.rows["SS03"] == ((1, 1),)
    assert parse in statements[1]
    assert _staged_document(statements[1], dialect) == record
    if platform == "BigQuery":
        assert "project-123" in statements[0] and "test_dataset" in statements[0]

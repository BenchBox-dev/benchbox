from __future__ import annotations

import json
import sqlite3

import duckdb
import pytest

from benchbox.core.read_primitives.benchmark import ReadPrimitivesBenchmark
from benchbox.platforms.paired_layout import observe_layout
from benchbox.platforms.paired_sql import run_paired_diagnostics

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_CHALLENGE = "optimizer_simplify_redundant_lower"
_REFERENCE = "optimizer_simplify_ref_quantity"
_DUCK_ROWS = "SELECT i % 50, (i % 10) / 100.0, (i % 8) / 100.0 FROM range(500) t(i)"


def _duck(columns: str = "l_quantity DOUBLE, l_discount DOUBLE, l_tax DOUBLE", rows: bool = True):
    connection = duckdb.connect(":memory:", config={"threads": 1})
    connection.execute(f"CREATE TABLE lineitem ({columns})")
    if rows:
        connection.execute(f"INSERT INTO lineitem {_DUCK_ROWS}")
    return connection


def _sqlite(ddl: str = "CREATE TABLE lineitem (l_quantity REAL, l_discount REAL, l_tax REAL)", rows: bool = True):
    connection = sqlite3.connect(":memory:")
    connection.execute(ddl)
    connection.executemany(
        "INSERT INTO lineitem (l_quantity, l_discount, l_tax) VALUES (?, ?, ?)",
        [(i % 50, (i % 10) / 100.0, (i % 8) / 100.0) for i in range(500 if rows else 0)],
    )
    return connection


def _nullable(layout):
    return {name: value["nullable"] for name, value in layout["columns"].items()}


def test_unsupported_engine_is_recorded_without_credit():
    layout = observe_layout("clickhouse", object())
    assert layout["status"] == "unsupported"
    assert layout["credit"] == "none"
    assert "storage" not in layout


def test_catalog_failure_reports_type_only():
    class Broken:
        def execute(self, *_):
            raise RuntimeError("secret://token")

    layout = observe_layout("duckdb", Broken())
    assert layout["status"] == "unavailable"
    assert layout["error_type"] == "RuntimeError"
    assert "secret" not in json.dumps(layout)


def test_absent_table():
    assert observe_layout("duckdb", duckdb.connect(":memory:"))["status"] == "absent"
    assert observe_layout("sqlite", sqlite3.connect(":memory:"))["status"] == "absent"


def test_duckdb_nullable_versus_not_null_and_keys():
    nullable = observe_layout("duckdb", _duck())
    assert nullable["storage"] == "native_table"
    assert _nullable(nullable) == {"l_quantity": True, "l_discount": True, "l_tax": True}
    assert nullable["logical_elimination_hints"] == []
    strict = observe_layout(
        "duckdb",
        _duck("l_quantity DOUBLE NOT NULL, l_discount DOUBLE NOT NULL, l_tax DOUBLE NOT NULL"),
    )
    assert set(_nullable(strict).values()) == {False}
    assert strict["logical_elimination_hints"] == ["not_null_declared"]
    keyed = observe_layout(
        "duckdb", _duck("l_quantity DOUBLE PRIMARY KEY, l_discount DOUBLE, l_tax DOUBLE CHECK (l_tax >= 0)", rows=False)
    )
    assert keyed["constraints"]["primary_key"] == 1
    assert keyed["constraints"]["check"] == 1
    assert {"key_constraint_declared", "check_constraint_declared"} <= set(keyed["logical_elimination_hints"])


def test_duckdb_index_is_scan_hint_not_logical_hint():
    connection = _duck()
    before = observe_layout("duckdb", connection)
    connection.execute("CREATE INDEX idx_q ON lineitem (l_quantity)")
    after = observe_layout("duckdb", connection)
    assert before["indexes"] == {"count": 0, "probe_columns": []}
    assert after["indexes"] == {"count": 1, "probe_columns": ["l_quantity"]}
    assert "index_on_probe_column" in after["scan_pruning_hints"]
    assert after["logical_elimination_hints"] == []
    assert after["credit"] == "none"


def test_duckdb_native_versus_external_parquet_without_path_leak(tmp_path, paired_benchmark):
    from benchbox.platforms.duckdb import DuckDBAdapter

    source = _duck()
    path = tmp_path / "private_dir" / "lineitem.parquet"
    path.parent.mkdir()
    source.execute(f"COPY lineitem TO '{path}' (FORMAT PARQUET)")
    external = duckdb.connect(":memory:", config={"threads": 1})
    external.execute(f"CREATE VIEW lineitem AS SELECT * FROM read_parquet('{path}')")
    adapter = DuckDBAdapter(capture_plans=True, analyze_plans=True)
    native_report = _paired(adapter, paired_benchmark, source, "duckdb")
    external_report = _paired(adapter, paired_benchmark, external, "duckdb")
    for report in (native_report, external_report):
        case = report["cases"][0]
        assert case["correctness"] == "match"
        assert case["warm_values"] == [240, 240]
        for side in ("reference", "challenge"):
            work = case[side]["plan"]["work"]["rows_scanned"]
            assert 240 <= work <= 500
    assert external_report["cases"][0]["challenge"]["plan"]["scans"][0]["row_groups_scanned"] is not None
    layout = external_report["settings"]["layout"]
    assert layout["storage"] == "external_parquet"
    assert set(_nullable(layout).values()) == {None}
    assert "parquet_row_group_statistics" in layout["scan_pruning_hints"]
    assert layout["logical_elimination_hints"] == []
    rendered = json.dumps(layout)
    assert "private_dir" not in rendered and "read_parquet" not in rendered
    plain = _duck()
    plain.execute("CREATE VIEW v AS SELECT * FROM lineitem")
    assert observe_layout("duckdb", plain)["storage"] == "native_table"
    wrapped = duckdb.connect(":memory:")
    wrapped.execute("CREATE TABLE base (l_quantity DOUBLE)")
    wrapped.execute("CREATE VIEW lineitem AS SELECT * FROM base")
    assert observe_layout("duckdb", wrapped)["storage"] == "view"


def test_sqlite_nullability_constraints_and_indexes():
    nullable = observe_layout("sqlite", _sqlite())
    assert nullable["storage"] == "native_table"
    assert set(_nullable(nullable).values()) == {True}
    assert nullable["constraints"] == {"primary_key": 0, "unique": 0, "foreign_key": 0, "check": None}
    assert nullable["indexes"] == {"count": 0, "probe_columns": []}
    strict = observe_layout(
        "sqlite",
        _sqlite(
            "CREATE TABLE lineitem (l_quantity REAL NOT NULL PRIMARY KEY, l_discount REAL NOT NULL UNIQUE, "
            "l_tax REAL NOT NULL CHECK (l_tax >= 0))",
            rows=False,
        ),
    )
    assert set(_nullable(strict).values()) == {False}
    assert strict["constraints"]["primary_key"] == 1
    assert strict["constraints"]["unique"] == 1
    assert strict["constraints"]["check"] is None
    assert "check_constraint_declared" not in strict["logical_elimination_hints"]
    connection = _sqlite()
    connection.execute("CREATE INDEX idx_q ON lineitem (l_quantity)")
    indexed = observe_layout("sqlite", connection)
    assert indexed["indexes"] == {"count": 1, "probe_columns": ["l_quantity"]}
    assert indexed["scan_pruning_hints"] == ["index_on_probe_column"]


def test_sqlite_view_is_not_native():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE base (l_quantity REAL NOT NULL)")
    connection.execute("CREATE VIEW lineitem AS SELECT * FROM base")
    layout = observe_layout("sqlite", connection)
    assert layout["storage"] == "view"
    assert set(_nullable(layout).values()) == {None}
    assert layout["logical_elimination_hints"] == []


@pytest.fixture(scope="module")
def paired_benchmark(tmp_path_factory):
    return ReadPrimitivesBenchmark(
        scale_factor=0.01, output_dir=tmp_path_factory.mktemp("layout"), paired=True, quiet=True
    )


def _paired(adapter, benchmark, connection, dialect):
    config = {"iterations": 1, "query_subset": [_CHALLENGE], "benchmark_name": "read_primitives"}
    queries = {
        query_id: benchmark.translate_query_text(benchmark.get_query(query_id), dialect)
        for query_id in (_REFERENCE, _CHALLENGE)
    }
    return run_paired_diagnostics(adapter, benchmark, connection, queries, config)


def test_paired_results_and_plan_evidence_stay_separate_from_layout(paired_benchmark):
    from benchbox.platforms.duckdb import DuckDBAdapter

    reports = {}
    for name, connection in {
        "nullable": _duck(),
        "not_null": _duck("l_quantity DOUBLE NOT NULL, l_discount DOUBLE NOT NULL, l_tax DOUBLE NOT NULL"),
    }.items():
        report = _paired(DuckDBAdapter(capture_plans=True, analyze_plans=True), paired_benchmark, connection, "duckdb")
        layout = report["settings"]["layout"]
        case = report["cases"][0]
        assert case["correctness"] == "match"
        plan = case["challenge"]["plan"]
        assert plan["static_elimination"] == "retained"
        assert 240 <= plan["work"]["rows_scanned"] <= 500
        assert not set(plan) & {"scan_pruning_hints", "logical_elimination_hints", "credit", "columns"}
        assert layout["credit"] == "none"
        reports[name] = (layout, case)
    assert reports["nullable"][1]["warm_values"] == reports["not_null"][1]["warm_values"]
    assert reports["nullable"][0]["logical_elimination_hints"] != reports["not_null"][0]["logical_elimination_hints"]


def test_paired_sqlite_on_indexed_layout_has_no_plan_credit(paired_benchmark):
    from benchbox.platforms.sqlite import SQLiteAdapter

    connection = _sqlite()
    connection.execute("CREATE INDEX idx_q ON lineitem (l_quantity)")
    layout = observe_layout("sqlite", connection)
    case = _paired(SQLiteAdapter(capture_plans=True), paired_benchmark, connection, "sqlite")["cases"][0]
    assert case["correctness"] == "match"
    assert layout["scan_pruning_hints"] == ["index_on_probe_column"]
    assert case["challenge"]["plan"]["static_elimination"] == "unknown"
    assert case["challenge"]["plan"]["runtime_avoidance"] == "unknown"

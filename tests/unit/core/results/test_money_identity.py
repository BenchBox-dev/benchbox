from __future__ import annotations

import json
import re
import sqlite3
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from packaging.version import Version

import benchbox
from benchbox.cli.commands.compare import compare
from benchbox.core.results.comparison_modes import results_money_arithmetic
from benchbox.core.results.database import RankingConfig, ResultDatabase
from benchbox.core.results.execution_variant import money_float_exceptions, money_state, published_variant_id
from benchbox.core.results.exporter import ResultExporter
from benchbox.core.results.loader import load_result_file
from benchbox.core.results.models import BenchmarkResults, QueryExecution
from benchbox.core.results.schema import build_result_payload

pytestmark = [pytest.mark.unit, pytest.mark.medium]
REPO_ROOT = Path(__file__).resolve().parents[4]


def _result(platform: str, *, mode: str = "sql", benchmark: str = "tpch", run_id: str = "r", **run_config: Any):
    return BenchmarkResults(
        benchmark_name=benchmark,
        platform=platform,
        scale_factor=0.01,
        execution_id=run_id,
        timestamp=datetime(2026, 12, 27, 12, 0, 0),
        duration_seconds=1.0,
        total_queries=2,
        successful_queries=2,
        failed_queries=0,
        execution_metadata={"mode": mode, "benchmark_id": benchmark, "run_config": dict(run_config)},
        query_results=[
            QueryExecution(query_id="Q1", status="SUCCESS", execution_time_ms=10.0),
            QueryExecution(query_id="Q2", status="SUCCESS", execution_time_ms=20.0),
        ],
    )


def _write(
    path: Path,
    platform: str,
    *,
    mode: str = "sql",
    benchmark: str = "tpch",
    version: str | None = "0.6.0",
    **config: Any,
) -> Path:
    payload = build_result_payload(_result(platform, mode=mode, benchmark=benchmark, run_id=path.stem))
    payload.setdefault("config", {}).update({"mode": mode, **config})
    payload["export"] = {"benchbox_version": version}
    path.write_text(json.dumps(payload, default=str), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("timestamp", "state"),
    [
        ("2026-08-26T11:13:03", "float"),
        ("2026-11-03T23:59:59", "float"),
        ("2026-11-04T00:00:00", "exact"),
        (None, "float"),
        ("not a date", "float"),
    ],
)
@pytest.mark.parametrize("version", [None, "not a version"])
def test_a_datafusion_result_without_a_usable_version_is_labelled_by_its_run_date(
    tmp_path: Path, version: str | None, timestamp: str | None, state: str
) -> None:
    bundle = json.loads(_write(tmp_path / "b.json", "DataFusion", version=version).read_text(encoding="utf-8"))
    bundle["run"]["timestamp"] = timestamp

    assert money_state(bundle) == state


@pytest.mark.parametrize(
    ("platform", "mode", "workload", "version", "variant"),
    [
        ("Polars", "dataframe", "tpch", "0.6.0", "polars-df=float"),
        ("DataFusion", "dataframe", "tpcds", None, "datafusion-df=float"),
        ("PySpark", "dataframe", "amplab", "0.6.0rc1", "pyspark-df=float"),
        ("LakeSail", "dataframe", "tpch", "0.5.1", "lakesail-df=float"),
        ("Pandas", "dataframe", "h2odb", "0.4.0", "pandas-df=float"),
        ("Dask", "dataframe", "tpch", "0.6.0", "dask-df=float"),
        ("cuDF", "dataframe", "tpch", "0.6.0", "cudf-df=float"),
        ("QuestDB", "sql", "tpch", "0.6.0", "questdb=float"),
        ("SQLite", "sql", "tpcds", "0.6.0", "sqlite=float"),
        ("DuckDB", "sql", "nyctaxi", "0.6.0", "duckdb=float"),
        ("DuckDB", "sql", "tpch", "0.6.0", "duckdb"),
        ("Polars", "dataframe", "clickbench", "0.6.0", "polars-df"),
        ("Polars", "dataframe", "ssb", "0.6.0", "polars-df"),
        ("Polars", "dataframe", "tpch", "0.6.1", "polars-df=unknown"),
        ("DuckDB", "sql", "nyctaxi", "0.7.0", "duckdb=unknown"),
        ("DuckDB", "sql", "clickbench", "0.7.0", "duckdb"),
        ("SQLite", "sql", "tpch", "0.6.1.dev0", "sqlite=float"),
        ("SQLite", "sql", "tpch", "0.6.1rc1", "sqlite=float"),
        ("SQLite", "sql", "tpch", "0.6.1", "sqlite=unknown"),
        ("DataFusion", "sql", "tpch", "0.4.2", "datafusion=float"),
        ("DataFusion", "sql", "tpch", "0.5.0.dev0", "datafusion=float"),
        ("DataFusion", "sql", "tpch", "0.5.0rc1", "datafusion"),
        ("DataFusion", "sql", "tpch", "0.6.0", "datafusion"),
        ("DataFusion", "sql", "ssb", "0.4.2", "datafusion"),
        ("DuckDB", "sql", "tpch", "0.4.2", "duckdb"),
        ("Snowflake", "sql", "write_primitives", "0.4.1", "snowflake=unknown"),
        ("BigQuery", "sql", "transaction_primitives", "0.6.0", "bigquery=unknown"),
        ("SQLite", "sql", "write_primitives", "0.6.0", "sqlite=float"),
        ("DuckDB", "sql", "datavault", "0.6.0", "duckdb=float"),
        ("Snowflake", "sql", "datavault", None, "snowflake=float"),
        ("DuckDB", "sql", "datavault", "0.6.1", "duckdb=unknown"),
    ],
)
def test_a_result_without_a_record_is_labelled_from_platform_version_and_benchmark(
    tmp_path: Path, platform: str, mode: str, workload: str, version: str | None, variant: str
) -> None:
    bundle = json.loads(
        _write(tmp_path / "b.json", platform, mode=mode, benchmark=workload, version=version).read_text(
            encoding="utf-8"
        )
    )
    base = variant.removesuffix("=float").removesuffix("=unknown")
    if base in {"datafusion-df", "lakesail-df"}:
        base = base.removesuffix("-df")

    assert published_variant_id(bundle, base) == variant


@pytest.mark.parametrize(
    ("platform", "workload", "version", "table_mode", "external_format", "state"),
    [
        ("DuckDB", "tpch", "0.6.0", "external", "csv", "float"),
        ("DuckDB", "tpcds", "0.5.1", "external", "tbl", "float"),
        ("MotherDuck", "tpch", "0.6.0", "external", "tbl", "float"),
        ("Hardcharger", "tpch", "0.6.0", "external", "csv", "float"),
        ("DuckDB", "tpch", "0.6.0", "external", "parquet", "exact"),
        ("DuckDB", "tpch", "0.6.0", "native", "csv", "exact"),
        ("DuckDB", "tpch", "0.6.1", "external", "csv", "unknown"),
    ],
)
def test_old_external_text_results_are_labelled_float(
    tmp_path: Path,
    platform: str,
    workload: str,
    version: str,
    table_mode: str,
    external_format: str | None,
    state: str,
) -> None:
    path = _write(
        tmp_path / "b.json",
        platform,
        benchmark=workload,
        version=version,
        table_mode=table_mode,
        external_format=external_format,
    )

    assert money_state(json.loads(path.read_text(encoding="utf-8"))) == state


@pytest.mark.parametrize(("money_type", "variant"), [("float", "duckdb=float"), ("decimal", "duckdb")])
def test_the_recorded_money_type_wins_over_the_derived_label(tmp_path: Path, money_type: str, variant: str) -> None:
    bundle = json.loads(
        _write(tmp_path / "b.json", "DuckDB", benchmark="nyctaxi", money_type=money_type).read_text(encoding="utf-8")
    )

    assert published_variant_id(bundle, "duckdb") == variant


def test_table_format_fields_and_the_float_label_survive_load_and_export(tmp_path: Path) -> None:
    source = _write(
        tmp_path / "source.json",
        "Polars",
        mode="dataframe",
        table_format="parquet",
        table_format_compression="snappy",
        table_format_partition_cols=["l_shipdate"],
    )

    exported = ResultExporter(output_dir=tmp_path / "out", anonymize=False).export_result(
        load_result_file(source)[0], formats=["json"]
    )["json"]
    config = json.loads(Path(exported).read_text(encoding="utf-8"))["config"]

    assert config["table_format"] == "parquet"
    assert config["table_format_compression"] == "snappy"
    assert config["table_format_partition_cols"] == ["l_shipdate"]
    assert config["money_type"] == "float"


def test_an_iceberg_folder_is_not_recorded_as_parquet(tmp_path: Path) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.loaded_data import loaded_storage, queried_file_layout

    table = tmp_path / "lineitem"
    (table / "data").mkdir(parents=True)
    (table / "metadata").mkdir()
    (table / "metadata" / "v1.metadata.json").write_text("{}", encoding="utf-8")
    pq.write_table(pa.table({"x": [1]}), table / "data" / "a.parquet", compression="zstd")

    assert loaded_storage({"lineitem": table}) == {"table_format": "iceberg", "table_format_compression": "zstd"}
    assert queried_file_layout({"lineitem": table})["lineitem"]["format"] == "iceberg"


@pytest.mark.parametrize(
    ("names", "data_format", "codec"),
    [
        (("lineitem.tbl.1", "lineitem.tbl.2"), "tbl", "none"),
        (("part-0.csv.zst", "part-1.csv.zst"), "csv", "zstd"),
    ],
)
def test_a_folder_of_delimited_files_is_described(
    tmp_path: Path, names: tuple[str, ...], data_format: str, codec: str
) -> None:
    from benchbox.core.loaded_data import loaded_storage, queried_file_layout

    table = tmp_path / "lineitem"
    table.mkdir()
    for name in (*names, "_SUCCESS", ".part-0.csv.crc"):
        (table / name).write_bytes(b"1|\n")

    assert loaded_storage({"lineitem": table}) == {"table_format": data_format, "table_format_compression": codec}
    layout = queried_file_layout({"lineitem": table})["lineitem"]
    assert (layout["format"], layout["codec"]) == (data_format, codec)


@pytest.mark.parametrize(
    ("codecs", "recorded", "reads"),
    [(("zstd", "zstd", "zstd"), "zstd", 3), (("zstd", "snappy", "zstd"), "mixed", 2)],
)
def test_loaded_storage_reads_one_footer_per_table_until_codecs_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codecs: tuple[str, ...], recorded: str, reads: int
) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core import loaded_data

    tables = {}
    for name, codec in zip(("lineitem", "orders", "part"), codecs):
        tables[name] = tmp_path / name
        tables[name].mkdir()
        for index in range(3):
            pq.write_table(pa.table({"x": [1]}), tables[name] / f"{index}.parquet", compression=codec)
    opened: list[Path] = []
    read_codec = loaded_data._file_codec
    monkeypatch.setattr(
        loaded_data, "_file_codec", lambda path, data_format: opened.append(path) or read_codec(path, data_format)
    )

    assert loaded_data.loaded_storage(tables) == {"table_format": "parquet", "table_format_compression": recorded}
    assert len(opened) == reads


def test_every_nyc_taxi_trip_table_has_money_columns(tmp_path: Path) -> None:
    from benchbox.core.loaded_data import money_columns
    from benchbox.core.nyctaxi.benchmark import NYCTaxiBenchmark
    from benchbox.core.nyctaxi.schema import TaxiType

    benchmark = NYCTaxiBenchmark(scale_factor=1, output_dir=tmp_path, taxi_types=list(TaxiType))

    found = money_columns(benchmark, "nyctaxi")

    assert {"trips", "green_trips", "hvfhv_trips"} <= set(found)


class _Psycopg2Connection:
    autocommit = False

    def __init__(self, status: int) -> None:
        self.status = status
        self.rollbacks = 0

    def get_transaction_status(self) -> int:
        return self.status

    def rollback(self) -> None:
        self.rollbacks += 1
        self.status = 0


@pytest.mark.parametrize(("status", "found", "rollbacks"), [(0, "decimal", 1), (2, "unknown", 0)])
def test_an_idle_connection_without_autocommit_is_read_and_left_idle(status: int, found: str, rollbacks: int) -> None:
    from benchbox.core.loaded_data import sql_money_type

    connection = _Psycopg2Connection(status)

    def column_types(connection: _Psycopg2Connection, table: str) -> list[tuple[str, str]]:
        connection.status = 2
        return [("price", "numeric(15,2)")]

    assert sql_money_type(_Money(), "tpch", connection, ("sales",), column_types) == found
    assert (connection.rollbacks, connection.status) == (rollbacks, status)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="sqlite3 autocommit needs Python 3.12")
@pytest.mark.parametrize(("statement", "found"), [("COMMIT", "float"), ("DELETE FROM sales", "unknown")])
def test_sqlite_without_autocommit_is_read_only_outside_a_transaction(statement: str, found: str) -> None:
    from benchbox.core.loaded_data import sql_money_type

    options: dict[str, Any] = {"autocommit": False}
    connection = sqlite3.connect(":memory:", **options)
    connection.execute("CREATE TABLE sales (price DECIMAL(15,2))")
    connection.execute("INSERT INTO sales VALUES (1.5)")
    connection.commit()
    connection.execute(statement)
    before = connection.in_transaction

    def column_types(connection: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
        return [(row[1], "double") for row in connection.execute(f"PRAGMA table_info({table})")]

    assert sql_money_type(_Money(), "tpch", connection, ("sales",), column_types) == found
    assert connection.in_transaction is before
    assert connection.execute("SELECT count(*) FROM sales").fetchone() == (int(statement == "COMMIT"),)
    connection.close()


def test_compare_refuses_float_against_exact_and_says_why(tmp_path: Path) -> None:
    old = _write(tmp_path / "old.json", "Polars", mode="dataframe")
    new = _write(tmp_path / "new.json", "Polars", mode="dataframe", version="0.6.1", money_type="decimal")

    result = CliRunner().invoke(compare, [str(old), str(new), "--allow-heterogeneous-comparison"])

    output = " ".join(result.output.split())
    assert result.exit_code != 0
    assert "money arithmetic differs (float vs exact)" in output
    assert "floating-point" in output


@pytest.mark.parametrize(
    "current",
    [
        {"table_format": "parquet", "table_format_compression": "zstd"},
        {"table_format": "delta", "table_format_compression": "snappy"},
    ],
    ids=["codec", "format"],
)
def test_compare_warns_once_when_storage_differs(tmp_path: Path, current: dict[str, str]) -> None:
    left = _write(tmp_path / "a.json", "DuckDB", table_format="parquet", table_format_compression="snappy")
    right = _write(tmp_path / "b.json", "DuckDB", **current)

    result = CliRunner().invoke(compare, [str(left), str(right)])

    assert result.exit_code == 0, result.output
    assert " ".join(result.output.split()).count("Results used different storage") == 1


def test_compare_does_not_warn_for_the_same_storage(tmp_path: Path) -> None:
    fields = {"table_format": "parquet", "table_format_compression": "snappy"}
    left = _write(tmp_path / "a.json", "DuckDB", **fields)
    right = _write(tmp_path / "b.json", "DuckDB", **fields)

    result = CliRunner().invoke(compare, [str(left), str(right)])

    assert result.exit_code == 0, result.output
    assert "different storage" not in result.output


def _rankable(platform: str, run_id: str, money_type: str, score: float) -> BenchmarkResults:
    result = _result(platform, run_id=run_id, money_type=money_type)
    result.geometric_mean_execution_time = score / 1000
    result.validation_status = "PASSED"
    result.timestamp = datetime.now()
    return result


def test_the_results_database_ranks_float_and_exact_separately(tmp_path: Path) -> None:
    database = ResultDatabase(tmp_path / "results.db")
    database.store_result(_rankable("DuckDB", "exact", "decimal", 20.0))
    database.store_result(_rankable("SQLite", "float", "float", 10.0))

    rankings = database.calculate_rankings("tpch", 0.01, include_unofficial=True)

    assert {(row.platform, row.rank) for row in rankings} == {("DuckDB", 1), ("SQLite", 1)}
    assert [("money=float" in row.variant) for row in rankings if row.platform == "SQLite"][0]


def test_a_row_stored_before_the_record_existed_is_ranked_as_float(tmp_path: Path) -> None:
    path = tmp_path / "results.db"
    database = ResultDatabase(path)
    database.store_result(_rankable("DuckDB", "exact", "decimal", 20.0))
    database.store_result(_rankable("SQLite", "old", "float", 10.0))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE results SET metadata_json = json_remove(metadata_json, '$.execution_variant.money_arithmetic') "
            "WHERE execution_id = 'old'"
        )

    rankings = database.calculate_rankings("tpch", 0.01, include_unofficial=True)

    assert sorted(row.rank for row in rankings) == [1, 1]


@pytest.mark.parametrize(("ran_at", "ranks"), [(datetime(2026, 9, 1), [1, 1]), (datetime(2026, 12, 1), [1, 2])])
def test_a_stored_datafusion_row_without_a_record_is_ranked_by_its_run_date(
    tmp_path: Path, ran_at: datetime, ranks: list[int]
) -> None:
    path = tmp_path / "results.db"
    database = ResultDatabase(path)
    for platform, score in (("DuckDB", 20.0), ("DataFusion", 10.0)):
        result = _rankable(platform, platform, "decimal", score)
        result.timestamp = ran_at
        database.store_result(result)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE results SET metadata_json = json_remove(metadata_json, '$.execution_variant.money_arithmetic') "
            "WHERE execution_id = 'DataFusion'"
        )

    rankings = database.calculate_rankings(
        "tpch", 0.01, config=RankingConfig(lookback_days=36500), include_unofficial=True
    )

    assert sorted(row.rank for row in rankings) == ranks


def test_money_benchmarks_match_the_registered_schemas(tmp_path: Path) -> None:
    from benchbox.core.benchmark_registry import get_benchmark_class, list_benchmark_ids
    from benchbox.core.dataframe.schema_utils import get_benchmark_schema_columns
    from benchbox.core.results.execution_variant import FLOAT_ERA_MONEY_BENCHMARKS

    declared = {
        name
        for name in list_benchmark_ids()
        if any(
            re.match(r"DECIMAL|NUMERIC", column["type"], re.I)
            for columns in get_benchmark_schema_columns(
                get_benchmark_class(name)(scale_factor=1, output_dir=tmp_path)
            ).values()
            for column in columns
        )
    }

    assert declared | {"nyctaxi"} == FLOAT_ERA_MONEY_BENCHMARKS


class _Money:
    def get_schema(self):
        return {
            "sales": {"columns": [{"name": "price", "type": "DECIMAL(15,2)"}]},
            "refunds": {"columns": [{"name": "amount", "type": "DECIMAL(15,2)"}]},
        }


def _loaded(path: Path, sales: str, refunds: str):
    import duckdb

    connection = duckdb.connect(str(path))
    connection.execute(f"CREATE TABLE sales (price {sales})")
    connection.execute(f"CREATE TABLE refunds (amount {refunds})")
    return connection


@pytest.mark.parametrize(
    ("sales", "refunds", "rows", "expected"),
    [
        ("DECIMAL(15,2)", "DECIMAL(15,2)", False, "decimal"),
        ("DECIMAL(15,2)", "DOUBLE", False, "float"),
        ("DOUBLE", "DECIMAL(15,2)", True, "float"),
        ("DECIMAL(15,2)", "VARCHAR", True, "unknown"),
    ],
)
def test_every_money_column_of_every_loaded_table_counts(
    tmp_path: Path, sales: str, refunds: str, rows: bool, expected: str
) -> None:
    from benchbox.core.loaded_data import sql_money_type
    from benchbox.platforms.duckdb import DuckDBAdapter

    connection = _loaded(tmp_path / "money.duckdb", sales, refunds)
    if rows:
        connection.execute("INSERT INTO sales VALUES (1.5)")

    found = sql_money_type(
        _Money(), "tpch", connection, {"sales": 1, "refunds": 0}, DuckDBAdapter().loaded_column_types
    )

    assert found == expected


def test_a_money_table_that_cannot_be_read_is_unknown_and_keeps_the_transaction(tmp_path: Path) -> None:
    from benchbox.core.loaded_data import sql_money_type
    from benchbox.platforms.duckdb import DuckDBAdapter

    connection = _loaded(tmp_path / "money.duckdb", "DECIMAL(15,2)", "DECIMAL(15,2)")
    connection.execute("BEGIN; DROP TABLE refunds; INSERT INTO sales VALUES (1.5)")

    found = sql_money_type(
        _Money(), "tpch", connection, {"sales": 1, "refunds": 0}, DuckDBAdapter().loaded_column_types
    )
    connection.execute("COMMIT")

    assert found == "unknown"
    assert connection.execute("SELECT count(*) FROM sales").fetchone() == (1,)


class _OpenTransaction:
    autocommit = False

    def __init__(self, connection):
        self.connection = connection

    def table(self, name):
        self.connection.execute("SELECT * FROM missing_catalog")


def test_a_connection_that_cannot_isolate_the_read_is_not_queried(tmp_path: Path) -> None:
    from benchbox.core.loaded_data import sql_money_type
    from benchbox.platforms.duckdb import DuckDBAdapter

    connection = _loaded(tmp_path / "money.duckdb", "DECIMAL(15,2)", "DECIMAL(15,2)")
    connection.execute("BEGIN")
    connection.execute("INSERT INTO sales VALUES (1.5)")

    found = sql_money_type(
        _Money(), "tpch", _OpenTransaction(connection), {"sales": 1}, DuckDBAdapter().loaded_column_types
    )
    connection.execute("COMMIT")

    assert found == "unknown"
    assert connection.execute("SELECT count(*) FROM sales").fetchone() == (1,)


def test_sqlite_reports_declared_money_as_float(tmp_path: Path) -> None:
    from benchbox.core.loaded_data import sql_money_type
    from benchbox.platforms.sqlite import SQLiteAdapter

    connection = sqlite3.connect(tmp_path / "money.sqlite")
    connection.execute("CREATE TABLE sales (price DECIMAL(15,2))")
    connection.execute("CREATE TABLE refunds (amount DECIMAL(15,2))")
    adapter = SQLiteAdapter(database_path=str(tmp_path / "money.sqlite"))

    found = sql_money_type(
        _Money(),
        "tpch",
        connection,
        {"sales": 1, "refunds": 1},
        adapter.loaded_column_types,
        adapter.declared_decimal_money_type,
    )

    assert found == "float"


def test_a_new_result_without_evidence_is_never_ranked_with_exact_ones(tmp_path: Path) -> None:
    database = ResultDatabase(tmp_path / "results.db")
    database.store_result(_rankable("DuckDB", "exact", "decimal", 20.0))
    unrecorded = _rankable("SQLite", "unrecorded", "decimal", 10.0)
    unrecorded.execution_metadata["run_config"] = {}
    database.store_result(unrecorded)

    rankings = database.calculate_rankings("tpch", 0.01, include_unofficial=True)

    assert {(row.platform, row.rank) for row in rankings} == {("DuckDB", 1), ("SQLite", 1)}
    assert "money=unknown" in next(row.variant for row in rankings if row.platform == "SQLite")


def test_a_loaded_result_from_before_the_record_stays_exact(tmp_path: Path) -> None:
    from benchbox.core.results.execution_variant import money_arithmetic

    old = _write(tmp_path / "old.json", "DuckDB")
    original = old.read_bytes()
    result, _ = load_result_file(old)

    exported = ResultExporter(output_dir=tmp_path / "export").export_result(result)
    assert old.read_bytes() == original
    assert results_money_arithmetic(result) == "exact"
    assert money_arithmetic(json.loads(Path(exported["json"]).read_bytes())) == "exact"


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("CREATE SCHEMA other; CREATE TABLE other.sales(price DOUBLE); SET schema = 'other'", "float"),
        ("CREATE SCHEMA other; CREATE TABLE other.sales(other_column INT); SET schema = 'other'", "unknown"),
        ("CREATE TEMP TABLE sales (price DOUBLE)", "float"),
        ("BEGIN; ALTER TABLE sales ALTER price TYPE DOUBLE", "float"),
    ],
)
def test_duckdb_money_types_follow_the_session_relation(tmp_path: Path, setup: str, expected: str) -> None:
    from benchbox.core.loaded_data import sql_money_type
    from benchbox.platforms.duckdb import DuckDBAdapter

    with _loaded(tmp_path / "money.duckdb", "DECIMAL(15,2)", "DECIMAL(15,2)") as connection:
        connection.execute(setup)

        assert sql_money_type(_Money(), "tpch", connection, ("sales",), DuckDBAdapter().loaded_column_types) == expected
        if setup.startswith("BEGIN"):
            connection.execute("ROLLBACK")
            assert str(connection.table("sales").types[0]).startswith("DECIMAL")


def test_reimport_repairs_old_money_identity_once(tmp_path: Path) -> None:
    from tests.fixtures.result_dict_fixtures import make_v2_result_dict

    bundles = tmp_path / "bundles"
    bundles.mkdir()
    path = bundles / "result.json"
    bundle = make_v2_result_dict(
        benchmark_id="tpch",
        benchmark_name="TPC-H",
        platform="DuckDB",
        execution_id="timed",
        queries=[{"id": "1", "ms": 50.0, "rows": 4}],
    )
    bundle["export"] = {"benchbox_version": "0.6.1"}
    path.write_text(json.dumps(bundle), encoding="utf-8")
    original = path.read_bytes()
    db_path = tmp_path / "results.db"
    database = ResultDatabase(db_path)
    assert database.import_results_from_directory(bundles, include_unofficial=True)[0] == 1
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE results SET metadata_json = json_set(metadata_json, '$.execution_variant.money_arithmetic', 'exact')"
        )

    assert database.import_results_from_directory(bundles, include_unofficial=True)[0] == 1
    with sqlite3.connect(db_path) as connection:
        assert connection.execute(
            "SELECT json_extract(metadata_json, '$.execution_variant.money_arithmetic') FROM results"
        ).fetchone() == ("unknown",)
    assert database.import_results_from_directory(bundles, include_unofficial=True)[0] == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("platform", "workload", "money_type", "expected"),
    [
        ("ClickHouse", "tpch", "decimal", "Q11, Q14"),
        ("ClickHouse", "tpcds", "decimal", "Q4, Q23, Q66, Q58"),
        ("DuckDB", "tpcds", "decimal", "Q4, Q23, Q66"),
        ("ClickHouse", "tpcds_obt", "decimal", "Q4, Q23, Q66, Q58"),
        ("DuckDB", "h2odb", "decimal", "Q9"),
        (
            "DuckDB",
            "nyctaxi",
            "decimal",
            "passenger-count-analysis, cross-fare-comparison, tip-analysis, revenue-by-payment-type",
        ),
        (
            "QuestDB",
            "read_primitives",
            "decimal",
            "statistical_variance_stddev, statistical_correlation, timeseries_trend_analysis, "
            "statistical_percentiles, list_transform",
        ),
        (
            "DuckDB",
            "read_primitives",
            "decimal",
            "statistical_variance_stddev, statistical_correlation, timeseries_trend_analysis, "
            "statistical_percentiles, decimal_arithmetic",
        ),
        *(
            (
                platform,
                "read_primitives",
                "decimal",
                "statistical_variance_stddev, statistical_correlation, timeseries_trend_analysis, "
                "statistical_percentiles, decimal_arithmetic",
            )
            for platform in ("GizmoSQL", "Hardcharger", "pg_duckdb", "pg_mooncake", "DataFusion")
        ),
        ("DuckDB", "tpch", "decimal", None),
        ("ClickHouse", "tpch", "float", None),
    ],
)
def test_approved_float_queries_are_named_on_exact_results(
    tmp_path: Path, platform: str, workload: str, money_type: str, expected: str | None
) -> None:
    path = _write(tmp_path / "b.json", platform, benchmark=workload, version="0.6.1", money_type=money_type)

    assert money_float_exceptions(json.loads(path.read_text(encoding="utf-8"))) == expected


@pytest.mark.parametrize(
    ("revisions", "named"), [({}, False), ({"decimal_arithmetic": "plain-division"}, True)], ids=["0.6.1", "plain"]
)
def test_a_dataframe_unit_price_is_named_as_float_only_after_the_query_changed(
    tmp_path: Path, revisions: dict[str, str], named: bool
) -> None:
    path = _write(tmp_path / "b.json", "Polars", benchmark="read_primitives", version="0.6.1", money_type="decimal")
    bundle = json.loads(path.read_text(encoding="utf-8"))
    bundle["config"]["execution_mode"] = "dataframe"
    bundle["benchmark"]["query_revisions"] = revisions

    assert ("decimal_arithmetic" in money_float_exceptions(bundle)) is named


@pytest.mark.parametrize(("engine", "named"), [("default", True), ("duckdb", True), ("postgres", False)])
def test_pg_duckdb_names_the_float_division_only_when_duckdb_ran_the_query(
    tmp_path: Path, engine: str, named: bool
) -> None:
    from benchbox.platforms.pg_duckdb import PgDuckDBAdapter

    receipt = asdict(PgDuckDBAdapter.resolve_execution_engine(PgDuckDBAdapter.__new__(PgDuckDBAdapter), engine))
    path = _write(tmp_path / "b.json", "pg_duckdb", benchmark="read_primitives", version="0.6.1", money_type="decimal")
    bundle = json.loads(path.read_text(encoding="utf-8"))
    bundle["platform"]["execution_engine"] = {**receipt, "applied_native": dict(receipt["applied_native"])}

    assert ("decimal_arithmetic" in money_float_exceptions(bundle)) is named

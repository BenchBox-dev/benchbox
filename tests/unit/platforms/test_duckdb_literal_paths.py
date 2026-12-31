from __future__ import annotations

import gzip
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import adbc_driver_duckdb.dbapi
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import zstandard

from benchbox.core.benchmark_mixins import duckdb_insert_from_csv
from benchbox.core.data_fetch.logical_hash import LogicalColumn, logical_table_hash_from_parquet
from benchbox.core.dataframe.benchmark_suite import SQLVsDataFrameBenchmark
from benchbox.core.datavault.etl.transformer import DataVaultETLTransformer
from benchbox.core.platform_manifest import PLATFORM_MANIFEST
from benchbox.core.platform_registry import PlatformRegistry
from benchbox.core.primitives.generator_base import PrimitivesDataGeneratorBase
from benchbox.core.semi_structured.layouts import inspect_file
from benchbox.core.tpcdi.etl.ingest_spec import FINWIRE_PATTERN
from benchbox.core.tpcdi.etl.staging import execute_with_files
from benchbox.core.write_primitives.benchmark import WritePrimitivesBenchmark
from benchbox.platforms.base.data_loading import DuckDBNativeHandler, DuckDBParquetHandler
from benchbox.platforms.base.external_scan import detect_external_scan
from benchbox.platforms.duckdb import DuckDBAdapter
from benchbox.platforms.ducklake import DuckLakeAdapter, _DuckLakeCursorConnection
from benchbox.platforms.gizmosql import GizmoSQLAdapter, GizmoSQLConnection
from benchbox.platforms.hardcharger import HardchargerAdapter
from benchbox.platforms.motherduck import MotherDuckAdapter
from benchbox.utils.hive_paths import hive_parquet_select

pytestmark = [pytest.mark.unit, pytest.mark.medium]

NEIGHBOURS = [("run[1]", "run1"), ("run?1", "runx1"), ("run*1", "runxx1")]
NEIGHBOUR_OF = dict(NEIGHBOURS)


def write_tree(root: Path, value: int) -> Path:
    root.mkdir(parents=True)
    pq.write_table(pa.table({"id": [value]}), root / "t.parquet")
    text = f"{value}\n".encode()
    (root / "t.csv").write_bytes(text)
    (root / "t.csv.gz").write_bytes(gzip.compress(text))
    (root / "t.csv.zst").write_bytes(zstandard.ZstdCompressor().compress(text))
    hive = root / "h" / "status=F"
    hive.mkdir(parents=True)
    pq.write_table(pa.table({"id": [value]}), hive / "part-0.parquet")
    return root


@pytest.fixture(params=NEIGHBOURS, ids=[named for named, _ in NEIGHBOURS])
def named(request, tmp_path) -> Path:
    name, neighbour = request.param
    write_tree(tmp_path / neighbour, 99)
    return write_tree(tmp_path / name, 1)


def ids(connection, relation: str) -> list[int]:
    return [int(row[0]) for row in connection.execute(f"SELECT * FROM {relation} ORDER BY ALL").fetchall()]


@pytest.mark.parametrize("file_name", ["t.parquet", "t.csv", "t.csv.gz", "t.csv.zst"])
def test_native_loads_read_only_the_named_file(named, file_name):
    path = named / file_name
    if file_name.endswith("parquet"):
        handler = DuckDBParquetHandler(object())
    else:
        handler = DuckDBNativeHandler(",", object(), None, has_header=False)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id BIGINT)")
        assert handler.load_table("t", path, connection, None, None) == 1
        assert handler.load_table_bulk("t", [path, path], connection, None, None) == 2
        assert ids(connection, "t") == [1, 1, 1]


@pytest.mark.parametrize("file_name", ["t.csv", "t.csv.gz"])
def test_pipe_delimited_loads_read_only_the_named_file(named, file_name):
    handler = DuckDBNativeHandler("|", object(), None, has_header=False)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id BIGINT)")
        handler.load_table("t", named / file_name, connection, None, None)
        handler.load_table_bulk("t", [named / file_name] * 2, connection, None, None)
        assert ids(connection, "t") == [1, 1, 1]


@pytest.mark.parametrize("file_name", ["t.parquet", "t.csv", "t.csv.gz", "t.csv.zst", "h/status=F/part-0.parquet"])
def test_external_scans_read_only_the_named_file(named, file_name):
    class Benchmark:
        def get_schema(self):
            return {"t": {"columns": [{"name": "id", "type": "BIGINT"}, {"name": "status", "type": "VARCHAR"}]}}

    hive = "status=" in file_name
    with duckdb.connect() as connection:
        for count in (1, 2):
            scan = detect_external_scan(
                [named / file_name] * count, column_names=["id"], table_name="t", benchmark=Benchmark()
            )
            rows = connection.execute(f"SELECT id FROM {scan.expression}").fetchall()
            assert [int(row[0]) for row in rows] == [1] * count, scan.expression
            if hive:
                assert connection.execute(f"SELECT DISTINCT status FROM {scan.expression}").fetchall() == [("F",)]


def test_hive_select_reads_only_the_named_files(named):
    columns = {"id": "BIGINT", "status": "VARCHAR"}
    with duckdb.connect() as connection:
        select = hive_parquet_select([named / "h" / "status=F" / "part-0.parquet"], columns)
        assert connection.execute(select).fetchall() == [(1, "F")]


@pytest.mark.parametrize("file_name", ["t.csv", "t.csv.gz"])
def test_single_statement_csv_readers_read_only_the_named_file(named, file_name):
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id INTEGER)")
        assert duckdb_insert_from_csv(connection, "t", named / file_name, 1, delimiter=",") == 1
        assert ids(connection, "t") == [1]


def test_refresh_ingest_reads_only_the_named_file(named):
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id INTEGER)")
        DuckDBAdapter().ingest_refresh_file(connection, "t", [("id", "INTEGER")], named / "t.csv", null_marker="")
        assert ids(connection, "t") == [1]


def test_motherduck_loads_only_the_named_files(named):
    for extra in (named / "h" / "status=F" / "part-0.parquet", named / "h" / "status=F", named / "h"):
        extra.unlink() if extra.is_file() else extra.rmdir()
    with duckdb.connect() as connection:
        adapter = MotherDuckAdapter(token="unused")
        benchmark = SimpleNamespace(get_create_tables_sql=lambda **_: "CREATE TABLE t (id BIGINT)")
        adapter.create_schema(benchmark, connection)
        adapter.load_data(benchmark, connection, named)
        assert ids(connection, "t") == [1]


def test_parquet_inspection_reads_only_the_named_file(tmp_path):
    for name, rows in (("run1", 3), ("run[1]", 1)):
        (tmp_path / name).mkdir()
        with duckdb.connect() as connection:
            target = tmp_path / name / "events.parquet"
            connection.execute(
                f"COPY (SELECT range AS event_id, '{{}}' AS data FROM range({rows})) "
                f"TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)"
            )
    with duckdb.connect() as connection:
        evidence = inspect_file(connection, tmp_path / "run[1]" / "events.parquet", "json", "zstd")
    assert evidence["rows"] == 1


@pytest.mark.parametrize("file_name", ["t.parquet", "t.csv", "t.csv.gz"])
def test_primitives_staging_reads_only_the_named_file(named, file_name, tmp_path):
    generator = PrimitivesDataGeneratorBase.__new__(PrimitivesDataGeneratorBase)
    generator.output_dir = tmp_path / "out"
    if file_name != "t.parquet":
        pytest.importorskip("duckdb")
        benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=tmp_path / "out")
        benchmark._tbl_column_specs = lambda table: [("id", "BIGINT")]
        benchmark._write_aggregate_parquet("lineitem", "tbl", [named / file_name], tmp_path / "cache")
        assert pq.read_table(tmp_path / "cache" / "data.parquet").column("id").to_pylist() == [1]
        return
    with generator._ordered_arrow_source_batches("nation", "parquet", [named / file_name], 10) as batches:
        assert pa.Table.from_batches(list(batches)).column("id").to_pylist() == [1]


@pytest.mark.parametrize("file_name", ["t.parquet", "t.csv"])
def test_datavault_staging_reads_only_the_named_file(named, file_name, tmp_path, monkeypatch):
    transformer = DataVaultETLTransformer(output_dir=tmp_path / "dv")
    fmt = "parquet" if file_name.endswith("parquet") else "tbl"
    monkeypatch.setattr(
        "benchbox.utils.datagen_manifest.resolve_table_source", lambda root, table: (fmt, [named / file_name])
    )
    monkeypatch.setattr(transformer, "TPCH_COLUMNS", {"region": ["id"]})
    with duckdb.connect() as connection:
        transformer._load_tpch_tables(connection, named, ["hub_region"])
        assert ids(connection, "region") == [1]


def test_compressed_files_of_mixed_codecs_under_a_question_mark_are_refused_by_name(tmp_path):
    root = write_tree(tmp_path / "run?1", 1)
    handler = DuckDBNativeHandler(",", object(), None, has_header=False)
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE t (id BIGINT)")
        with pytest.raises(ValueError, match=r"run\?1"):
            handler.load_table_bulk("t", [root / "t.csv.gz", root / "t.csv.zst"], connection, None, None)


def test_logical_table_hash_reads_only_the_named_file(named):
    with duckdb.connect() as connection:
        result = logical_table_hash_from_parquet(
            con=connection, parquet_path=named / "t.parquet", table="t", columns=[LogicalColumn("id", True)]
        )
    assert result.row_count == 1


def test_sql_versus_dataframe_suite_reads_only_the_named_file(named):
    (named / "t.parquet").rename(named / "nation.parquet")
    connection = SQLVsDataFrameBenchmark._connect_duckdb(named)
    try:
        assert ids(connection, "nation") == [1]
    finally:
        connection.close()


def test_write_primitives_bulk_files_only_read_verified_parts(named, monkeypatch):
    benchmark = write_bulk_files(named, 1)
    gen = benchmark.data_generator
    (gen.files_dir / "csv_parallel_part5.csv").write_bytes((gen.files_dir / "csv_parallel_part1.csv").read_bytes())
    monkeypatch.setattr(benchmark, "is_setup", lambda connection: True)
    monkeypatch.setattr(benchmark, "_run_operation_cleanup", lambda *args, **kwargs: (True, None, 0.0))
    with duckdb.connect() as connection:
        connection.execute(benchmark.get_create_tables_sql(dialect="duckdb"))

        result = benchmark.execute_operation("bulk_load_parallel_multi_file", connection, platform_key="duckdb")

        assert result.success, result.error
        query = (
            "SELECT COUNT(*), COUNT(DISTINCT o_orderkey), MIN(o_orderkey), MAX(o_orderkey) FROM bulk_load_ops_target"
        )
        assert connection.execute(query).fetchone() == (4000, 4000, 1, 4000)


TPCDI_SQL = "SELECT v FROM read_csv($date_path, delim = '|', header = false, columns = {'v': 'INTEGER'}) ORDER BY v"


@pytest.mark.parametrize("layout", ["one file", "zst parts", "quarterly files", "parquet"])
def test_tpcdi_ingest_reads_only_the_named_files(named, layout):
    if layout == "one file":
        parameter, expected = str(named / "t.csv"), [1]
    elif layout == "zst parts":
        parts = [named / "t.csv.zst", named / "t_01.csv.zst"]
        parts[1].write_bytes(parts[0].read_bytes())
        parameter, expected = [str(part) for part in parts], [1, 1]
    elif layout == "quarterly files":
        for quarter in (1, 2):
            (named / f"FINWIRE1967Q{quarter}").write_text(f"{quarter}\n", encoding="utf-8")
        parameter, expected = str(named / FINWIRE_PATTERN), [1, 2]
    else:
        pq.write_table(pa.table({"v": [1]}), named / "date.parquet")
        parameter, expected = str(named / "date.parquet"), [1]
    with duckdb.connect() as connection:
        rows = execute_with_files(connection, None, "probe", TPCDI_SQL, {"date_path": parameter}, fetch=True)
    assert [row[0] for row in rows] == expected


BULK_OPERATION = "bulk_load_csv_small_uncompressed"


def write_bulk_files(root: Path, first_key: int) -> WritePrimitivesBenchmark:
    benchmark = WritePrimitivesBenchmark(scale_factor=0.01, output_dir=root)
    gen = benchmark.data_generator
    source = gen.source_dir / "orders.tbl"
    source.parent.mkdir(parents=True, exist_ok=True)
    with source.open("w", encoding="utf-8") as stream:
        for key in range(first_key, first_key + 15_000):
            stream.write(f"{key}|1|O|1.50|2024-01-01|LOW|clerk|0|note|\n")
    gen.generate_bulk_load_files()
    return benchmark


def run_connection(engine: str, database: Path):
    if engine in ("hardcharger", "gizmosql"):
        session = adbc_driver_duckdb.dbapi.connect(str(database), autocommit=True)
        return GizmoSQLConnection(session) if engine == "gizmosql" else session
    connection = duckdb.connect(str(database))
    return _DuckLakeCursorConnection(connection, catalog="run") if engine == "ducklake" else connection


@pytest.mark.parametrize("engine", ["duckdb", "ducklake", "motherduck", "hardcharger", "gizmosql"])
def test_bulk_load_in_a_run_reads_only_the_named_file(named, engine, tmp_path, monkeypatch):
    benchmark = write_bulk_files(named, 1)
    write_bulk_files(named.parent / NEIGHBOUR_OF[named.name], 20_001)
    adapter = {
        "duckdb": lambda: DuckDBAdapter(),
        "ducklake": lambda: DuckLakeAdapter(metadata_path=tmp_path / "m.ducklake", data_path=tmp_path / "lake"),
        "motherduck": lambda: MotherDuckAdapter(token="unused"),
        "hardcharger": lambda: HardchargerAdapter(dry_run=True),
        "gizmosql": lambda: GizmoSQLAdapter(),
    }[engine]()
    monkeypatch.setattr(benchmark, "is_setup", lambda connection: True)
    monkeypatch.setattr(benchmark, "_run_operation_cleanup", lambda *args, **kwargs: (True, None, 0.0))
    database = tmp_path / "run.duckdb"
    with duckdb.connect(str(database)) as setup:
        setup.execute(benchmark.get_create_tables_sql(dialect="duckdb"))

    with closing(run_connection(engine, database)) as connection:
        result = adapter._execute_operation_query(benchmark, connection, BULK_OPERATION)
        cursor = connection.cursor()
        cursor.execute("SELECT COUNT(*), MIN(o_orderkey), MAX(o_orderkey) FROM bulk_load_ops_target")

        assert result["status"] == "SUCCESS", result
        assert cursor.fetchall() == [(1000, 1, 1000)]


@pytest.mark.parametrize(
    "platform",
    [entry.key for entry in PLATFORM_MANIFEST if entry.metadata_dict()["capabilities"].get("sql_dialect") == "duckdb"],
)
def test_every_duckdb_dialect_adapter_escapes_bulk_load_paths(platform):
    assert PlatformRegistry.get_adapter_class(platform).reads_duckdb_path_patterns

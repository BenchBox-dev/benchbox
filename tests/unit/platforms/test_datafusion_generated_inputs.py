from __future__ import annotations

from types import SimpleNamespace

import pytest

try:
    import datafusion

    HAS_DATAFUSION = True
except ImportError:
    HAS_DATAFUSION = False

pytestmark = [
    pytest.mark.unit,
    pytest.mark.fast,
    pytest.mark.skipif(not HAS_DATAFUSION, reason="datafusion not installed"),
]


def _adapter(tmp_path, **config):
    from benchbox.platforms.datafusion import DataFusionAdapter

    return DataFusionAdapter(working_dir=str(tmp_path / "working"), memory_limit="256MB", **config)


def _load(adapter, tmp_path, tables, schema=None):
    benchmark = SimpleNamespace(tables=tables, get_schema=lambda: schema or {})
    adapter._table_schemas = adapter._get_benchmark_schema(benchmark)
    connection = adapter.create_connection()
    stats, _, _ = adapter.load_data(benchmark, connection, tmp_path / "data")
    return connection, stats


def _plan(connection, query):
    batches = connection.sql(f"EXPLAIN {query}").collect()
    return "\n".join(value for batch in batches for value in batch.to_pydict()["plan"])


def _write_parquet(path, start, rows=3):
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.table(
            {"WatchID": list(range(start, start + rows)), "Title": ["a"] * rows, "Other": [1] * rows},
        ),
        path,
    )
    return path


@pytest.mark.parametrize(
    "files",
    [
        ["hits.parquet"],
        ["hits.1.parquet", "hits.2.parquet"],
        ["hits/part-0.parquet", "hits/part-1.parquet"],
    ],
    ids=["renamed", "flat-shards", "shard-directory"],
)
def test_native_parquet_is_scanned_without_rewriting(tmp_path, files):
    paths = [_write_parquet(tmp_path / "data" / name, index * 3) for index, name in enumerate(files)]
    adapter = _adapter(tmp_path)

    connection, stats = _load(adapter, tmp_path, {"hits": paths})

    assert stats == {"hits": 3 * len(files)}
    assert not list(adapter.working_dir.rglob("*.parquet"))
    query = "SELECT watchid FROM hits WHERE watchid > 1"
    plan = _plan(connection, query)
    for path in paths:
        assert path.name in plan
    assert "projection=[WatchID" in plan
    assert "Title" not in plan.split("DataSourceExec", 1)[1].split("file_type")[0]
    assert "predicate=" in plan
    assert sorted(connection.sql(query).to_pydict()["watchid"]) == sorted(range(2, 3 * len(files)))


def test_converted_text_keeps_backslashes(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "notes.tbl"
    source.write_text("1|a\\b|\n")
    schema = {"notes": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "body", "type": "VARCHAR(10)"}]}}

    connection, _ = _load(_adapter(tmp_path), tmp_path, {"notes": [source]}, schema)

    assert connection.sql("SELECT body FROM notes").to_pydict()["body"] == ["a\\b"]


def test_coffeeshop_time_of_day_query_reads_string_order_time(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from benchbox.core.coffeeshop.benchmark import CoffeeShopBenchmark

    data = tmp_path / "data"
    data.mkdir()
    pq.write_table(
        pa.table(
            {
                "order_id": [1, 2],
                "location_record_id": [1, 1],
                "order_date": pa.array([19723, 19723], type=pa.date32()),
                "order_time": ["07:30:00", "20:15:00"],
                "total_price": [1.0, 2.0],
            }
        ),
        data / "order_lines.parquet",
    )
    pq.write_table(pa.table({"record_id": [1], "region": ["South"]}), data / "dim_locations.parquet")
    connection, _ = _load(
        _adapter(tmp_path),
        tmp_path,
        {name: [data / f"{name}.parquet"] for name in ("order_lines", "dim_locations")},
    )

    query = CoffeeShopBenchmark(scale_factor=0.01).get_queries(dialect="datafusion")["TM1"]

    assert connection.sql(query).to_pydict()["day_part"] == ["Evening", "Morning"]


def _write_table(path, columns):
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)
    return path


@pytest.mark.parametrize("folder", ["", "pairs/"], ids=["flat", "directory"])
def test_parquet_files_are_combined_by_column_name(tmp_path, folder):
    data = tmp_path / "data"
    paths = [
        _write_table(data / f"{folder}pairs.1.parquet", {"a": [1], "B": [10]}),
        _write_table(data / f"{folder}pairs.2.parquet", {"b": [20], "A": [2]}),
    ]

    connection, _ = _load(_adapter(tmp_path), tmp_path, {"pairs": paths})

    rows = connection.sql("SELECT a, b FROM pairs ORDER BY a").to_pydict()
    assert rows == {"a": [1, 2], "b": [10, 20]}


@pytest.mark.parametrize("folder", ["", "pairs/"], ids=["flat", "directory"])
@pytest.mark.parametrize("second", [{"a": [2], "c": [20]}, {"a": [2], "b": ["x"]}], ids=["names", "types"])
def test_parquet_files_with_different_columns_are_refused(tmp_path, folder, second):
    data = tmp_path / "data"
    paths = [
        _write_table(data / f"{folder}pairs.1.parquet", {"a": [1], "b": [10]}),
        _write_table(data / f"{folder}pairs.2.parquet", second),
    ]

    with pytest.raises(ValueError, match=r"pairs\.1\.parquet and .*pairs\.2\.parquet differ in"):
        _load(_adapter(tmp_path), tmp_path, {"pairs": paths})


def _external_adapter(tmp_path):
    adapter = _adapter(tmp_path)
    adapter.table_mode = "external"
    return adapter


def _external(tmp_path, tables, schema):
    return _load(_external_adapter(tmp_path), tmp_path, tables, schema)


_SALES_SCHEMA = {
    "sales": {
        "columns": [
            {"name": "s_id", "type": "INTEGER"},
            {"name": "s_amount", "type": "DECIMAL(15,2)"},
            {"name": "s_note", "type": "VARCHAR(10)"},
        ]
    }
}


@pytest.mark.parametrize("shards", [1, 3])
def test_external_text_is_scanned_with_declared_columns(tmp_path, shards):
    data = tmp_path / "data"
    data.mkdir()
    paths = []
    for index in range(shards):
        path = data / f"sales.tbl.{index + 1}"
        path.write_text(f'{index}|1.10|"a\\b"|\n')
        paths.append(path)
    adapter = _external_adapter(tmp_path)
    benchmark = SimpleNamespace(tables={"sales": paths}, get_schema=lambda: _SALES_SCHEMA)
    connection = adapter.create_connection()

    stats, _, _ = adapter.create_external_tables(benchmark, connection, data)

    assert stats == {"sales": shards}
    assert not list(tmp_path.rglob("*.parquet"))
    plan = _plan(connection, "SELECT s_amount FROM sales")
    assert "file_type=csv" in plan
    for path in paths:
        assert path.name in plan
    result = connection.sql("SELECT sum(s_amount) AS total, min(s_note) AS note FROM sales").to_arrow_table()
    assert str(result.schema.field("total").type).startswith("decimal128")
    assert str(result["total"][0]) == f"{1.1 * shards:.2f}"
    assert result["note"][0].as_py() == '"a\\b"'
    assert connection.table("sales").schema().names == ["s_id", "s_amount", "s_note"]
    assert adapter.external_format == "tbl"


def test_external_compressed_text_is_refused_without_writing(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    path = data / "sales.tbl.zst"
    path.write_bytes(b"compressed")

    with pytest.raises(ValueError, match="--table-format parquet"):
        _external(tmp_path, {"sales": [path]}, _SALES_SCHEMA)

    assert not list(tmp_path.rglob("*.parquet"))


def test_external_compressed_text_run_is_refused_before_generation(tmp_path):
    from benchbox.core.run_service import RunRefusedError
    from benchbox.core.runner.runner import run_benchmark_lifecycle
    from benchbox.core.schemas import BenchmarkConfig, DatabaseConfig

    config = BenchmarkConfig(
        name="tpch",
        display_name="TPC-H",
        scale_factor=0.01,
        compress_data=True,
        compression_type="zstd",
        options={"table_mode": "external"},
    )

    with pytest.raises(RunRefusedError, match="--table-format parquet"):
        run_benchmark_lifecycle(
            config,
            DatabaseConfig(type="datafusion", name="datafusion"),
            None,
            output_root=str(tmp_path),
        )

    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["joinorder", "semi_structured"])
def test_default_compression_does_not_refuse_parquet_source_benchmarks(name):
    from benchbox.core.runner.runner import _refuse_unscannable_external_text
    from benchbox.core.schemas import BenchmarkConfig

    config = BenchmarkConfig(
        name=name,
        display_name=name,
        scale_factor=1.0,
        compress_data=True,
        compression_type="zstd",
        options={"table_mode": "external"},
    )

    assert _refuse_unscannable_external_text(config, "datafusion", None) is None


@pytest.mark.parametrize("table_mode", ["external", "native"])
def test_text_with_a_null_marker_is_refused_instead_of_scanned(tmp_path, table_mode):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "hits.csv"
    source.write_text("1,a\n2,__NULL__\n")
    schema = {"hits": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "referer", "type": "VARCHAR"}]}}
    adapter = _adapter(tmp_path, data_format="csv")
    adapter.table_mode = table_mode
    benchmark = SimpleNamespace(tables={"hits": [source]}, get_schema=lambda: schema, csv_null_marker="__NULL__")
    adapter._table_schemas = adapter._get_benchmark_schema(benchmark)
    connection = adapter.create_connection()

    with pytest.raises(ValueError, match="--table-format parquet"):
        adapter.load_data(benchmark, connection, data)


@pytest.mark.parametrize("table_mode", ["external", "native"])
def test_scanned_text_honours_quotes_like_conversion(tmp_path, table_mode):
    data = tmp_path / "data"
    data.mkdir()
    source = data / "notes.tbl"
    source.write_text('1|"a|b"\n')
    schema = {"notes": {"columns": [{"name": "id", "type": "INTEGER"}, {"name": "body", "type": "VARCHAR(10)"}]}}
    adapter = _adapter(tmp_path, data_format="csv")
    adapter.table_mode = table_mode

    connection, _ = _load(adapter, tmp_path, {"notes": [source]}, schema)

    assert connection.sql("SELECT body FROM notes").to_pydict()["body"] == ["a|b"]

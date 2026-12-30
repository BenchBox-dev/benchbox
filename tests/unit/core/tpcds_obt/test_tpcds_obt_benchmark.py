import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest

from benchbox import TPCDSOBT
from benchbox.core.data_organization.config import DataOrganizationConfig
from benchbox.core.tpcds_obt.benchmark import TPCDSOBTBenchmark
from benchbox.core.tpcds_obt.schema import OBT_TABLE_NAME
from benchbox.utils.datagen_backend import DatagenBackendError
from benchbox.utils.native_datagen import DATA_ORGANIZATION_ENV, bind_datagen_backend, supports_source_parts

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]

SF001_ROWS_BY_CHANNEL = {"store": 28810, "web": 7212, "catalog": 14313}
SF001_ROWS_TOTAL = 50335
SF001_ROWS_WITH_RETURNS = 4891


class StubCursor:
    def __init__(self) -> None:
        self.executed = None
        self.params = None

    def execute(self, query: str, params: dict[str, Any] | None = None) -> None:
        self.executed = query
        self.params = params

    def fetchall(self) -> list[tuple]:
        return [("ok",)]


def _manifest(directory: Path) -> dict[str, Any]:
    return json.loads((directory / "tpcds_sales_returns_obt_manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
def native_source_parts() -> None:
    import benchbox_datagen

    if not supports_source_parts(benchbox_datagen):
        pytest.skip("benchbox-datagen does not support source parts")


def test_source_parts_match_default_parquet_rows_and_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_source_parts: None
) -> None:
    import pyarrow.parquet as pq

    kwargs = {"scale_factor": 0.01, "dimension_mode": "minimal", "channels": ["store"]}
    plain = TPCDSOBT(output_dir=tmp_path / "default", **kwargs).generate_data()
    output_dir = tmp_path / "split"
    layout = DataOrganizationConfig(parts=3, compression="none")
    split = TPCDSOBT(output_dir=output_dir, data_organization=layout, **kwargs).generate_data()

    files = split["output_files"]
    names = [f"{OBT_TABLE_NAME}.{index}.parquet" for index in range(1, 4)]
    assert files == [output_dir / name for name in names]
    native = _manifest(output_dir)
    datagen = json.loads((output_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert [entry["file"] for entry in native["output_files"]] == names
    entries = datagen["tables"][OBT_TABLE_NAME]["formats"]["parquet"]
    assert [entry["path"] for entry in entries] == names
    assert {entry["metadata"]["compression"] for entry in entries} == {"none"}
    assert {pq.read_metadata(path).row_group(0).column(0).compression for path in files} == {"UNCOMPRESSED"}
    assert native["coverage"] == _manifest(tmp_path / "default")["coverage"]
    default_rows = pq.read_table(plain["output_files"])
    split_rows = pq.read_table(files)
    assert default_rows.schema == split_rows.schema
    assert default_rows.equals(split_rows)
    assert len(split_rows) == SF001_ROWS_BY_CHANNEL["store"]

    def must_not_generate(*args: Any, **kwargs: Any) -> None:
        pytest.fail("valid split output should be reused")

    monkeypatch.setattr("benchbox.core.tpcds_obt.benchmark.write_native_obt", must_not_generate)
    monkeypatch.setenv(DATA_ORGANIZATION_ENV, '{"parts":3,"output_format":"parquet","compression":"none"}')
    assert TPCDSOBT(output_dir=output_dir, **kwargs).generate_data() == split


@pytest.mark.parametrize(
    "layout",
    [
        {"sort_columns": [{"name": "sale_id"}]},
        {"cluster_by": ["sale_id"]},
        {"partition_by": ["sale_id"]},
        {"physical_partitioning": True},
    ],
)
def test_source_parts_do_not_enable_layout_transforms(tmp_path: Path, layout: dict[str, Any]) -> None:
    with pytest.raises(DatagenBackendError, match="supports only parts for data organization"):
        TPCDSOBT(scale_factor=0.01, output_dir=tmp_path, data_organization={"parts": 2, **layout})


@pytest.mark.parametrize(
    ("organization", "codec"), [({"parts": 2}, "snappy"), ({"parts": 2, "compression": "gzip"}, "gzip")]
)
def test_parts_keep_a_separately_chosen_parquet_codec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, organization: dict[str, Any], codec: str
) -> None:
    import benchbox_datagen

    from benchbox.core.tpcds_obt import benchmark as obt

    requested = {}

    def record(*args: Any, **options: Any) -> None:
        requested.update(options)
        raise RuntimeError("recorded")

    monkeypatch.setattr(obt, "write_native_obt", record)
    benchmark = TPCDSOBT(
        scale_factor=0.01,
        output_dir=tmp_path,
        dimension_mode="minimal",
        channels=["store"],
        data_organization=organization,
    )
    bind_datagen_backend(
        benchmark, "native", benchbox_datagen.__version__, table_format="parquet", parquet_codec="snappy"
    )
    with pytest.raises(RuntimeError, match="recorded"):
        benchmark.generate_data()
    assert requested["parts"] == 2
    assert requested["compression"] == codec


def test_split_request_on_an_older_native_wheel_is_actionable(tmp_path: Path) -> None:
    import benchbox_datagen

    if supports_source_parts(benchbox_datagen):
        pytest.skip("benchbox-datagen supports source parts")

    benchmark = TPCDSOBT(
        scale_factor=0.01,
        output_dir=tmp_path,
        dimension_mode="minimal",
        channels=["store"],
        data_organization={"parts": 2},
    )
    with pytest.raises(DatagenBackendError, match="Install a compatible build or omit the parts setting"):
        benchmark.generate_data()


def test_source_parts_replace_only_recorded_delimited_members(tmp_path: Path, native_source_parts: None) -> None:
    kwargs = {
        "scale_factor": 0.01,
        "output_dir": tmp_path,
        "dimension_mode": "minimal",
        "channels": ["store"],
        "output_format": "dat",
    }
    split = TPCDSOBT(data_organization={"parts": 3}, **kwargs).generate_data()
    files = split["output_files"]
    assert files == [tmp_path / f"{OBT_TABLE_NAME}.{index}.dat" for index in range(1, 4)]

    user_file = tmp_path / f"{OBT_TABLE_NAME}.12.dat"
    user_file.write_text("not generated by BenchBox", encoding="utf-8")
    changed = TPCDSOBT(data_organization={"parts": 2}, **kwargs).generate_data()["output_files"]
    assert changed == files[:2]
    assert not files[2].exists()

    plain = TPCDSOBT(**kwargs).generate_data()["output_files"]
    assert plain == [tmp_path / f"{OBT_TABLE_NAME}.dat"]
    assert not any(path.exists() for path in files)
    assert user_file.read_text(encoding="utf-8") == "not generated by BenchBox"


def test_explicit_parts_do_not_overwrite_a_user_file(tmp_path: Path, native_source_parts: None) -> None:
    kwargs = {
        "scale_factor": 0.01,
        "output_dir": tmp_path,
        "dimension_mode": "minimal",
        "channels": ["store"],
        "output_format": "dat",
    }
    original = TPCDSOBT(**kwargs).generate_data()
    user_file = tmp_path / f"{OBT_TABLE_NAME}.2.dat"
    user_file.write_text("not generated by BenchBox", encoding="utf-8")
    with pytest.raises(DatagenBackendError, match="does not list it"):
        TPCDSOBT(data_organization={"parts": 2}, **kwargs).generate_data()
    assert user_file.read_text(encoding="utf-8") == "not generated by BenchBox"
    assert TPCDSOBT(**kwargs).generate_data() == original


def test_split_identity_rejects_bad_manifest_members(tmp_path: Path, native_source_parts: None) -> None:
    benchmark = TPCDSOBTBenchmark(
        scale_factor=0.01,
        output_dir=tmp_path,
        dimension_mode="minimal",
        channels=["store"],
        output_format="dat",
        data_organization={"parts": 2},
    )
    result = benchmark.generate_data()
    datagen = json.loads((tmp_path / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert benchmark.manifest_matches_datagen_identity(datagen)
    changed = TPCDSOBTBenchmark(
        scale_factor=0.01,
        output_dir=tmp_path,
        dimension_mode="minimal",
        channels=["store"],
        output_format="dat",
        data_organization={"parts": 3},
    )
    relabeled = {**datagen, "native_parts": 3}
    assert not changed.manifest_matches_datagen_identity(relabeled)
    (tmp_path / "_datagen_manifest.json").write_text(json.dumps(relabeled))
    assert not changed._existing_obt("dat", 3)
    native = _manifest(tmp_path)
    first, second = native["output_files"]
    for entries in ([first], [first, first], [first, None], [second, first]):
        result["manifest"].write_text(json.dumps({**native, "output_files": entries}), encoding="utf-8")
        assert not benchmark.manifest_matches_datagen_identity(datagen)
    result["manifest"].write_text(json.dumps(native), encoding="utf-8")
    entries = datagen["tables"][OBT_TABLE_NAME]["formats"]["dat"]
    entries.reverse()
    assert not benchmark.manifest_matches_datagen_identity(datagen)
    entries.reverse()

    result["output_files"][1].unlink()
    assert not benchmark.manifest_matches_datagen_identity(datagen)


def test_generate_data_writes_the_obt_with_the_library_and_nothing_else(tmp_path: Path) -> None:
    import benchbox_datagen

    out_dir = tmp_path / "out"
    benchmark = TPCDSOBTBenchmark(
        scale_factor=0.01, output_dir=out_dir, dimension_mode="minimal", channels=["store"], output_format="dat"
    )

    result = benchmark.generate_data()

    assert [path.name for path in result["output_files"]] == ["tpcds_sales_returns_obt.dat"]
    assert benchmark.tables[OBT_TABLE_NAME] == result["output_files"]
    assert benchmark.manifest == result["manifest"] == out_dir / "tpcds_sales_returns_obt_manifest.json"
    assert sorted(path.name for path in out_dir.iterdir()) == [
        "_datagen_manifest.json",
        "tpcds_sales_returns_obt.dat",
        "tpcds_sales_returns_obt_manifest.json",
    ]
    manifest = _manifest(out_dir)
    assert manifest["rows_by_channel"] == {"store": SF001_ROWS_BY_CHANNEL["store"]}
    datagen = json.loads((out_dir / "_datagen_manifest.json").read_text(encoding="utf-8"))
    assert datagen["generator_backend"] == "benchbox-datagen"
    assert datagen["generator_backend_version"] == benchbox_datagen.__version__
    assert datagen["data_generation_identity_hash"]
    assert datagen["tables"][OBT_TABLE_NAME]["formats"]["dat"][0]["row_count"] == SF001_ROWS_BY_CHANNEL["store"]


@pytest.mark.parametrize(
    ("mode", "columns"),
    [("full", 715), ("minimal", 424)],
)
def test_manifest_matches_the_reference_build_at_scale_factor_001(tmp_path: Path, mode: str, columns: int) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode=mode)

    result = benchmark.generate_data()

    manifest = _manifest(tmp_path)
    assert benchmark.output_format == "parquet"
    assert [path.suffix for path in result["output_files"]] == [".parquet"]
    assert manifest["column_count"] == columns
    assert manifest["mode"] == mode
    assert manifest["channels"] == ["store", "web", "catalog"]
    assert manifest["rows_total"] == SF001_ROWS_TOTAL
    assert manifest["rows_by_channel"] == SF001_ROWS_BY_CHANNEL
    assert manifest["rows_with_returns"] == SF001_ROWS_WITH_RETURNS
    assert manifest["coverage"] == {
        "sold_date_range": ["1998-01-01", "2002-12-31"],
        "missing_sold_dates": 112,
        "missing_items": 0,
        "enforced": False,
    }


def test_second_generate_data_reuses_the_cached_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    first = benchmark.generate_data()
    before = {path: path.stat().st_mtime_ns for path in tmp_path.iterdir()}

    def _must_not_generate(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the library was called although the cache is current")

    monkeypatch.setattr("benchbox.core.tpcds_obt.benchmark.write_native_obt", _must_not_generate)
    second = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal").generate_data()

    assert second["output_files"] == first["output_files"]
    assert {path: path.stat().st_mtime_ns for path in tmp_path.iterdir()} == before


def test_force_regenerate_rebuilds_the_output(tmp_path: Path) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    (path,) = benchmark.generate_data()["output_files"]
    path.write_bytes(b"damaged")

    TPCDSOBTBenchmark(
        scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal", force_regenerate=True
    ).generate_data()

    assert path.stat().st_size > len(b"damaged")


def test_a_damaged_output_file_is_not_reused(tmp_path: Path) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    (path,) = benchmark.generate_data()["output_files"]
    path.write_bytes(b"damaged")

    assert (
        TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")._existing_obt("parquet")
        is False
    )


@pytest.mark.parametrize(
    "stale",
    [
        {"column_count": 518},
        {"coverage": None},
        {"mode": "full"},
        {"channels": ["store"]},
    ],
    ids=["old-width", "no-coverage-record", "other-mode", "other-channels"],
)
def test_existing_obt_is_regenerated_when_the_manifest_does_not_match_the_model(
    tmp_path: Path, stale: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    benchmark.generate_data()
    manifest = {**_manifest(tmp_path), **stale}
    manifest = {key: value for key, value in manifest.items() if value is not None}
    (tmp_path / "tpcds_sales_returns_obt_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    fresh = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    with caplog.at_level(logging.INFO, logger="benchbox.core.tpcds_obt.benchmark"):
        assert fresh._existing_obt("parquet") is False
    assert OBT_TABLE_NAME not in fresh.tables
    assert any("does not match the current OBT model" in message for message in caplog.messages)


def test_existing_obt_is_regenerated_when_the_manifest_is_unreadable(tmp_path: Path) -> None:
    (tmp_path / "tpcds_sales_returns_obt.parquet").write_text("parquet data\n")
    (tmp_path / "tpcds_sales_returns_obt_manifest.json").write_text("{not json")

    assert TPCDSOBTBenchmark(scale_factor=1.0, output_dir=tmp_path)._existing_obt("parquet") is False


def test_existing_obt_without_a_datagen_manifest_is_regenerated(tmp_path: Path) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")
    benchmark.generate_data()
    (tmp_path / "_datagen_manifest.json").unlink()

    assert (
        TPCDSOBTBenchmark(scale_factor=0.01, output_dir=tmp_path, dimension_mode="minimal")._existing_obt("parquet")
        is False
    )


def test_existing_obt_logs_stale_dat_when_parquet_requested(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "tpcds_sales_returns_obt.dat").write_text("old data\n")
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0, output_dir=tmp_path)

    with caplog.at_level(logging.INFO, logger="benchbox.core.tpcds_obt.benchmark"):
        result = benchmark._existing_obt("parquet")

    assert result is False
    assert any("stale .dat" in m for m in caplog.messages)


def test_existing_obt_logs_when_dat_requested_but_parquet_exists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "tpcds_sales_returns_obt.parquet").write_text("parquet data\n")
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0, output_dir=tmp_path)

    with caplog.at_level(logging.INFO, logger="benchbox.core.tpcds_obt.benchmark"):
        result = benchmark._existing_obt("dat")

    assert result is False
    assert any("Regenerating as dat" in m for m in caplog.messages)


class TestDataFrameMode:
    def test_supports_dataframe_mode(self) -> None:
        benchmark = TPCDSOBTBenchmark(scale_factor=1.0)
        assert benchmark.supports_dataframe_mode() is True

    def test_get_dataframe_queries_returns_all_17(self) -> None:
        benchmark = TPCDSOBTBenchmark(scale_factor=1.0)
        queries = benchmark.get_dataframe_queries()
        assert len(queries) == 17

    def test_dataframe_queries_have_both_implementations(self) -> None:
        benchmark = TPCDSOBTBenchmark(scale_factor=1.0)
        for query in benchmark.get_dataframe_queries():
            assert query.expression_impl is not None, f"{query.query_id} missing expression_impl"
            assert query.pandas_impl is not None, f"{query.query_id} missing pandas_impl"

    def test_dataframe_query_ids(self) -> None:
        benchmark = TPCDSOBTBenchmark(scale_factor=1.0)
        ids = sorted(q.query_id for q in benchmark.get_dataframe_queries())
        assert len(ids) == 17
        assert all(query_id.startswith("obt_") for query_id in ids)
        assert "obt_row_count" in ids

    def test_normalize_does_not_confuse_obt_with_tpcds(self) -> None:
        from benchbox.core.results.builder import normalize_benchmark_id

        assert normalize_benchmark_id("tpcds_obt") == "tpcds_obt"


def test_get_data_source_benchmark_declares_tpcds() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    assert benchmark.get_data_source_benchmark() == "tpcds"


@pytest.mark.parametrize("scale_factor", [0.01, 0.1, 1, 10, 3000, 3001, 10000, 100000])
def test_public_api_accepts_the_tpcds_scale_range(tmp_path: Path, scale_factor: float) -> None:
    from benchbox import TPCDSOBT

    benchmark = TPCDSOBT(scale_factor=scale_factor, output_dir=tmp_path)

    assert benchmark.scale_factor == scale_factor


@pytest.mark.parametrize("scale_factor", [3000, 3001, 10000, 100000])
def test_public_api_tpcds_accepts_scales_up_to_the_maximum(tmp_path: Path, scale_factor: float) -> None:
    from benchbox import TPCDS

    assert TPCDS(scale_factor=scale_factor, output_dir=tmp_path).scale_factor == scale_factor


def test_public_api_tpcds_rejects_scale_above_the_maximum(tmp_path: Path) -> None:
    from benchbox import TPCDS

    with pytest.raises(ValueError, match="exceeds maximum"):
        TPCDS(scale_factor=100001, output_dir=tmp_path)


@pytest.mark.parametrize(
    ("scale_factor", "message"),
    [(0.0005, "below the minimum subscale"), (100001, "exceeds maximum"), (2.5, "whole integers")],
)
def test_public_api_rejects_scales_the_cli_rejects(tmp_path: Path, scale_factor: float, message: str) -> None:
    from benchbox import TPCDSOBT

    with pytest.raises(ValueError, match=message):
        TPCDSOBT(scale_factor=scale_factor, output_dir=tmp_path)


def test_get_create_tables_sql_includes_source_tables() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    ddl = benchmark.get_create_tables_sql()
    statements = [stmt.strip() for stmt in ddl.split(";") if stmt.strip()]

    assert len(statements) == 26
    lowered = ddl.lower()
    assert "create table if not exists call_center" in lowered
    assert lowered.count("create table if not exists") == 25
    assert f"create table {OBT_TABLE_NAME.lower()}" in lowered


def test_get_query_and_execute_query(tmp_path: Path) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0, output_dir=tmp_path / "out", force_regenerate=True)

    sql = benchmark.get_query(3)
    assert OBT_TABLE_NAME in sql

    cursor = StubCursor()
    results = benchmark.execute_query(3, cursor)
    assert results == [("ok",)]
    assert cursor.executed is not None


def test_spark_dialect_translates_space_containing_aliases() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    query = benchmark.get_queries(dialect="spark")["16"]

    assert 'AS "order count"' not in query
    assert "AS `order count`" in query


@pytest.mark.parametrize("query_id", [36, 70, 86])
def test_postgres_rollup_queries_inline_the_alias_used_in_an_order_by_expression(query_id: int) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    postgres = benchmark.get_query(query_id, dialect="postgres")
    duckdb = benchmark.get_query(query_id, dialect="duckdb")

    order_by = postgres.rsplit(" ORDER BY ", 1)[1]
    assert re.search(r"CASE WHEN lochierarchy\b", order_by) is None
    assert re.search(r"CASE WHEN \(?GROUPING\(", order_by)
    assert order_by.startswith("lochierarchy DESC")
    assert re.search(r"CASE WHEN lochierarchy\b", duckdb.rsplit("ORDER BY", 1)[1])
    assert benchmark.get_queries(dialect="postgres")[str(query_id)] == postgres


@pytest.mark.parametrize("query_id", [36, 70, 86])
def test_spark_rollup_queries_inline_the_alias_used_in_an_order_by_expression(query_id: int) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    spark = benchmark.get_query(query_id, dialect="spark")

    order_by = spark.rsplit(" ORDER BY ", 1)[1]
    assert re.search(r"CASE WHEN `?lochierarchy`?\b", order_by) is None
    assert re.search(r"CASE WHEN \(?GROUPING\(", order_by)
    assert order_by.startswith("`lochierarchy` DESC")


def test_spark_q45_replaces_the_in_subquery_under_or_with_a_left_join() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    spark = benchmark.get_query(45, dialect="spark")

    assert "LEFT JOIN (SELECT DISTINCT `item_i_item_id` AS `in_value_1`" in spark
    assert "IN (SELECT" not in spark.split(" WHERE `channel`", 1)[1]
    assert "LEFT JOIN" not in benchmark.get_query(45, dialect="duckdb")


@pytest.mark.parametrize("query_id", [2, 78])
def test_postgres_round_queries_cast_the_rounded_double_to_decimal(query_id: int) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    postgres = benchmark.get_query(query_id, dialect="postgres")

    rounds = re.findall(r"ROUND\(CAST\(.*? AS DECIMAL\), \d\)", postgres)
    assert len(rounds) == postgres.count("ROUND(") > 0
    assert benchmark.get_queries(dialect="postgres")[str(query_id)] == postgres


def test_other_dialects_do_not_get_the_postgres_only_rewrites() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    for dialect in ("duckdb", "sqlite", "datafusion"):
        assert " AS DECIMAL), 2)" not in benchmark.get_query(2, dialect=dialect)
    assert re.search(
        r'CASE WHEN "?lochierarchy"? = 0', benchmark.get_query(36, dialect="sqlite").rsplit("ORDER BY", 1)[1]
    )


@pytest.mark.parametrize("query_id", [47, 57])
def test_clickhouse_monthly_queries_alias_qualified_projections(query_id: int) -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    query = benchmark.get_query(query_id, dialect="clickhouse-local")

    assert "AVG(SUM(" in query.upper()
    assert "v1.d_year AS d_year" in query
    assert "v1.sum_sales AS sum_sales" in query


def test_clickhouse_q66_qualifies_alias_shadowed_columns() -> None:
    benchmark = TPCDSOBTBenchmark(scale_factor=1.0)

    query = benchmark.get_query(66, dialect="clickhouse-local")

    assert "SUM(jan_sales)" not in query
    assert "SUM(jan_net)" not in query
    assert "SUM(x.jan_sales)" in query
    assert "SUM(x.jan_net)" in query
    assert re.search(r"\bw_warehouse_sq_ft\b", query) is None


@pytest.mark.parametrize("dialect", ["datafusion", "clickhouse", "spark"])
def test_get_queries_name_multi_statement_queries_like_tpcds(dialect: str) -> None:
    from benchbox.utils.dialect_utils import split_sql_statements

    queries = TPCDSOBTBenchmark(scale_factor=1.0).get_queries(dialect=dialect)

    assert {"14a", "14b", "23a", "23b", "24a", "24b"} <= set(queries)
    assert not {"14", "23", "24"} & set(queries)
    assert all(len(split_sql_statements(sql, dialect)) == 1 for sql in queries.values())


def test_get_query_translates_a_statement_variant() -> None:
    sql = TPCDSOBTBenchmark(scale_factor=1.0).get_query("14b", dialect="clickhouse")

    assert sql.count(";") == 0
    assert "tpcds_sales_returns_obt" in sql


def test_clickhouse_q95_has_no_correlated_in_subquery() -> None:
    query = TPCDSOBTBenchmark(scale_factor=1.0).get_queries(dialect="clickhouse")["95"]

    assert "ret_obt.sale_id = obt.sale_id" not in query


def test_clickhouse_q41_replaces_the_correlated_count_with_an_in_semi_join() -> None:
    query = TPCDSOBTBenchmark(scale_factor=1.0).get_query(41, dialect="clickhouse-local")

    assert "COUNT(" not in query
    assert "i1.item_i_manufact IN (SELECT item_i_manufact FROM item WHERE" in query


def test_clickhouse_q44_decorrelates_the_product_name_lookups() -> None:
    query = TPCDSOBTBenchmark(scale_factor=1.0).get_query(44, dialect="clickhouse-local")

    assert query.count("LEFT JOIN") == 2
    assert "best_obt.item_sk = asceding.item_sk" not in query
    assert "worst_obt.item_sk = descending.item_sk" not in query

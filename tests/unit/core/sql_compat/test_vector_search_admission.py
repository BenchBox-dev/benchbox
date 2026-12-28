from __future__ import annotations

import pytest

from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run
from benchbox.sql_compat.rules.benchmark_gate.vector_search_gate import vector_search_admission

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    "platform,mode,canonical",
    [
        ("duckdb", "sql", "duckdb"),
        ("duckdb", "data_only", "duckdb"),
        ("postgres", None, "postgresql"),
        ("clickhouse", "sql", "clickhouse"),
        ("clickhouse:local", "sql", "clickhouse-local"),
        ("clickhouse:server", None, "clickhouse-server"),
        ("clickhouse-local", "sql", "clickhouse-local"),
        ("doris", "sql", "doris"),
        ("presto", "sql", "presto"),
        ("singlestore", "sql", "singlestore"),
        ("spark", "sql", "spark"),
        ("starrocks", "sql", "starrocks"),
        ("trino", "sql", "trino"),
        ("velox", "sql", "velox"),
        ("databricks", "sql", "databricks"),
        ("polars-df", None, "polars"),
        ("pandas", "dataframe", "pandas"),
        ("pyspark-df", None, "pyspark"),
    ],
)
def test_platforms_without_a_known_failure_run(platform, mode, canonical):
    admission = vector_search_admission(platform, mode)
    assert admission.executable, admission.reason
    assert admission.platform == canonical
    refuse_unsupported_run("vector_search", platform=platform, mode=mode)


@pytest.mark.parametrize(
    "platform,reason",
    [
        ("bigquery", "repeated vector fields"),
        ("cedardb", "CREATE EXTENSION"),
        ("datafusion", "cosine"),
        ("ducklake", "fixed-size array"),
        ("redshift", "vector schema"),
        ("snowflake", "COPY INTO"),
        ("sqlite", "vector storage"),
    ],
)
def test_known_failures_are_refused_with_their_reason(platform, reason):
    assert not vector_search_admission(platform, "sql").executable
    with pytest.raises(RunRefusedError, match=reason):
        refuse_unsupported_run("vector_search", platform=platform, mode="sql")


@pytest.mark.parametrize("platform,mode", [("duckdb", "dataframe"), ("dask-df", None), ("polars", "sql")])
def test_modes_without_an_implementation_are_refused(platform, mode):
    assert not vector_search_admission(platform, mode).executable


def test_direct_polars_sql_cannot_inherit_dataframe_admission(tmp_path):
    from benchbox import VectorSearch
    from benchbox.platforms.polars_platform import PolarsAdapter

    with pytest.raises(RunRefusedError, match="sql"):
        PolarsAdapter()._check_benchmark_support(VectorSearch(output_dir=tmp_path))


@pytest.mark.parametrize("platform", ["duckdb", "motherduck"])
def test_only_external_vector_route_is_refused(platform):
    with pytest.raises(RunRefusedError, match="--table-mode native"):
        refuse_unsupported_run("Vector Search", platform=platform, table_mode="external")
    assert vector_search_admission(platform, "sql", table_mode="native").executable
    refuse_unsupported_run("tpch", platform=platform, table_mode="external")


def test_unknown_platform_is_refused():
    assert not vector_search_admission("no-such-engine", "sql").executable

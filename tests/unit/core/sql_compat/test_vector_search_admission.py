from __future__ import annotations

import pytest

from benchbox.core.run_service import RunRefusedError, refuse_unsupported_run, require_vector_search_route
from benchbox.sql_compat.rules.benchmark_gate.vector_search_gate import vector_search_admission

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.parametrize(
    "platform,mode,canonical",
    [
        ("duckdb", "sql", "duckdb"),
        ("postgres", None, "postgresql"),
        ("postgresql", "sql", "postgresql"),
        ("clickhouse-server", "sql", "clickhouse-server"),
        ("clickhouse:server", None, "clickhouse-server"),
        ("polars-df", None, "polars"),
        ("pandas", "dataframe", "pandas"),
        ("pyspark-df", None, "pyspark"),
    ],
)
def test_admitted_routes_execute(platform, mode, canonical):
    admission = vector_search_admission(platform, mode)
    assert admission.status == "executable"
    assert admission.platform == canonical


@pytest.mark.parametrize("platform", ["firebolt", "databend", "spark", "starrocks", "doris", "trino", "pg-duckdb"])
def test_unverified_sql_routes_preview_but_do_not_execute(platform):
    assert vector_search_admission(platform, "sql", execution=False).status in {"preview_only", "refused"}
    assert vector_search_admission(platform, "sql").status == "refused"
    with pytest.raises(RunRefusedError):
        refuse_unsupported_run("vector_search", platform=platform, mode="sql")


@pytest.mark.parametrize("platform", ["firebolt", "databend", "spark", "starrocks", "doris", "trino"])
def test_unlisted_sql_platforms_are_preview_only(platform):
    assert vector_search_admission(platform, "sql", execution=False).status == "preview_only"
    refuse_unsupported_run("vector_search", platform=platform, mode="sql", execution=False)


@pytest.mark.parametrize("platform", ["bigquery", "sqlite", "redshift", "snowflake", "datafusion", "questdb"])
@pytest.mark.parametrize("execution", [True, False])
def test_known_refusals_stay_refused(platform, execution):
    assert vector_search_admission(platform, "sql", execution=execution).status == "refused"


def test_direct_polars_sql_cannot_inherit_dataframe_admission(tmp_path):
    from benchbox import VectorSearch
    from benchbox.platforms.polars_platform import PolarsAdapter

    with pytest.raises(RunRefusedError, match="sql"):
        PolarsAdapter()._check_benchmark_support(VectorSearch(output_dir=tmp_path))


@pytest.mark.parametrize("execution", [True, False])
def test_unknown_platform_fails_closed(execution):
    assert vector_search_admission("no-such-engine", "sql", execution=execution).status == "refused"


def test_dialect_alias_does_not_inherit_admission():
    assert vector_search_admission("clickhouse", "sql").status == "refused"
    assert vector_search_admission("clickhouse", "sql", execution=False).status == "preview_only"
    assert vector_search_admission("clickhouse:local", "sql").status == "refused"
    assert vector_search_admission("clickhouse-cloud", "sql").status == "refused"
    assert vector_search_admission("chdb", "sql").status == "refused"
    assert vector_search_admission("duckdb", "dataframe").status == "refused"


def test_data_only_mode_does_not_change_route():
    assert vector_search_admission("duckdb", "data_only").status == "executable"


def test_require_returns_admission_for_admitted_route():
    assert require_vector_search_route("duckdb").executable

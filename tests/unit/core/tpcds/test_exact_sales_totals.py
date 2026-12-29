from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import benchbox.platforms.postgresql as postgresql_module
from benchbox._vendor.sqlglot import exp, parse_one
from benchbox.core.benchmark_registry import get_benchmark_class
from benchbox.core.runner import qualification
from benchbox.core.tpcds.qualification import library
from benchbox.platforms.cedardb import CedarDBAdapter
from benchbox.platforms.clickhouse import ClickHouseAdapter
from tests.integration.platforms.sales_totals import assert_sales_totals
from tests.utilities.optional_engines import require_chdb

pytestmark = [pytest.mark.unit, pytest.mark.medium, pytest.mark.tpcds]


@pytest.fixture()
def cedardb_adapter(monkeypatch):
    monkeypatch.setattr(postgresql_module, "psycopg", Mock(__version__="3.1.0"))
    with patch("benchbox.security.credentials.CredentialManager.get_platform_credentials", return_value={}):
        yield CedarDBAdapter()


@pytest.mark.parametrize("query_id", [4, 66])
@pytest.mark.parametrize("benchmark_name", ["tpcds", "tpcds_obt"])
def test_registered_clickhouse_targets_use_the_same_exact_sales_query(query_id, benchmark_name):
    benchmark = get_benchmark_class(benchmark_name)(scale_factor=1)
    expected = benchmark.get_query(query_id, seed=1, dialect="clickhouse")
    if query_id == 66:
        assert "SUM(x.jan_sales)" in expected
        assert "SUM(jan_sales)" not in expected
    for deployment in ("server", "cloud", "local"):
        for separator in ("-", "_"):
            dialect = f"clickhouse{separator}{deployment}"
            assert benchmark.get_query(query_id, seed=1, dialect=dialect) == expected, dialect


@pytest.mark.parametrize("obt", [False, True])
def test_clickhouse_preserves_decimal_sales_totals(tmp_path, obt):
    require_chdb()
    adapter = ClickHouseAdapter(_deployment_selector="local", database_path=str(tmp_path / "sales"))
    connection = adapter.create_connection()
    try:
        assert_sales_totals(adapter, connection, "(SELECT number AS n FROM numbers(1, 30002)) AS t", obt)
    finally:
        adapter.close_connection(connection)


@pytest.mark.parametrize("benchmark_name", ["tpcds", "tpcds_obt"])
@pytest.mark.parametrize(("query_id", "expected_totals"), [(4, 3), (66, 12)])
def test_cedardb_adds_sales_before_any_float_conversion(cedardb_adapter, benchmark_name, query_id, expected_totals):
    benchmark = get_benchmark_class(benchmark_name)(scale_factor=1)
    cedardb_adapter.benchmark = benchmark
    query = benchmark.get_query(query_id, seed=1, dialect=cedardb_adapter._query_target(benchmark_name))
    tree = parse_one(cedardb_adapter.prepare_sql_for_execution(query), read="postgres")
    totals = [
        projection.find(exp.Sum)
        for projection in tree.find_all(exp.Alias)
        if projection.alias.lower() == "year_total" or projection.alias.lower().endswith("_per_sq_foot")
    ]
    assert len(totals) == expected_totals
    for total in totals:
        assert total is not None
        assert not total.find(exp.Div)
        assert all(cast.to.this == exp.DType.DECIMAL for cast in total.find_all(exp.Cast))


def test_cedardb_qualification_never_divides_sales_before_summing(monkeypatch, tmp_path):
    class ScratchCedarDB(SimpleNamespace):
        tpcds_query_target = CedarDBAdapter.tpcds_query_target
        get_target_dialect = CedarDBAdapter.get_target_dialect

    scratch = str(tmp_path / "run_qualification.store")
    adapter = ScratchCedarDB(
        database_path=scratch,
        get_database_path=lambda **config: scratch,
        check_database_exists=lambda **config: False,
        open_loaded_database=lambda *args, **config: object(),
        close_connection=lambda conn: None,
    )
    monkeypatch.setattr(library, "STATEMENTS", ("4", "66"))

    def render(_benchmark_id, _execute, target, *_args):
        return library.render_statements(library.qualification_parameters()["values"], target, "native")

    monkeypatch.setattr(qualification, "_qualify", render)
    statements, originals = qualification.qualify_sql(
        benchmark_id="tpcds",
        adapter=adapter,
        benchmark=SimpleNamespace(output_dir=tmp_path),
        main_identity=None,
        connection_config={},
    )

    def divided_sums(sql):
        tree = parse_one(sql, read="postgres")
        return [node for node in tree.find_all(exp.Div) if node.find_ancestor(exp.Sum)]

    for query in ("4", "66"):
        assert divided_sums(originals[query])
        assert not divided_sums(statements[query])

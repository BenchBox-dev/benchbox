import pytest

from benchbox.core.datavault.benchmark import DataVaultBenchmark

pytestmark = [
    pytest.mark.unit,
    pytest.mark.medium,
]


def test_get_create_tables_sql_translation():
    benchmark = DataVaultBenchmark(scale_factor=0.01)
    ddl = benchmark.get_create_tables_sql(dialect="snowflake")

    assert ddl.count("CREATE TABLE") == 21

    assert '"hub_region"' not in ddl
    assert "hub_region" in ddl

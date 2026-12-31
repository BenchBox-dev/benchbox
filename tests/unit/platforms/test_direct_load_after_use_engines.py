from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from benchbox.platforms.clickhouse_local import ClickHouseLocalAdapter
from benchbox.platforms.spark import SparkAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]


def _benchmark(root: Path, ddl: str) -> Any:
    data = root / "orders.tbl"
    data.write_text("4|\n")
    return SimpleNamespace(
        tables={"orders": data},
        output_dir=root,
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER", "primary_key": True}]}},
        get_create_tables_sql=lambda *_, **__: ddl,
    )


def test_clickhouse_does_not_load_into_a_database_switched_to_after_create(tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "chdb"))
    benchmark = _benchmark(tmp_path, "CREATE TABLE orders (id INTEGER)")
    connection = adapter.create_connection()
    try:
        connection.execute("CREATE DATABASE mine")
        connection.execute("USE mine")
        connection.execute("CREATE TABLE theirs (id Int32) ENGINE = Memory")
        adapter.create_schema(benchmark, connection)
        connection.execute("CREATE DATABASE other")
        connection.execute("CREATE TABLE other.orders (id Int32) ENGINE = Memory")
        connection.execute("USE other")

        with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
            adapter.load_data(benchmark, connection, tmp_path)

        assert connection.execute("SELECT count(*) FROM other.orders")[0][0] == 0
    finally:
        adapter.close_connection(connection)


def test_clickhouse_marker_vouches_only_for_its_own_database(tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "chdb"))
    benchmark = _benchmark(tmp_path, "CREATE TABLE orders (id INTEGER)")
    connection = adapter.create_connection()
    try:
        adapter.write_database_marker(connection)
        connection.execute("CREATE DATABASE theirs")
        connection.execute("CREATE TABLE theirs.orders (id Int32) ENGINE = Memory")
        connection.execute("USE theirs")
        later = ClickHouseLocalAdapter(database_path=str(tmp_path / "chdb"))

        with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
            later.load_data(benchmark, connection, tmp_path)

        assert connection.execute("SELECT count(*) FROM theirs.orders")[0][0] == 0
    finally:
        adapter.close_connection(connection)


def test_clickhouse_does_not_claim_a_table_its_create_statement_skipped(tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    adapter = ClickHouseLocalAdapter(database_path=str(tmp_path / "chdb"))
    benchmark = _benchmark(tmp_path, "CREATE TABLE IF NOT EXISTS orders (id INTEGER)")
    benchmark.get_schema = dict
    connection = adapter.create_connection()
    try:
        connection.execute("CREATE DATABASE mine")
        connection.execute("USE mine")
        connection.execute("CREATE TABLE orders (id Int32) ENGINE = Memory")
        adapter.create_schema(benchmark, connection)

        with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
            adapter.load_data(benchmark, connection, tmp_path)

        assert connection.execute("SELECT count(*) FROM mine.orders")[0][0] == 0
    finally:
        adapter.close_connection(connection)


@pytest.fixture()
def spark(tmp_path: Path, pyspark_test_environment: Any, spark_runtime_environment: Any) -> Any:
    from pyspark.sql import SparkSession

    session = (
        SparkSession.builder.master("local[1]")
        .appName("direct-load-after-use")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.warehouse.dir", str(tmp_path / "warehouse"))
        .getOrCreate()
    )
    for database in ("load_mine", "load_other"):
        session.sql(f"CREATE DATABASE {database} LOCATION '{tmp_path / database}'")
    session.sql("USE load_mine")
    yield session
    session.sql("USE default")
    for database in ("load_mine", "load_other"):
        session.sql(f"DROP DATABASE {database} CASCADE")


def test_spark_does_not_load_into_a_database_switched_to_after_create(spark: Any, tmp_path: Path) -> None:
    adapter = SparkAdapter()
    benchmark = _benchmark(tmp_path, "CREATE TABLE orders (id INT)")
    spark.sql("CREATE TABLE theirs (id INT) USING PARQUET")
    adapter.create_schema(benchmark, spark)
    spark.sql("USE load_other")
    spark.sql("CREATE TABLE orders (id INT) USING PARQUET")

    with pytest.raises(RuntimeError, match=r"table\(s\) orders .*add rows"):
        adapter.load_data(benchmark, spark, tmp_path)

    assert spark.sql("SELECT count(*) FROM load_other.orders").collect()[0][0] == 0

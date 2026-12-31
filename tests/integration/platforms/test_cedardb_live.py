# Copyright 2026 Joe Harris / BenchBox Project
# Licensed under the MIT License. See LICENSE file in the project root for details.


import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from .conftest import skip_unless_docker_service

pytestmark = [
    pytest.mark.integration,
    pytest.mark.docker_integration,
    pytest.mark.live_integration,
    pytest.mark.live_cedardb,
]


def test_parquet_load_matches_delimited_tpch(
    live_cedardb_adapter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from benchbox import TPCH

    from .open_table_parity import assert_parquet_matches_delimited

    benchmark = TPCH(scale_factor=0.01, output_dir=tmp_path / "text")
    benchmark.generate_data()
    adapter = live_cedardb_adapter
    schema = f"parity_{uuid.uuid4().hex}"
    monkeypatch.setattr(adapter, "skip_database_management", True, raising=False)
    monkeypatch.setattr(adapter, "requested_table_format", None)
    connection = adapter.create_connection()
    try:
        monkeypatch.setattr(adapter, "schema", schema)
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
        connection.commit()
        try:
            assert_parquet_matches_delimited(adapter, connection, benchmark, tmp_path)
        finally:
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            connection.commit()
    finally:
        adapter.close_connection(connection)


@pytest.fixture
def cedardb_schema(live_cedardb_adapter, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    adapter = live_cedardb_adapter
    schema = f"direct_{uuid.uuid4().hex}"
    monkeypatch.setattr(adapter, "skip_database_management", True, raising=False)
    connection = adapter.create_connection()
    try:
        monkeypatch.setattr(adapter, "schema", schema)
        with connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{schema}"')
            cursor.execute(f'SET search_path TO "{schema}"')
        connection.commit()
        try:
            yield connection
        finally:
            connection.rollback()
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
            connection.commit()
    finally:
        adapter.close_connection(connection)


def _orders_benchmark(root: Path) -> Any:
    data = root / "orders.tbl"
    data.write_text("4|\n", encoding="utf-8")
    return SimpleNamespace(
        tables={"orders": data},
        output_dir=root,
        get_schema=lambda: {"orders": {"columns": [{"name": "id", "type": "INTEGER"}]}},
        get_create_tables_sql=lambda *_, **__: "CREATE TABLE orders (id INTEGER)",
    )


def _ids(connection: Any, relation: str) -> list[int]:
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT id FROM {relation} ORDER BY id")
        return [row[0] for row in cursor.fetchall()]


@pytest.mark.parametrize(
    ("statements", "source", "before"),
    [
        (["CREATE TABLE orders (id INTEGER)", "INSERT INTO orders VALUES (1), (2)"], "orders", [1, 2]),
        (["CREATE TABLE orders (id INTEGER)"], "orders", []),
        (
            [
                "CREATE TABLE mine (id INTEGER)",
                "INSERT INTO mine VALUES (1)",
                "CREATE VIEW orders AS SELECT id FROM mine",
            ],
            "mine",
            [1],
        ),
    ],
    ids=["filled-table", "empty-table", "view"],
)
def test_direct_load_leaves_user_relations_unchanged(
    live_cedardb_adapter, cedardb_schema, tmp_path: Path, statements: list[str], source: str, before: list[int]
) -> None:
    with cedardb_schema.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
    cedardb_schema.commit()

    with pytest.raises(RuntimeError, match=r"refusing to (replace|load) table\(s\) orders"):
        live_cedardb_adapter.load_data(_orders_benchmark(tmp_path), cedardb_schema, tmp_path)

    cedardb_schema.rollback()
    assert _ids(cedardb_schema, source) == before


def test_direct_load_fills_tables_benchbox_created(live_cedardb_adapter, cedardb_schema, tmp_path: Path) -> None:
    benchmark = _orders_benchmark(tmp_path)

    live_cedardb_adapter.create_schema(benchmark, cedardb_schema)
    live_cedardb_adapter.load_data(benchmark, cedardb_schema, tmp_path)

    assert _ids(cedardb_schema, "orders") == [4]


class TestLiveCedarDBConnection:
    def test_connection(self, live_cedardb_adapter):

        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT 1")
            result = cursor.fetchone()
            assert result[0] == 1
        finally:
            live_cedardb_adapter.close_connection(connection)

    def test_platform_info(self, live_cedardb_adapter):

        connection = live_cedardb_adapter.create_connection()
        try:
            info = live_cedardb_adapter.get_platform_info(connection=connection)
            assert info["platform_type"] == "cedardb"
            assert info["platform_name"] == "CedarDB"
        finally:
            live_cedardb_adapter.close_connection(connection)

    def test_version_string(self, live_cedardb_adapter):
        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT version()")
            result = cursor.fetchone()
            assert result is not None
            assert isinstance(result[0], str)
            assert len(result[0]) > 0
        finally:
            live_cedardb_adapter.close_connection(connection)


class TestLiveCedarDBQueryExecution:
    @pytest.mark.parametrize("obt", [False, True])
    def test_decimal_sales_totals(self, live_cedardb_adapter, obt):
        from .sales_totals import assert_sales_totals

        connection = live_cedardb_adapter.create_connection()
        try:
            assert_sales_totals(live_cedardb_adapter, connection, "generate_series(1, 30002) AS t(n)", obt)
        finally:
            live_cedardb_adapter.close_connection(connection)

    def test_execute_select(self, live_cedardb_adapter):

        connection = live_cedardb_adapter.create_connection()
        try:
            result = live_cedardb_adapter.execute_query(
                connection,
                "SELECT 1 AS n",
                query_id="Q0",
                benchmark_type="tpch",
            )
            assert result is not None
        finally:
            live_cedardb_adapter.close_connection(connection)

    def test_aggregation_query(self, live_cedardb_adapter):
        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT COUNT(*) AS cnt, SUM(x) AS total FROM generate_series(1, 100) AS t(x)")
            result = cursor.fetchone()
            assert result[0] == 100
            assert result[1] == 5050
        finally:
            live_cedardb_adapter.close_connection(connection)

    def test_create_and_query_table(self, live_cedardb_adapter):
        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("DROP TABLE IF EXISTS benchbox_smoke_test")
            cursor.execute("CREATE TABLE benchbox_smoke_test (id INTEGER, label TEXT, value DOUBLE PRECISION)")
            cursor.execute(
                "INSERT INTO benchbox_smoke_test VALUES (1, 'alpha', 10.5), (2, 'beta', 20.3), (3, 'gamma', 30.1)"
            )
            cursor.execute("SELECT COUNT(*) FROM benchbox_smoke_test")
            result = cursor.fetchone()
            assert result[0] == 3

            cursor.execute("SELECT SUM(value) FROM benchbox_smoke_test")
            total = cursor.fetchone()[0]
            assert abs(total - 60.9) < 0.001
        finally:
            try:
                cursor = connection.cursor()
                cursor.execute("DROP TABLE IF EXISTS benchbox_smoke_test")
            except Exception:
                pass
            live_cedardb_adapter.close_connection(connection)

    def test_postgresql_dialect_compatibility(self, live_cedardb_adapter):
        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                WITH nums AS (
                    SELECT g AS n FROM generate_series(1, 5) AS t(g)
                )
                SELECT n, SUM(n) OVER (ORDER BY n) AS running_total
                FROM nums
                ORDER BY n
                """
            )
            rows = cursor.fetchall()
            assert len(rows) == 5
            assert rows[-1][1] == 15
        finally:
            live_cedardb_adapter.close_connection(connection)


class TestLiveCedarDBConstraints:
    def test_primary_key_constraint(self, live_cedardb_adapter):

        connection = live_cedardb_adapter.create_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("DROP TABLE IF EXISTS benchbox_pk_test")
            cursor.execute("CREATE TABLE benchbox_pk_test (id INTEGER PRIMARY KEY, name TEXT)")
            cursor.execute("INSERT INTO benchbox_pk_test VALUES (1, 'first')")

            with pytest.raises(Exception):
                cursor.execute("INSERT INTO benchbox_pk_test VALUES (1, 'duplicate')")
                connection.commit()
        finally:
            try:
                connection.rollback()
                cursor = connection.cursor()
                cursor.execute("DROP TABLE IF EXISTS benchbox_pk_test")
            except Exception:
                pass
            live_cedardb_adapter.close_connection(connection)

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

STAGING = "s3://bucket/staging"


class _Snowflake:
    def __init__(self, staged: list[str] | Exception) -> None:
        self.staged = staged
        self.statements: list[str] = []
        self.rows: list[tuple[Any, ...]] = []

    def cursor(self) -> _Snowflake:
        return self

    def execute(self, sql: str, *args: Any) -> None:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.rows = []
        if statement == "SHOW DATABASES":
            self.rows = [("2026-01-01", "DB")]
        elif statement.startswith("SELECT table_name FROM"):
            self.rows = [("ORDERS",), ("LINEITEM",)]
        elif statement.startswith("LIST "):
            if isinstance(self.staged, Exception):
                raise self.staged
            self.rows = [(f"{STAGING}/db/{name}",) for name in self.staged]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def fetchone(self) -> tuple[Any, ...]:
        return (1,)

    def close(self) -> None:
        return None

    def drops(self) -> list[str]:
        return [statement for statement in self.statements if statement.startswith("DROP ")]


class _SnowflakeWithTwin(_Snowflake):
    def execute(self, sql: str, *args: Any) -> None:
        super().execute(sql, *args)
        if sql.lstrip().startswith("SELECT table_name, table_type"):
            self.rows = [
                ("ORDERS", "EXTERNAL TABLE", "NO", None),
                ("orders", "EXTERNAL TABLE", "NO", None),
                ("LINEITEM", "EXTERNAL TABLE", "NO", None),
            ]


class _Benchmark:
    scale_factor = 0.01

    def __init__(self, directory: Path, orders_rows: int = 1, lineitem_rows: int = 1) -> None:
        self.output_dir = directory
        self.tables = {}
        for name, rows in (("orders", orders_rows), ("lineitem", lineitem_rows)):
            path = directory / f"{name}.parquet"
            pq.write_table(pa.table({"key": pa.array(range(rows), pa.int64())}), path)
            self.tables[name] = path

    def get_schema(self) -> dict[str, Any]:
        return {name: {"columns": [{"name": "key", "type": "BIGINT"}]} for name in self.tables}


class _SessionReached(Exception):
    pass


def _adapter(server: _Snowflake) -> SnowflakeAdapter:
    with patch("benchbox.platforms.snowflake.check_platform_dependencies", return_value=(True, [])):
        adapter = SnowflakeAdapter(
            account="acct",
            username="user",
            password="pw",
            compute_resource="WH",
            database="DB",
            schema="PUBLIC",
            staging_root=STAGING,
            table_mode="external",
            force_recreate=True,
        )
    adapter._create_admin_connection = lambda **_: server
    adapter._connect_params = Mock(side_effect=_SessionReached)
    return adapter


@pytest.mark.parametrize(
    ("staged", "folder", "table"),
    [
        ([], f"{STAGING}/db/orders/", "orders"),
        (["orders/part.parquet"], f"{STAGING}/db/lineitem/", "lineitem"),
        (PermissionError("access denied"), f"{STAGING}/db/", "orders"),
        (["lineitem/db/orders/part.parquet"], f"{STAGING}/db/orders/", "orders"),
        (["lineorders/part.parquet", "orders_old/part.parquet", "orders"], f"{STAGING}/db/orders/", "orders"),
    ],
    ids=["missing-folder", "missing-table", "unreadable", "nested-under-another-table", "similar-names"],
)
def test_forced_external_rebuild_keeps_the_tables_when_staging_is_unusable(
    tmp_path: Path, staged: list[str] | Exception, folder: str, table: str
) -> None:
    server = _Snowflake(staged)

    with pytest.raises(Exception) as failure:
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path))

    assert folder in str(failure.value)
    assert f"table {table}" in str(failure.value)
    assert server.drops() == []


@pytest.mark.parametrize(
    ("staged", "folder"),
    [([], f"{STAGING}/db/lineitem/"), (PermissionError("access denied"), f"{STAGING}/db/")],
    ids=["nothing-staged", "unreadable"],
)
def test_an_empty_table_needs_no_files_but_the_next_table_with_rows_does(
    tmp_path: Path, staged: list[str] | Exception, folder: str
) -> None:
    server = _Snowflake(staged)

    with pytest.raises(Exception) as failure:
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path, orders_rows=0))

    assert folder in str(failure.value)
    assert "table lineitem" in str(failure.value)
    assert server.drops() == []


def test_an_unreadable_folder_refuses_even_when_every_table_is_empty(tmp_path: Path) -> None:
    server = _Snowflake(PermissionError("access denied"))

    with pytest.raises(Exception, match="cannot read the staging folder"):
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path, 0, 0))

    assert server.drops() == []


@pytest.mark.parametrize(
    ("staged", "orders_rows", "lineitem_rows"),
    [
        (["orders/part.parquet", "lineitem/part.parquet"], 1, 1),
        (["orders/part.parquet"], 1, 0),
        ([], 0, 0),
    ],
    ids=["complete", "empty-table-has-no-files", "every-table-empty-and-nothing-staged"],
)
def test_forced_external_rebuild_with_usable_staging_lists_once_then_drops(
    tmp_path: Path, staged: list[str], orders_rows: int, lineitem_rows: int
) -> None:
    server = _Snowflake(staged)

    with pytest.raises(_SessionReached):
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path, orders_rows, lineitem_rows))

    listings = [statement for statement in server.statements if statement.startswith("LIST ")]
    assert len(listings) == 1
    assert server.statements.index(listings[0]) < server.statements.index(server.drops()[0])
    assert len(server.drops()) == 2


def test_forced_external_rebuild_refuses_case_only_twins_before_dropping_anything(tmp_path: Path) -> None:
    server = _SnowflakeWithTwin(["orders/part.parquet", "lineitem/part.parquet"])

    with pytest.raises(Exception, match="(?i)ORDERS.*orders.*differ only by case"):
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path))

    assert server.drops() == []


class _SnowflakeWithLowerCaseName(_Snowflake):
    def execute(self, sql: str, *args: Any) -> None:
        super().execute(sql, *args)
        if sql.lstrip().startswith("SELECT table_name, table_type"):
            self.rows = [("orders", "EXTERNAL TABLE", "NO", None), ("LINEITEM", "EXTERNAL TABLE", "NO", None)]


def test_forced_external_rebuild_refuses_a_name_in_another_case_before_dropping_anything(tmp_path: Path) -> None:
    server = _SnowflakeWithLowerCaseName(["orders/part.parquet", "lineitem/part.parquet"])

    with pytest.raises(Exception, match="(?i)orders.*differ only by case"):
        _adapter(server).run_enhanced_benchmark(_Benchmark(tmp_path))

    assert server.drops() == []

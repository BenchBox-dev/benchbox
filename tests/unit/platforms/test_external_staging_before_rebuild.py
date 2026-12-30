from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from benchbox.platforms.snowflake import SnowflakeAdapter

pytestmark = [pytest.mark.unit, pytest.mark.medium]

ROOT = "s3://bucket/staging"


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
            self.rows = [(f"{ROOT}/db/{name}",) for name in self.staged]

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def fetchone(self) -> tuple[Any, ...]:
        return (1,)

    def close(self) -> None:
        return None

    def drops(self) -> list[str]:
        return [statement for statement in self.statements if statement.startswith("DROP ")]


class _Benchmark:
    scale_factor = 0.01

    def __init__(self, directory: Path, lineitem_rows: int = 1) -> None:
        self.output_dir = directory
        self.tables = {}
        for name, rows in (("orders", 1), ("lineitem", lineitem_rows)):
            path = directory / f"{name}.parquet"
            pq.write_table(pa.table({"key": pa.array(range(rows), pa.int64())}), path)
            self.tables[name] = path

    def get_schema(self) -> dict[str, Any]:
        return {name: {"columns": [{"name": "key", "type": "BIGINT"}]} for name in self.tables}


@pytest.fixture
def connect():
    with patch("benchbox.platforms.snowflake.snowflake") as module:
        yield module.connector.connect


def _adapter() -> SnowflakeAdapter:
    return SnowflakeAdapter(
        account="acct",
        username="user",
        password="pw",
        compute_resource="WH",
        database="DB",
        schema="PUBLIC",
        staging_root=ROOT,
        table_mode="external",
        force_recreate=True,
    )


@pytest.mark.parametrize(
    ("staged", "folder", "table"),
    [
        ([], f"{ROOT}/db/orders/", "orders"),
        (["orders/part.parquet"], f"{ROOT}/db/lineitem/", "lineitem"),
        (PermissionError("access denied"), f"{ROOT}/db/", "orders"),
    ],
    ids=["missing-folder", "missing-table", "unreadable"],
)
def test_forced_external_rebuild_keeps_the_tables_when_staging_is_unusable(
    tmp_path: Path, connect: Any, staged: list[str] | Exception, folder: str, table: str
) -> None:
    server = _Snowflake(staged)
    connect.return_value = server

    with pytest.raises(Exception) as failure:
        _adapter().run_enhanced_benchmark(_Benchmark(tmp_path))

    assert folder in str(failure.value)
    assert f"table {table}" in str(failure.value)
    assert server.drops() == []


@pytest.mark.parametrize(
    ("staged", "lineitem_rows"),
    [(["orders/part.parquet", "lineitem/part.parquet"], 1), (["orders/part.parquet"], 0)],
    ids=["complete", "empty-table-has-no-files"],
)
def test_forced_external_rebuild_with_usable_staging_lists_once_then_drops(
    tmp_path: Path, connect: Any, staged: list[str], lineitem_rows: int
) -> None:
    server = _Snowflake(staged)
    connect.return_value = server
    adapter = _adapter()
    adapter.benchmark = adapter.benchmark_instance = _Benchmark(tmp_path, lineitem_rows)

    adapter.create_connection()

    listings = [statement for statement in server.statements if statement.startswith("LIST ")]
    assert len(listings) == 1
    assert server.statements.index(listings[0]) < server.statements.index(server.drops()[0])
    assert len(server.drops()) == 2
